#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""SIL Bridge Agent — HunterSim ↔ HunterEdge 真 SIL 桥接（V0.1.38）。

把 CARLA 仿真传感器经 Kafka 注入 HunterEdge **真实输入话题**，再把全栈自动驾驶
产出的 ``/cmd_vel`` 回传仿真，形成真 SIL 闭环（取代 HunterSim 侧的脚本自车）：

    CARLA 传感器 → EdgeLinkRuntime → Kafka carla.{sim_id}.edge_sensor
      → 本 Agent → /lidar_points /camera/... /imu/data /chassis/state /localization/odom
      → HunterEdge 全栈（perception / decision_making / auto_mission mapping cruise）
      → /cmd_vel → 本 Agent → Kafka carla.{sim_id}.edge_control
      → EdgeLinkRuntime → control_driver hook → 仿真自车

────────────────────────────────────────────────────────────────────────
设计要点
────────────────────────────────────────────────────────────────────────
1. **替代驱动而非旁路**：SIL 模式下不启动 rslidar_sdk / realsense2_camera /
   ch10x_driver / hunter_base(CAN) / fast_lio2 / EKF，本 Agent 独占这些节点的
   输出话题。话题名与 frame_id 全部取自 ``hunter_bringup/config/sensor_params.yaml``
   （``rslidar`` / ``camera_color_optical_frame`` / ``imu``），**不新增任何 ROS 接口**。
2. **真值定位替代 LIO**：``ego_state`` → ``/localization/odom`` + ``/Odometry``
   （后者是 auto_mission **mapping cruise 实际消费的巡航反馈源**，见
   ``auto_mission_node.cpp`` 的 ``lio_odom_sub_``），并接管 ``odom→base_link`` TF
   （原由 EKF ``publish_tf=true`` 发布）。
3. **坐标系翻转**：CARLA 左手系（Y 右）→ ROS 右手系（Y 左），位置/真向量 Y 取反、
   角速度/伪向量 ``(-x,+y,-z)``。详见 :mod:`sil_bridge_agent.codec`——这是
   HunterSim B2 ``steer = -atan(L·ω/v)/MAX`` 符号约定成立的前提。
4. **断流停发**：上行断流 > ``watchdog_ms``（默认 500ms）时**停发 ROS 帧**，让车端
   ``safety_guard`` 的 ``scan_timeout``/``cmd_timeout`` 超时停车语义自然生效；
   **不伪造零速点云**（伪造会让感知以为前方空旷）。控制回传不停，继续转发全栈
   产出（此时已是零速），仿真端由它自己的看门狗决定刹停。
5. **会话制**：正则订阅 ``^carla\..+\.edge_sensor$``，按 ``session`` boot 帧绑定
   唯一 sim_id；stop 帧后停发并**补恰好一帧零速**，避免仿真自车沿用末帧滑行。
6. **契约纪律**：``carla.*`` 是 SIL 专用通道，**不走 ``topic_name()`` 8 Topic 契约**
   （直接用 confluent_kafka + ``load_conf``，契约文件不受影响）；链路事件仍经现有
   ``hunter.<vid>.event`` 上报，且**只上报受控词表内类型**（``communication_loss``
   = critical），会话起止无契约类型 → 仅本地日志（与 remote_agent 同纪律，
   自造类型会被平台判非法进 DLQ）。

配置来源优先级：``--config`` YAML > ``/etc/hunter/sil_bridge_params.yaml`` > 内置默认值。
Kafka 凭据（Broker/SCRAM/mTLS 证书）**不写在 YAML**，统一来自
``/etc/hunter/kafka/kafka.properties``（HunterCore 接入包）。

⚠ 运行形态与 remote_agent 一致：**独立进程内自建 ROS 节点**（systemd 与 launch 均可），
不是 ``rclpy`` 声明式参数的节点，故 YAML 用 ``--config`` 读取而非 ``ros__parameters``。
"""
from __future__ import annotations

import argparse
import errno
import json
import logging
import math
import os
import shutil
import sys
import threading
import time
from typing import Any, Dict, List, Optional, cast

from .codec import (
    STREAM_DEPTH,
    STREAM_EGO_STATE,
    STREAM_IMU,
    STREAM_LIDAR,
    STREAM_RGB,
    STREAM_SESSION,
    LIDAR_POINT_BYTES,
    decode_depth,
    decode_ego_state,
    decode_envelope,
    decode_imu,
    decode_rgb,
    envelope_meta,
    envelope_payload,
    flip_lidar_payload,
    latest_sensor_topic,
    sensor_topic_candidates,
    sim_id_from_topic,
)
from .session import SessionState, StreamRateLimiter

try:
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
    HAS_ROS = True
except ImportError:
    HAS_ROS = False

try:
    from sensor_msgs.msg import Image, Imu, PointCloud2, PointField
    from geometry_msgs.msg import Twist, TransformStamped
    from nav_msgs.msg import Odometry
    from hunter_msgs.msg import ChassisState
    HAS_MSGS = True
except ImportError:
    HAS_MSGS = False

try:
    from tf2_ros import TransformBroadcaster
    HAS_TF2 = True
except ImportError:
    HAS_TF2 = False

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    from confluent_kafka import Consumer, Producer
    HAS_KAFKA = True
except ImportError:
    HAS_KAFKA = False

try:
    from confluent_kafka.admin import AdminClient
    HAS_ADMIN = True
except ImportError:
    HAS_ADMIN = False
    AdminClient = None

try:
    from hunter_kafka.client import make_producer
    from hunter_kafka.config import (
        DEFAULT_BUNDLE_DIR,
        DEFAULT_PROPERTIES_PATH,
        KafkaConfigError,
        load_conf,
        load_properties,
        resolve_vehicle_id,
        strip_meta,
    )
    HAS_HUNTER_KAFKA = True
except ImportError:
    HAS_HUNTER_KAFKA = False
    DEFAULT_BUNDLE_DIR = "/etc/hunter/kafka"
    DEFAULT_PROPERTIES_PATH = "/etc/hunter/kafka/kafka.properties"

    class KafkaConfigError(RuntimeError):  # type: ignore[no-redef]
        """hunter_kafka 不可用时的占位异常（保持 except 分支可写）。"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("sil_bridge_agent")

#: 事件契约受控词表（``contracts/database/enums.md`` §3）。
#: **只上报本表内类型**：平台 data-collector 按「类型↔等级」一致性校验，
#: 等级写错或自造类型 = 非法事件（DLQ）。SIL 会话起止无契约类型 → 仅本地日志。
EVENT_LEVEL_BY_TYPE = {
    "communication_loss": "critical",   # SIL 传感器注入断流（链路不可用）
}

#: 上行正则订阅（librdkafka：以 ``^`` 开头即按正则匹配 Topic）。
SENSOR_TOPIC_REGEX = r"^carla\..+\.edge_sensor$"

#: 只属于消费者的配置键：交给 AdminClient 会打 ``CONFWARN``（个别版本直接
#: ``_INVALID_ARG``）。发现线程建独立 admin 客户端时必须剔除。
CONSUMER_ONLY_KEYS = (
    "group.id", "enable.auto.commit", "auto.offset.reset", "session.timeout.ms",
    "max.poll.interval.ms", "topic.metadata.refresh.interval.ms", "error_cb",
)

#: 断流事件抑制期（秒）：与 data_agent ``event_min_interval`` 同口径，防事件风暴。
EVENT_MIN_INTERVAL_S = 10.0


DEFAULT_CONFIG: Dict[str, Any] = {
    "vehicle_id": "HUNTER-001",
    # Kafka 接入只保留路径（凭据与 mTLS 证书在 /etc/hunter/kafka/kafka.properties）
    "kafka_properties": DEFAULT_PROPERTIES_PATH,
    "kafka_bundle_dir": DEFAULT_BUNDLE_DIR,
    # ── 会话与看门狗 ──
    "sim_id_filter": "",              # 非空=只接受该 sim_id 的会话（多实例隔离）
    # ── 按地图自动装载航点（V0.2.0，配合 tools/gen_sil_waypoints.py）──
    # boot 帧 map_id → 把 dir 下 sil_waypoints_<map_id>.yaml 覆盖到 active 文件，
    # auto_mission 在 start_mapping_cruise 时热重载。**换地图后必须重新发起巡航**。
    # 内置默认**关闭**（裸默认不得碰 /etc 真实文件）；启用由参数 YAML 提供，
    # share/config 与 /etc/hunter 两份标准部署形态都已配好。
    "waypoints_map_dir": "",
    "waypoints_active_file": "",
    "watchdog_ms": 500,               # 传感器断流阈值，与仿真端/safety_guard 同口径
    "sensor_topic_regex": SENSOR_TOPIC_REGEX,
    "consumer_group": "hunter-sil-bridge",
    # ── Topic 发现与静默自检（V0.2.6 / V0.2.7）──
    # carla.* 是每轮仿真按 sim_id 新建的一次性主题，broker 上会长期堆积历史轮次。
    # 宽正则 + earliest 会把历史会话整个回放（旧 boot 顶掉当轮会话、旧 map_id 覆盖
    # 航点文件、历史积压堵住当轮数据）。V0.2.7 改为**启动即收敛**：看得见就直接
    # 实名订阅最新一轮，一个都看不见才退回正则；发现线程持续巡检（换轮次自动跟上、
    # 并终止旧会话），同时把「看不见 Topic」「拿不到分区」两种完全静默的失败点名。
    "topic_discovery_interval_s": 5.0,
    "topic_discovery_timeout_s": 5.0,
    # V0.2.9：AdminClient 自愈——连续这么多次元数据失败后退役旧句柄、重建 admin
    # 连接（挂死的 librdkafka 句柄不会自己恢复，复用会让可见轮次冻结、换轮次能力
    # 丢失）。<=0 关闭重建。admin 自身 socket/metadata 超时收紧内置于代码（3s）。
    "admin_rebuild_after_failures": 3,
    # V0.2.10：元数据回退——admin 查询失败且**无会话**时改借传感器消费者的既有
    # 连接查元数据（group 心跳保活的那条连接；现场证明新建 admin 连接挂起时既有
    # 连接仍收发正常）。<=0 关闭回退。会话期不借（会阻塞 poll 触发断流误判）。
    "metadata_fallback_timeout_s": 2.0,
    # 回退降级态下每这么多个巡检轮次重试一次 AdminClient（成功即切回 admin 并
    # 解除降级）：既不永久放弃 admin，也不每轮重建/挂探针。
    "admin_degraded_retry_rounds": 12,
    # 发现线程心跳：不产出时现场无法区分「没变化」与「线程已死」（V0.2.6 教训）。
    "discovery_heartbeat_s": 60.0,
    "silence_warn_interval_s": 30.0,
    # ── ROS 话题映射（默认值取自 sensor_params.yaml，**不新增接口**）──
    "lidar_topic": "/lidar_points",
    "lidar_frame": "rslidar",
    "rgb_topic": "/camera/camera/color/image_raw",
    "depth_topic": "/camera/camera/depth/image_rect_raw",
    "camera_frame": "camera_color_optical_frame",
    "imu_topic": "/imu/data",
    "imu_frame": "imu",
    "chassis_topic": "/chassis/state",
    "odom_topic": "/localization/odom",
    # auto_mission mapping cruise 的巡航反馈源（原 FAST-LIO2 输出，SIL 由本 Agent 替代）
    "lio_odom_topic": "/Odometry",
    "cmd_vel_topic": "/cmd_vel",
    "base_frame": "base_link",
    "odom_frame": "odom",
    "map_frame": "map",
    # ── TF 接管（原 odom→base_link 由 EKF publish_tf=true 发布）──
    "publish_tf": True,
    "publish_map_tf": True,           # map→odom 恒等（SIL 真值即世界系，无全局重定位）
    # ── 各流 ROS 发布限频（保护 Jetson CPU；<=0 不限频）──
    "lidar_fps": 10.0,
    "rgb_fps": 10.0,
    "depth_fps": 10.0,
    "imu_fps": 50.0,
    "ego_state_fps": 20.0,
    # ── 底盘反馈占位（SIL 无电池/电机模型）──
    # ⚠ 置 0 会让 data_agent 持续误报 battery_low/battery_critical 事件风暴，
    #   故给满电标称值；这是**仿真占位**而非伪造实车测量，实车模式不启用本 Agent。
    "battery_voltage": 48.0,
    "battery_soc": 100.0,
    "battery_current": 0.0,
    "battery_temperature": 25.0,
    "wheelbase": 0.46,                # HUNTER-SE 轴距（与 safety_guard/auto_mission 一致）
    # ── 上报 ──
    "enable_event_report": True,
    "enable_health_report": False,    # data_agent 独占 health 1Hz，避免双发布者
    "health_interval_s": 1.0,
    "stats_log_interval_s": 10.0,
    # 首轮会话「秒结束」判据（V0.2.8）：绑定到的轮次在这么短时间内就 stop/断流，
    # 几乎必然是「启动瞬间可见的最新轮次其实已是停写的旧轮」。
    "startup_round_alive_s": 3.0,
}


class SilBridgeAgent:
    """SIL 桥接 Agent（Kafka 收发线程 + ROS 节点）。"""

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config
        self.running = False
        self.vehicle_id = str(config.get("vehicle_id") or "HUNTER-001")

        self.session = SessionState(
            watchdog_ms=int(config.get("watchdog_ms", 500)),
            sim_id_filter=str(config.get("sim_id_filter") or ""),
        )
        self.limiter = StreamRateLimiter({
            STREAM_LIDAR: float(config.get("lidar_fps", 10.0)),
            STREAM_RGB: float(config.get("rgb_fps", 10.0)),
            STREAM_DEPTH: float(config.get("depth_fps", 10.0)),
            STREAM_IMU: float(config.get("imu_fps", 50.0)),
            STREAM_EGO_STATE: float(config.get("ego_state_fps", 20.0)),
        })

        self.ros_node: Any = None
        self.spin_thread: Optional[threading.Thread] = None
        self.publishers: Dict[str, Any] = {}
        self.tf_broadcaster: Any = None
        self.sensor_consumer: Any = None
        self.control_producer: Any = None
        self.event_producer: Any = None
        self.health_producer: Any = None

        self._lock = threading.RLock()
        self._last_ego: Optional[Dict[str, Any]] = None
        self._last_cmd = (0.0, 0.0)
        self._last_event_ts: Dict[str, float] = {}
        self._send_errors = 0
        self._publish_errors = 0
        self._stale_logged = False

        # ── 订阅收敛与静默自检（V0.2.6 / V0.2.7）──
        self.admin_client: Any = None      # 独立元数据客户端（不参与消费）
        self._sensor_topic = ""           # 已收敛到的实名 Topic（空 = 仍用正则）
        self._visible_sensor_topics: List[str] = []
        self._assigned_partitions = 0     # 由 on_assign / on_revoke 维护
        self._subscribe_ts = 0.0
        self._start_ts = time.time()
        # 首次静默告警延迟一个周期（启动瞬间的「无会话」是正常态，不该刷 WARN）
        self._last_silence_warn = self._start_ts
        self._first_frame_logged = False
        # 已打过「会话开始」的 sim_id：仿真端会重发 boot，不能每帧都打一条 INFO
        self._boot_logged_sim = ""

        # ── AdminClient 自愈（V0.2.9）──
        # 硬截止（V0.2.8）只保证巡检线程不死，不保证挂死的客户端恢复：同一个
        # admin_client 的 list_topics 首次挂起后后续每轮都超时，可见轮次永久冻结
        # （现场：可见 11 轮一直不变）。连续失败达阈值重建新连接，旧句柄 daemon 退役。
        self._meta_fail_streak = 0
        self._admin_base_conf: Optional[Dict[str, Any]] = None
        # V0.2.10：admin 不可用期间的降级态（回退走消费者既有连接）与重试节拍
        self._admin_degraded = False
        self._degraded_rounds = 0

        # ── 巡检可观测性（V0.2.8）──
        # V0.2.7 的心跳由巡检线程自己在循环体末尾打，于是它**只能证明「输出过」**：
        # 一旦卡在循环体内部（list_topics 挂起），心跳与自检同时消失，现场看到的
        # 又是「整场静默」。本版把心跳搬到 10Hz 看门狗线程，并附上巡检轮次与
        # 「上次巡检 ago」——ago 持续增长即为巡检卡死的硬证据。
        self._discovery_round = 0          # 已完成的巡检轮次
        self._discovery_last_ts = 0.0      # 上一次巡检完成时刻
        self._discovery_last_error = ""    # 最近一次巡检的失败原因（心跳里带出）
        self._last_beat_ts = 0.0
        # 会话 stop / 断流后 set：立刻唤醒巡检线程重选轮次，不必干等满一个 interval
        self._rediscover_evt = threading.Event()
        self._await_new_round = False      # 当前轮已结束、正在等新一轮（只提示一次）
        self._sessions_seen = 0            # 本进程见过的会话数（只对首轮做旧轮警示）
        self._session_boot_ts = 0.0
        self._short_round_warned = False

    # ------------------------------------------------------------------
    # ROS2
    # ------------------------------------------------------------------
    def init_ros(self) -> bool:
        """建节点、发布器、TF 广播器与 /cmd_vel 订阅（缺依赖时降级并明确报错）。"""
        if not HAS_ROS or not HAS_MSGS:
            logger.error(
                "rclpy/ROS 消息不可用（HAS_ROS=%s HAS_MSGS=%s）——SIL 桥接无法注入话题。"
                "处置：source /opt/ros/humble/setup.bash 与工作空间 install/setup.bash，"
                "并确认 hunter_msgs 已编译", HAS_ROS, HAS_MSGS)
            return False
        rclpy.init(args=[])
        self.ros_node = Node("sil_bridge_agent")
        # 传感器用 SensorDataQoS 语义（best_effort + keep_last），与真实驱动一致：
        # 下游 lidar_perception / pointcloud_to_laserscan 按此 QoS 订阅，
        # 用 reliable 会因 QoS 不兼容而**静默收不到**（ROS2 常见坑）。
        sensor_qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
        )
        state_qos = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
        )
        cfg = self.config
        self.publishers[STREAM_LIDAR] = self.ros_node.create_publisher(
            PointCloud2, cfg["lidar_topic"], sensor_qos)
        self.publishers[STREAM_RGB] = self.ros_node.create_publisher(
            Image, cfg["rgb_topic"], sensor_qos)
        self.publishers[STREAM_DEPTH] = self.ros_node.create_publisher(
            Image, cfg["depth_topic"], sensor_qos)
        self.publishers[STREAM_IMU] = self.ros_node.create_publisher(
            Imu, cfg["imu_topic"], sensor_qos)
        self.publishers["chassis"] = self.ros_node.create_publisher(
            ChassisState, cfg["chassis_topic"], state_qos)
        self.publishers["odom"] = self.ros_node.create_publisher(
            Odometry, cfg["odom_topic"], state_qos)
        self.publishers["lio_odom"] = self.ros_node.create_publisher(
            Odometry, cfg["lio_odom_topic"], sensor_qos)

        if HAS_TF2 and cfg.get("publish_tf", True):
            self.tf_broadcaster = TransformBroadcaster(self.ros_node)
        elif cfg.get("publish_tf", True):
            logger.warning("tf2_ros 不可用，odom→base_link TF 无法发布；"
                           "Nav2/costmap 会因缺 TF 丢帧（处置：确认 tf2_ros 已安装）")

        # /cmd_vel 由 safety_guard（nav 模式）或 auto_mission cruise（mapping 模式）发布，
        # 本 Agent 是**唯一订阅者→Kafka 回传**，不参与控制决策（真 SIL 的被测系统是全栈）。
        self.ros_node.create_subscription(
            Twist, cfg["cmd_vel_topic"], self.on_cmd_vel, 10)

        self.spin_thread = threading.Thread(target=self.ros_spin, daemon=True)
        self.spin_thread.start()
        logger.info(
            "ROS2 桥接就绪：lidar=%s rgb=%s depth=%s imu=%s chassis=%s odom=%s(+%s) cmd_vel=%s",
            cfg["lidar_topic"], cfg["rgb_topic"], cfg["depth_topic"], cfg["imu_topic"],
            cfg["chassis_topic"], cfg["odom_topic"], cfg["lio_odom_topic"], cfg["cmd_vel_topic"])
        return True

    def ros_spin(self) -> None:
        """MultiThreadedExecutor：避免点云/图像回调阻塞 /cmd_vel 订阅（remote_agent 同教训）。"""
        try:
            from rclpy.executors import MultiThreadedExecutor
            executor = MultiThreadedExecutor(num_threads=4)
            executor.add_node(self.ros_node)
            executor.spin()
        except Exception as exc:  # noqa: BLE001
            logger.error("ROS2 spin 退出：%s", exc)

    def _stamp(self) -> Any:
        """ROS 时间戳。

        ⚠ 用**墙钟**而非 sim_ts：CARLA 仿真经过秒不是 Unix epoch，直接当 stamp
        会让下游 TF/消息滤波器判为「远古消息」全量丢弃（HunterSim A1 同根因）。
        仿真时刻另经 ``wall_ts_ns``/``sim_ts`` 在链路诊断里透出。
        """
        return self.ros_node.get_clock().now().to_msg()

    # ------------------------------------------------------------------
    # Kafka
    # ------------------------------------------------------------------
    def _consumer_conf(self, sensor_conf: Dict[str, Any]) -> Dict[str, Any]:
        """传感器消费者配置：strip_meta 后挂 librdkafka 回调（V0.2.6）。

        ``error_cb`` 是 **callable**，不能经 ``load_conf(extra=...)`` 传——那里会把
        所有 extra 值 ``str()`` 化（为了配置项统一成字符串），可调用对象会变成
        ``"<bound method ...>"``，confluent_kafka 直接报 ``_INVALID_ARG``。

        为何必须挂：ACL 拒绝、集群不可达、SASL 认证失败这类问题**不会**让
        ``poll()`` 抛异常，也不会中止消费循环，只是永远拿不到分区。现场表现就是
        「一切正常，但一帧都没有」——2026-12-03 那次整场 ``control_received=0`` 里，
        真正可看的信息只存在于这个回调。
        """
        conf = strip_meta(sensor_conf)
        conf["error_cb"] = self._on_consumer_error
        return conf

    def _build_admin_client(self, sensor_conf: Dict[str, Any]) -> Any:
        """独立 AdminClient（只做 list_topics，**不参与消费**）。

        为何不能直接用消费消费者的 ``list_topics()``：两者共用同一个客户端句柄，
        元数据查询最长会等 ``topic_discovery_timeout_s``，消费线程的 ``poll()`` 只能
        排队。2026-12-03 现场的表现是「首轮收敛后发现线程再无任何输出」——分不清是
        真的没变化还是线程卡死/已死。独立连接把这个耦合从根上切掉。

        消费者专属键必须剔除（见 ``CONSUMER_ONLY_KEYS``）；``error_cb`` 也不挂，
        admin 的失败由 ``list_topics`` 异常体现。构建失败返回 None，发现退回旧路径。
        """
        if not HAS_ADMIN:
            return None
        conf = strip_meta(sensor_conf)
        for key in CONSUMER_ONLY_KEYS:
            conf.pop(key, None)
        # V0.2.9：收紧 admin 自身超时。librdkafka 默认 socket.timeout.ms=60s：
        # mTLS 下连接/元数据挂起时 broker 线程被拖满 60s，list_topics(timeout)
        # 截不断它（硬截止只能放弃结果、救不活句柄）。收紧到 3s 让底层快速放弃
        # 并重连自愈，下一轮巡检即可用上恢复后的连接。
        conf["socket.timeout.ms"] = "3000"
        conf["metadata.request.timeout.ms"] = "3000"
        conf["reconnect.backoff.ms"] = "500"
        conf["reconnect.backoff.max.ms"] = "2000"
        self._admin_base_conf = dict(conf)   # 连续失败重建用的配置快照
        try:
            return AdminClient(conf)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SIL AdminClient 构建失败（发现退化为消费消费者查询）：%s", exc)
            return None

    def init_kafka(self) -> bool:
        """建传感器消费者（先收敛后订阅）+ 控制生产者 + 事件生产者。

        ``carla.*`` 直接用 confluent_kafka（**不走 topic_name() 契约**）；
        ``hunter.<vid>.event`` 走 make_producer（现有契约，acks=all）。
        """
        if not HAS_KAFKA or not HAS_HUNTER_KAFKA:
            logger.error(
                "confluent_kafka/hunter_kafka 不可用（HAS_KAFKA=%s HAS_HUNTER_KAFKA=%s）"
                "——SIL 链路无法建立。处置：pip3 install confluent-kafka 并 source 工作空间",
                HAS_KAFKA, HAS_HUNTER_KAFKA)
            return False
        cfg = self.config
        props_path = cfg.get("kafka_properties", DEFAULT_PROPERTIES_PATH)
        bundle_dir = cfg.get("kafka_bundle_dir", DEFAULT_BUNDLE_DIR)
        try:
            # 传感器消费：自动提交（传感器是易逝数据，无业务续点需求；与指令
            # 消费的手动提交语义不同）。偏移策略与 Topic 发现见下方 V0.2.5 注释。
            sensor_conf = load_conf(
                properties_path=props_path, bundle_dir=bundle_dir,
                client_id=f"{self.vehicle_id}-sil-sensor", role="consumer",
                extra={
                    "group.id": f"{cfg['consumer_group']}-{self.vehicle_id}",
                    "enable.auto.commit": "true",
                    # V0.2.5：earliest 而非 latest。仿真端每轮新建
                    # carla.{sim_id}.edge_sensor，boot 会话帧是该 Topic 的 offset 0；
                    # 桥接晚启动/中途重启时若用 latest，会落在 boot 之后，而
                    # session.py 只认 boot 帧才会 active，结果是整场 control=0、
                    # rejected_frames 持续上涨。
                    "auto.offset.reset": "earliest",
                    # V0.2.5：正则订阅的新 Topic 靠元数据刷新发现，librdkafka
                    # 默认 300 s，会把 30 s 的首帧控制窗口整个吞掉。
                    "topic.metadata.refresh.interval.ms": "5000",
                    "session.timeout.ms": "15000",
                    "max.poll.interval.ms": "30000",
                })
            self.sensor_consumer = Consumer(self._consumer_conf(sensor_conf))
            self.admin_client = self._build_admin_client(sensor_conf)
            # ⚠ V0.2.7：**先收敛、后订阅**。V0.2.6 是「先按正则订阅、再由发现线程
            #   收敛」，而正则 + earliest 在收敛前的几秒里已经把 broker 上堆积的
            #   全部历史轮次从 offset 0 回放了一遍：旧 boot 帧先到 → 会话被旧 sim_id
            #   绑住 → 控制帧发往旧 edge_control，仿真端永远收不到（2026-12-03
            #   13:50:21 一次拿到 9 个历史分区，会话绑到 11-14 的旧轮）。
            #   看得见就只订最新一轮；一个都看不见（仿真端还没建主题）才退回正则，
            #   由发现线程在主题出现后立即收敛（不会再把历史回放一遍）。
            # on_assign 是「是否真的拿到分区」的唯一可观测点：同 group 的第二个消费者
            # 会静默空转，不挂回调时两种情形在日志里完全同形。
            if not self._discover_sensor_topic():
                self.sensor_consumer.subscribe(
                    [cfg["sensor_topic_regex"]],
                    on_assign=self._on_sensor_assign, on_revoke=self._on_sensor_revoke)
                self._subscribe_ts = time.time()
                logger.info(
                    "SIL 订阅：%s（正则；启动时 broker 未返回任何 carla.*.edge_sensor，"
                    "发现线程会在它出现后收敛到实名 Topic）", cfg["sensor_topic_regex"])

            # 控制回传：acks=1（高频低延迟，与仿真端 edge_sensor 同档）
            control_conf = load_conf(
                properties_path=props_path, bundle_dir=bundle_dir,
                client_id=f"{self.vehicle_id}-sil-control", role="producer", acks="1",
                extra={"linger.ms": "5", "batch.size": "16384"})
            self.control_producer = Producer(strip_meta(control_conf))
        except KafkaConfigError as exc:
            logger.error("SIL Kafka 接入失败（启动即失败，不静默降级）：%s", exc)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error("SIL Kafka 客户端构建失败：%s: %s", type(exc).__name__, exc)
            return False

        if cfg.get("enable_event_report", True):
            try:
                self.event_producer = make_producer(
                    self.vehicle_id, "event",
                    properties_path=props_path, bundle_dir=bundle_dir)
            except Exception as exc:  # noqa: BLE001  事件通道失败不阻断 SIL 主链路
                logger.warning("事件 producer 构建失败（链路事件仅本地留痕）：%s", exc)
        if cfg.get("enable_health_report", False):
            try:
                self.health_producer = make_producer(
                    self.vehicle_id, "health",
                    properties_path=props_path, bundle_dir=bundle_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning("health producer 构建失败：%s", exc)

        # 订阅口径按实际结果打印：启动时已收敛就打实名，否则才是正则（V0.2.7）。
        logger.info("SIL Kafka 就绪：订阅 %s（%s），控制回传 carla.{sim_id}.edge_control",
                    self._sensor_topic or cfg["sensor_topic_regex"],
                    "实名" if self._sensor_topic else "正则")
        # ⚠ V0.2.6：三个工作线程的循环条件都是 ``self.running``，**必须在启动线程之前**
        #   置位。历史缺陷（≤V0.2.5）：``self.running = True`` 写在 run() 里
        #   init_kafka() 之后，而线程正是在这里启动的 —— 线程一创建就判 False 直接
        #   退出。现象极具误导性：进程活着、日志停在「等待仿真 session boot 帧」，
        #   之后**没有任何**会话绑定 / 10s 统计 / 断流告警 / 消费错误，看起来像
        #   Kafka 静默收不到帧（ACL、偏移、主题都得排查一遍却也查不出来），
        #   实为消费循环从未跑过一次，整场 control_received=0。
        self.running = True
        threading.Thread(target=self.kafka_loop, name="sil-sensor", daemon=True).start()
        threading.Thread(target=self.producer_loop, name="sil-producer", daemon=True).start()
        threading.Thread(target=self.watchdog_loop, name="sil-watchdog", daemon=True).start()
        # 单独一条发现线程：list_topics() 是阻塞 IO（默认 5s 超时），放进看门狗会
        # 把断流判定一起卡住；它同时负责静默自检与「新一轮仿真换了 sim_id」的跟踪。
        threading.Thread(target=self.discovery_loop, name="sil-discovery", daemon=True).start()
        return True

    def kafka_loop(self) -> None:
        """传感器消费主循环（独立线程）。"""
        while self.running:
            consumer = self.sensor_consumer
            if consumer is None:
                time.sleep(0.2)
                continue
            try:
                msg = consumer.poll(0.2)
            except Exception as exc:  # noqa: BLE001  轮询失败退避重试，不退出循环
                logger.error("SIL 传感器轮询异常：%s", exc)
                time.sleep(1.0)
                continue
            if msg is None:
                continue
            if msg.error():
                logger.error("SIL 传感器消费错误：%s", msg.error())
                continue
            if not self._first_frame_logged:
                self._first_frame_logged = True
                logger.info("SIL 首帧到达：topic=%s partition=%s offset=%s",
                            msg.topic(), msg.partition(), msg.offset())
            try:
                self.on_message(msg.value(), msg.topic())
            except Exception as exc:  # noqa: BLE001  单帧异常不得中断消费
                logger.warning("SIL 帧处理异常（topic=%s）：%s", msg.topic(), exc)

    # ------------------------------------------------------------------
    # 订阅收敛与静默自检（V0.2.6）
    # ------------------------------------------------------------------
    def _on_consumer_error(self, err: Any) -> None:
        """librdkafka 全局错误回调（ACL / 集群 / 认证）。"""
        if err is None:
            return
        fatal = getattr(err, "fatal", None)
        logger.warning("SIL Kafka 客户端错误：%s（fatal=%s）",
                       err, fatal() if callable(fatal) else "?")

    def _on_sensor_assign(self, consumer: Any, partitions: Any) -> None:
        """rebalance 回调：分区到手是「能消费」的唯一硬证据。"""
        parts = list(partitions or ())
        self._assigned_partitions = len(parts)
        logger.info("SIL 分区已分配：%s", ", ".join(
            "%s[%d]" % (p.topic, p.partition) for p in parts) or "-")

    def _on_sensor_revoke(self, consumer: Any, partitions: Any) -> None:
        """rebalance 回调：分区被收回（通常意味着同 group 出现了新消费者）。"""
        self._assigned_partitions = 0
        logger.debug("SIL 分区已收回：%d 个（同 group 可能有第二个消费者）",
                     len(list(partitions or ())))

    def _list_topics_with_deadline(self, client: Any, timeout: float) -> Any:
        """给 ``list_topics`` 套**硬截止**（V0.2.8）。

        2026-12-03 现场：巡检线程在第一次巡检之后再也没有任何输出（心跳、静默自检、
        收敛日志全无），而进程还活着——即卡在 ``list_topics`` 里。巡检线程一旦被一次
        元数据查询带走，新一轮仿真出现时就没有人去收敛，整场只剩「无会话 + 静默」。

        为何不用 ``ThreadPoolExecutor``：它的工作线程**非 daemon** 且解释器退出时会被
        join —— 一次卡死的查询会让 Ctrl+C 收尾（补零速）永远等不到，最终被 SIGKILL，
        正是 systemd ``TimeoutStopSec`` 里最坏的形态。这里用 daemon 线程 + Event：
        卡住的线程随进程消失，收尾逻辑不受牵连。
        """
        box: Dict[str, Any] = {}
        done = threading.Event()

        def _work() -> None:
            try:
                box["md"] = client.list_topics(timeout=timeout)
            except Exception as exc:  # noqa: BLE001  交调用方归类
                box["err"] = exc
            finally:
                done.set()

        threading.Thread(target=_work, name="sil-meta", daemon=True).start()
        if not done.wait(timeout + 1.0):
            raise TimeoutError("list_topics 超过 %.1fs 未返回" % (timeout + 1.0))
        if "err" in box:
            raise box["err"]
        return box.get("md")

    def _metadata_topics(self) -> Optional[List[str]]:
        """broker 可见主题名（AdminClient 优先，缺依赖时才退回消费消费者）。

        返回 ``None`` 表示**查询失败**（保持现状，不清空可见列表），与「查询成功但
        一个都没有」（返回 ``[]``）必须区分：后者才是 ACL / 另一个集群的证据。

        V0.2.8：查询走 :meth:`_list_topics_with_deadline`，卡死只丢一轮巡检，不再
        把巡检线程（以及心跳/自检/换轮次能力）一起带走。

        V0.2.10：admin 失败且无会话时走 :meth:`_metadata_fallback`（消费者既有
        连接）；降级态下跳过 admin、每 ``admin_degraded_retry_rounds`` 轮重试一次。
        """
        if self._admin_degraded:
            self._degraded_rounds += 1
            retry_every = int(self.config.get("admin_degraded_retry_rounds", 12))
            if retry_every <= 0 or self._degraded_rounds < retry_every:
                return self._metadata_fallback()
            self._degraded_rounds = 0      # 本轮重试 admin；成败都重新计节拍
        client = self.admin_client or self.sensor_consumer
        if client is None:
            return None
        timeout = float(self.config.get("topic_discovery_timeout_s", 5.0))
        try:
            metadata = self._list_topics_with_deadline(client, timeout)
        except Exception as exc:  # noqa: BLE001  元数据查不到不等于消费失败
            logger.warning("SIL 元数据查询失败（%s），保持当前订阅", exc)
            self._note_metadata_failure()
            return self._metadata_fallback()
        self._meta_fail_streak = 0
        if self._admin_degraded:
            self._admin_degraded = False
            self._degraded_rounds = 0
            logger.info("SIL AdminClient 已恢复：元数据查询切回 admin 连接（回退解除）")
        return list(getattr(metadata, "topics", {}) or {})

    def _metadata_fallback(self) -> Optional[List[str]]:
        """V0.2.10：admin 元数据失败后，借传感器消费者**既有连接**查元数据。

        2026-12-03 现场（第三轮）：V0.2.9 重建按期触发，但**新句柄**的 list_topics
        仍每轮超时、可见轮次冻结——挂的是「新建 admin 连接/其元数据请求」这一层，
        不是句柄层；而消费者既有连接（group 心跳保活）与 producer 既有连接整场
        收发正常。无会话期消费者句柄上没有实时传感器流，list_topics 占用 poll
        至多回退超时时长也无副作用；**会话期绝不借**（阻塞 poll 会触发断流误判
        停发 ROS 帧），那条路径保留 V0.2.9 重建自愈。

        只采纳**非空**视图：既有连接也一个主题都看不见时按「无证据」处置（返回
        None 保持现状），与查询失败同口径，不得清空可见列表/改订阅。
        """
        timeout = float(self.config.get("metadata_fallback_timeout_s", 2.0))
        consumer = self.sensor_consumer
        if timeout <= 0.0 or consumer is None or self.session.active:
            return None
        try:
            metadata = self._list_topics_with_deadline(consumer, timeout)
        except Exception as exc:  # noqa: BLE001  回退也失败＝两条路都不可用
            logger.warning("SIL 元数据回退亦失败（%s）：admin 与消费者既有连接均不可用", exc)
            return None
        topics = list(getattr(metadata, "topics", {}) or {})
        if not topics:
            return None
        if not self._admin_degraded:
            self._admin_degraded = True
            self._degraded_rounds = 0
            self._meta_fail_streak = 0   # 回退已接管收敛，停止无会话期的重建风暴
            logger.warning(
                "SIL 元数据回退已启用：AdminClient 不可用，改借传感器消费者既有连接查询"
                "（仅无会话期；每 %d 轮巡检重试 admin）",
                int(self.config.get("admin_degraded_retry_rounds", 12)))
        return topics

    def _note_metadata_failure(self) -> None:
        """V0.2.9：连续失败达阈值重建 AdminClient。

        硬截止（V0.2.8）解决「巡检线程被一次挂死查询带走」，但挂死的 librdkafka
        句柄本身不会恢复：复用同一个 admin_client 会让后续每次 list_topics 都挂起，
        可见轮次冻结、换轮次能力实质丢失（2026-12-03 现场：可见 11 轮一直不变、
        每轮报元数据查询失败，整场绑死旧轮）。连续失败后重建，不重启进程即恢复
        收敛；偶发单次失败不触发重建。
        """
        self._meta_fail_streak += 1
        threshold = int(self.config.get("admin_rebuild_after_failures", 3))
        if threshold <= 0 or self._meta_fail_streak < threshold:
            return
        self._meta_fail_streak = 0
        self._rebuild_admin_client()

    def _rebuild_admin_client(self) -> None:
        """退役旧句柄并按配置快照重建 admin 连接（V0.2.9）。"""
        old = self.admin_client
        self.admin_client = None
        if old is not None:
            gate = self._retire_admin_client(old)
            del old          # 调用方先交还引用，再放行退役线程做最后一次 del
            gate.set()
        if self._admin_base_conf is None or not HAS_ADMIN:
            logger.warning("SIL AdminClient 重建跳过（无配置快照或缺依赖），发现沿用消费消费者查询")
            return
        try:
            self.admin_client = AdminClient(dict(self._admin_base_conf))
        except Exception as exc:  # noqa: BLE001
            logger.warning("SIL AdminClient 重建失败（发现退化为消费消费者查询）：%s", exc)
            return
        logger.warning("SIL AdminClient 已重建（元数据连续失败达阈值）：旧句柄 daemon 退役，下一轮巡检用新连接")

    def _retire_admin_client(self, old: Any) -> threading.Event:
        """daemon 线程退役旧句柄（V0.2.9）：rd_kafka_destroy 可能等挂死的 broker
        线程，不得在巡检/主线程跑（与 V0.2.8 不用 ThreadPoolExecutor 同类坑）。

        所有权交接必须确定：调用方与退役线程各持一份引用时，「谁后 del 谁析构」
        是竞态——析构可能落回调用方线程。故退役线程先等 gate，调用方 del 完自己的
        引用后 set，最后一次 del（触发析构）必然在 daemon 线程。挂死的探针线程若
        仍持有引用，析构推迟到该线程结束——同样是 daemon，不牵连收尾。
        """
        gate = threading.Event()
        box = [old]

        def _drop() -> None:
            gate.wait()
            try:
                # 不能用 del old：del 是绑定操作，会把 old 变成 _drop 的局部变量
                # （UnboundLocalError），闭包里的引用永远不释放。用容器 clear
                # 交还最后一份引用，析构必然落在本 daemon 线程。
                box.clear()
            except Exception:  # noqa: BLE001  退役失败不得影响链路
                pass
        threading.Thread(target=_drop, name="sil-admin-retire", daemon=True).start()
        return gate

    def _subscribe_topic(self, topic: str) -> bool:
        """实名订阅单个 Topic（rebalance 回调必须一直挂着，否则分区静默空转）。"""
        consumer = self.sensor_consumer
        if consumer is None:
            return False
        try:
            consumer.subscribe([topic], on_assign=self._on_sensor_assign,
                               on_revoke=self._on_sensor_revoke)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SIL 订阅失败（%s）：%s", topic, exc)
            return False
        self._sensor_topic = topic
        self._assigned_partitions = 0
        self._subscribe_ts = time.time()
        self._first_frame_logged = False      # 换轮次后要重新报首帧
        return True

    def _retire_stale_session(self, previous: str, latest: str) -> None:
        """收敛换轮次时终止旧会话，并给**旧** edge_control 补一帧零速。

        V0.2.6 现场：会话被旧轮 boot 绑住后，控制帧一直发往
        ``carla.<旧 sim_id>.edge_control``，而仿真端在听当轮主题——车端看起来
        “一直在发控制”，仿真端永远 ``control_received=0``。换轮次必须主动收尾。
        """
        stats = self.session.stats()
        if not stats["active"]:
            return
        old_sim = stats["sim_id"]
        self.session.close()                  # 置停 + 欠一帧零速（control_topic 仍指旧轮）
        try:
            self._flush_stop_zero()
        except Exception as exc:  # noqa: BLE001
            logger.debug("旧轮次零速收尾异常：%s", exc)
        self._boot_logged_sim = ""
        self._last_ego = None
        logger.info(
            "SIL 会话切换：结束旧轮次 sim_id=%s（%s → %s，已向旧 edge_control 补一帧零速）",
            old_sim or "-", previous or "正则", latest)

    def _request_rediscover(self, reason: str) -> None:
        """会话结束 / 断流后**立刻**叫醒巡检线程重选轮次（V0.2.8）。

        以前只能干等满一个 ``topic_discovery_interval_s``，且现场完全看不出"它已经在
        等新一轮了"——日志里只有一句「会话结束」，之后就是一段谁也不属于的静默。
        """
        self._await_new_round = True
        logger.debug("SIL 触发重选轮次：%s", reason)
        self._rediscover_evt.set()

    def _warn_short_lived_round(self, now: float, why: str) -> None:
        """首轮会话「秒结束」时点名启动顺序（V0.2.8）。

        2026-12-03 现场：桥接 14:10:42 收敛到 05:50:39 那一轮（可见 10 轮里的"最新"），
        而当轮主题 14:11:00 才创建——会话 2.9 s 就收到 stop。当时日志只写了「会话
        结束」，看不出这是「启动瞬间的最新轮次其实已停写」这个启动顺序问题。
        """
        if self._short_round_warned or self._sessions_seen > 1:
            return
        threshold = float(self.config.get("startup_round_alive_s", 3.0))
        alive_s = now - self._session_boot_ts if self._session_boot_ts else 0.0
        if threshold <= 0.0 or alive_s >= threshold:
            return
        self._short_round_warned = True
        logger.warning(
            "SIL 旧轮警示：本轮会话仅存活 %.1fs 即结束（sim_id=%s，%s）——启动瞬间 "
            "broker 上最新的 carla.*.edge_sensor 很可能已是**停写的旧轮**（仿真端还没建"
            "当轮主题）。正确顺序：先起仿真、确认当轮主题已创建，再起车端栈；否则只能 "
            "等巡检每 %.0fs 收敛一次（本版已把它做成不依赖会话状态）。",
            alive_s, self.session.sim_id or "-", why,
            float(self.config.get("topic_discovery_interval_s", 5.0)))

    def _note_round_wait(self, latest: str) -> None:
        """当前轮次已结束且没有更新轮次时，明确说一句"在等什么"（只提示一次）。"""
        if not self._await_new_round:
            return
        self._await_new_round = False
        stats = self.session.stats()
        if stats["active"]:
            return
        logger.info(
            "SIL 轮次待换：当前轮 %s 已结束（sim_id=%s），可见 %d 轮、最新=%s；"
            "等仿真端建立新一轮后自动收敛（巡检每 %.0fs 一次）",
            self._sensor_topic or "正则", stats["sim_id"] or "-",
            len(self._visible_sensor_topics), latest or "无",
            float(self.config.get("topic_discovery_interval_s", 5.0)))

    def _discover_sensor_topic(self) -> str:
        """收敛到 broker 上「最新一轮」的 ``carla.{sim_id}.edge_sensor``。

        ``carla.*`` 是每轮仿真按 sim_id 新建的一次性主题，broker 会长期堆积历史
        轮次。宽正则 + ``earliest`` 会把历史会话整个回放（旧 boot 顶掉当轮会话、
        旧 ``map_id`` 覆盖航点文件、历史积压堵住当轮数据），所以只要看得见 Topic
        列表，就改成**实名订阅最新一轮**（sim_id 内嵌 14 位时间戳，字典序即时间序）。

        V0.2.7：本方法同时是**启动时的首轮订阅入口**（init_kafka 先调它、再决定是否
        退回正则），且换轮次时会终止旧会话。返回当前绑定的实名 Topic；看不见或查询
        失败返回空串/原值。所有失败只 WARN，绝不打断消费。
        """
        if self.sensor_consumer is None:
            return ""
        try:
            visible = self._metadata_topics()
            if visible is None:
                self._discovery_last_error = "元数据查询失败"
                return self._sensor_topic
            self._discovery_last_error = (
                "元数据回退（消费者既有连接）" if self._admin_degraded else "")
            candidates = sensor_topic_candidates(visible)
            self._visible_sensor_topics = candidates
            latest = latest_sensor_topic(candidates)
            if not latest or latest == self._sensor_topic:
                self._note_round_wait(latest)
                return latest
            previous = self._sensor_topic
            if not self._subscribe_topic(latest):
                return previous
            logger.info(
                "SIL 订阅收敛：%s（可见 %d 轮：%s）；只订最新一轮，历史轮次不再回放",
                latest, len(candidates),
                ", ".join(sim_id_from_topic(t) or t for t in candidates))
            self._retire_stale_session(previous, latest)
            return latest
        finally:
            # 无论成败都记一次"完成了一轮巡检"：心跳里的 ago 才是卡死判据。
            self._discovery_round += 1
            self._discovery_last_ts = time.time()

    def _tick_heartbeat(self, now: float) -> bool:
        """心跳节拍（V0.2.8）：由 10Hz 看门狗调用，与巡检线程**彻底解耦**。"""
        interval = float(self.config.get("discovery_heartbeat_s", 60.0))
        if interval <= 0.0 or now - self._last_beat_ts < interval:
            return False
        self._last_beat_ts = now
        self._log_discovery_heartbeat(now)
        return True

    def _log_discovery_heartbeat(self, now: float) -> None:
        """发现心跳：一眼判「巡检还活着吗」「ago 长得对不对」「盯的哪一轮」。

        V0.2.8 起由看门狗线程输出，并带上巡检轮次与「上次巡检 ago」：
        巡检卡在 ``list_topics`` 时，本行仍按期出现、但 ``ago`` 一直变大——
        这就是「线程已死」与「真的没变化」的唯一可靠区分。
        """
        stats = self.session.stats(now)
        ago = (now - self._discovery_last_ts) if self._discovery_last_ts else 0.0
        logger.info(
            "SIL 发现心跳：巡检 #%d（上次 %.1fs 前%s），可见 %d 轮，订阅=%s，"
            "分区=%d，会话=%s，传感器 age=%sms",
            self._discovery_round, ago,
            "" if not self._discovery_last_error
            else "，异常=%s" % self._discovery_last_error,
            len(self._visible_sensor_topics), self._sensor_topic or "正则",
            self._assigned_partitions, stats["sim_id"] or "-",
            stats["sensor_age_ms"])

    def _log_link_stats(self, now: float) -> None:
        """10s 链路统计。**无会话时也必须打一行**（V0.2.8）。

        V0.2.7 现场：桥接绑到旧轮后会话结束，统计行因 ``active=False`` 而整场不产出，
        日志看起来像"桥接死了"，其实只是没会话——与真正的静默卡死完全同形。
        """
        stats = self.session.stats(now)
        ago = (now - self._discovery_last_ts) if self._discovery_last_ts else 0.0
        if not stats["active"]:
            logger.info(
                "SIL 链路：无会话（订阅=%s，可见 %d 轮，巡检 #%d，上次巡检 %.1fs 前）"
                "——等待仿真 session boot 帧；巡检计数不再增长即为发现线程卡死",
                self._sensor_topic or "正则", len(self._visible_sensor_topics),
                self._discovery_round, ago)
            return
        logger.info(
            "SIL 链路：sim_id=%s scene=%s fresh=%s 传感器=%s 控制=%d 限频丢弃=%s 巡检#%d",
            stats["sim_id"], stats["scene_id"], stats["sensor_fresh"],
            stats["sensor_frames"], stats["control_frames"], self.limiter.dropped,
            self._discovery_round)

    def _diagnose_silence(self, now: float) -> None:
        """启动后长时间无会话的「三口径」自检（V0.2.6）。

        SIL 链路静默只有三种成因，现场日志以前完全同形（都只是「没有会话」），
        这里按可观测证据分开点名，避免在 ACL / 偏移 / 主题名之间反复猜：

        1. broker 一个 ``carla.*.edge_sensor`` 都不返回 —— 车端主体缺
           DESCRIBE/READ ACL（被拒时 metadata 里根本不出现该主题，正则订阅
           **完全静默**），或 ``bootstrap.servers`` 指到了另一个集群；
        2. 可见但 ``_assigned_partitions == 0`` —— 同 group 的第二个消费者
           占住了唯一下分区的主题（systemd 常驻与手工 launch 同时活着）；
        3. 已分配分区仍无帧 —— 偏移落在末尾（earliest 未生效）或仿真端未写。
        """
        interval = float(self.config.get("silence_warn_interval_s", 30.0))
        if self.session.active or now - self._last_silence_warn < interval:
            return
        self._last_silence_warn = now
        uptime = now - self._start_ts
        if not self._visible_sensor_topics:
            logger.warning(
                "SIL 自检：启动 %.0fs 仍无会话，且 broker 未返回任何 carla.*.edge_sensor。"
                "按序查：① 车端主体对 carla.* 缺 DESCRIBE/READ ACL——被拒时 metadata 不返回"
                "该主题，正则订阅完全静默（错误只在 Kafka 客户端错误里可见）；"
                "② bootstrap.servers 指到另一个集群（同 properties 的 data_agent 若在正常"
                "投递即可排除）；③ 仿真端尚未创建主题。", uptime)
            return
        if self._assigned_partitions == 0:
            logger.warning(
                "SIL 自检：启动 %.0fs 仍无会话，已发现 %s 但 %.0fs 内未分配到分区。"
                "该主题只有 1 个分区，同 group「%s-%s」下的第二个消费者会把分区独吞、"
                "后者永久静默空转。查：pgrep -af sil_bridge；systemctl status sil-bridge"
                "（systemd 常驻与手工 launch 只能留一个）。",
                uptime, self._sensor_topic, now - self._subscribe_ts,
                self.config["consumer_group"], self.vehicle_id)
            return
        logger.warning(
            "SIL 自检：启动 %.0fs 仍无会话，分区已分配但未收到帧。优先查偏移是否落在末尾"
            "（earliest 是否生效）与仿真端是否在写：Topic=%s。",
            uptime, self._sensor_topic)

    def discovery_loop(self) -> None:
        """Topic 发现线程：启动收敛由 ``init_kafka()`` 同步做过，本线程**先等一拍**再巡检。

        必须持续巡检而非只跑一次：新一轮仿真换了 sim_id，同进程也要能认出来
        （否则会话一直绑定在已停写的旧 Topic 上，看起来像「控制不复位」）。

        V0.2.8：① 心跳/自检/收敛**不再共用一个"可能卡住的线程"**——心跳搬到看门狗；
        ② stop 帧/断流会 set ``_rediscover_evt``，本循环立刻重选而不干等满一个周期；
        ③ 首个动作是等待而非立即巡检：启动时的收敛结果已由 init_kafka 落地，
        再抢一次元数据只会与启动期/用例相互覆盖。
        """
        interval = max(1.0, float(self.config.get("topic_discovery_interval_s", 5.0)))
        while self.running:
            self._rediscover_evt.wait(timeout=interval)
            self._rediscover_evt.clear()
            if not self.running:
                break
            try:
                self._discover_sensor_topic()
                self._diagnose_silence(time.time())
            except Exception as exc:  # noqa: BLE001  发现失败绝不影响消费
                self._discovery_last_error = str(exc)
                logger.warning("SIL Topic 发现异常（不影响消费循环）：%s", exc)

    def producer_loop(self) -> None:
        """生产者投递证实轮询（confluent_kafka 回调只在 poll/flush 时触发）。"""
        while self.running:
            for producer in (self.control_producer, self.event_producer, self.health_producer):
                if producer is None:
                    continue
                try:
                    producer.poll(0.0)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("producer poll 异常：%s", exc)
            time.sleep(0.05)

    def watchdog_loop(self) -> None:
        """低频看门狗 + 诊断日志 + 事件上报（与热路径判定分离，避免刷屏）。

        V0.2.8：本线程同时承担**发现心跳**——它是唯一被证明"一定活着"的低频线程
        （10Hz 循环、不碰阻塞 IO），所以由它来给巡检线程计时，卡死才能被看见。
        """
        cfg = self.config
        stats_interval = float(cfg.get("stats_log_interval_s", 10.0))
        health_interval = float(cfg.get("health_interval_s", 1.0))
        last_stats = 0.0
        last_health = 0.0
        while self.running:
            now = time.time()
            if self.session.poll_stale(now):
                stats = self.session.stats(now)
                logger.warning(
                    "SIL 传感器注入断流（age=%sms > %dms）：停发 ROS 帧，"
                    "由车端 safety_guard 超时停车语义接管；sim_id=%s",
                    stats["sensor_age_ms"], stats["watchdog_ms"], stats["sim_id"])
                self.report_event("communication_loss", {
                    "link": "sil_edge_sensor",
                    "sim_id": stats["sim_id"],
                    "sensor_age_ms": stats["sensor_age_ms"],
                    "watchdog_ms": stats["watchdog_ms"],
                })
                # 断流 = 这一轮已停写：立刻让巡检重选，不等满 interval
                self._warn_short_lived_round(now, "注入断流")
                self._request_rediscover("sensor_stale")
            if now - last_stats >= stats_interval:
                last_stats = now
                self._log_link_stats(now)
            if self.health_producer is not None and now - last_health >= health_interval:
                last_health = now
                self.report_health(now)
            self._tick_heartbeat(now)
            time.sleep(0.1)

    # ------------------------------------------------------------------
    # 帧处理
    # ------------------------------------------------------------------
    def _apply_map_waypoints(self, map_id: str) -> None:
        """boot 时按仿真场景 CARLA 地图装载航点文件（V0.2.0）。

        文件命名契约与 tools/gen_sil_waypoints.py 产物一致：
        ``<dir>/sil_waypoints_<map_id>.yaml``。拷贝只发生在 boot 帧，
        auto_mission 只在 start_mapping_cruise 热重载——因此**换地图后需
        重新发起巡航**才装载新航点。文件级操作不得影响链路：全程 try 保护，
        失败仅 WARN；未配置 dir/active 时关闭本机制（内置裸默认即关闭）。
        """
        wp_dir = str(self.config.get("waypoints_map_dir") or "")
        target = str(self.config.get("waypoints_active_file") or "")
        if not wp_dir or not target:
            return
        if not map_id:
            logger.warning("boot 帧无 map_id，沿用现航点文件：%s", target)
            return
        source = os.path.join(wp_dir, "sil_waypoints_%s.yaml" % map_id)
        if not os.path.isfile(source):
            logger.warning(
                "地图 %s 无航点文件：%s（用 gen_sil_waypoints.py 生成并部署到 %s；"
                "沿用现有活动文件 %s）", map_id, source, wp_dir, target)
            return
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(source, target)
            logger.info("地图 %s 航点已装载：%s → %s（下次 start_mapping_cruise 热重载生效）",
                        map_id, source, target)
        except OSError as exc:
            hint = ""
            if exc.errno in (errno.EACCES, errno.EPERM):
                # 现场最常见：活动文件是部署时 sudo cp 出来的 root 文件，桥接以普通
                # 用户运行，copyfile 直接 EACCES —— 结果航点永远停在旧图（Town10HD
                # 占位点）上，车跑得飞快且与场景无关，而日志只有一句 Permission denied。
                hint = ("（属主问题：活动文件通常是 sudo cp 出来的 root 文件，而桥接以"
                        "普通用户运行。处置：sudo chown $(id -un) %s && sudo chmod 664 %s）"
                        % (target, target))
            logger.warning("航点文件装载失败（不影响链路，但巡航仍用旧航点）：%s%s", exc, hint)

    def on_message(self, raw: Any, topic: str) -> None:
        """处理一条上行信封（会话帧先于准入判定，迟到帧也必须按序执行）。"""
        envelope = decode_envelope(raw)
        if envelope is None:
            self.session.reject()
            return
        # decode_envelope 已保证 stream 为非空 str（非法信封在那里即返回 None
        # 并被 reject），此处 cast 只向类型检查器表达该不变量，不新增运行时判定。
        stream = cast(str, envelope.get("stream"))
        if stream == STREAM_SESSION:
            envelope["_topic"] = topic
            phase = self.session.handle_session(envelope)
            if phase == "boot":
                stats = self.session.stats()
                sim_id = stats["sim_id"]
                # 仿真端会重发 boot（重连 / 确保收到）：**同一 sim_id 的重复 boot
                # 只算一次**——否则每 100ms 一条「会话开始」+ 一次航点装载，日志
                # 被刷爆且看不出真正的轮次切换（V0.2.6 旧 Topic 回放 2 秒刷了 15 条）。
                if sim_id != self._boot_logged_sim:
                    self._boot_logged_sim = sim_id
                    self._sessions_seen += 1
                    self._session_boot_ts = time.time()
                    self._await_new_round = False   # 新一轮已到，不再等
                    logger.info("SIL 会话开始：sim_id=%s scene=%s map=%s watchdog=%dms",
                                sim_id, stats["scene_id"], stats["map_id"],
                                stats["watchdog_ms"])
                    self._last_ego = None
                    self._apply_map_waypoints(stats["map_id"])
            elif phase == "stop":
                self._boot_logged_sim = ""       # 同一实例重连时重新报「会话开始」
                logger.info("SIL 会话结束：sim_id=%s（补一帧零速后停发）", self.session.sim_id)
                self._flush_stop_zero()
                # 轮次已终结：若它只活了星秒，几乎必然是启动顺序问题（V0.2.8）
                self._warn_short_lived_round(time.time(), "stop 帧")
                self._request_rediscover("session_stop")
            return
        if not self.session.accepts(topic):
            self.session.reject()
            return
        payload = envelope_payload(envelope)
        meta = envelope_meta(envelope)
        if not payload:
            return
        now = time.time()
        if not self.limiter.allow(stream, now):
            return
        # 刷新链路时间戳（看门狗基准）。发布是**帧驱动**的：上行断流时本方法
        # 根本不被调用，ROS 帧自然停发 → 车端 safety_guard 的 scan_timeout/
        # cmd_timeout 超时停车语义生效，无需（也不得）伪造零速点云填充。
        # 断流的检测/告警/事件上报由 watchdog_loop 低频负责。
        self.session.note_sensor(stream, now)
        try:
            if stream == STREAM_LIDAR:
                self._publish_lidar(payload, meta)
            elif stream == STREAM_RGB:
                self._publish_rgb(payload, meta)
            elif stream == STREAM_DEPTH:
                self._publish_depth(payload, meta)
            elif stream == STREAM_IMU:
                self._publish_imu(payload, meta)
            elif stream == STREAM_EGO_STATE:
                self._publish_ego_state(payload, meta)
        except Exception as exc:  # noqa: BLE001  单流发布失败不阻断其它流
            self._publish_errors += 1
            logger.warning("SIL 发布失败（stream=%s）：%s", stream, exc)

    def _header(self, frame_id: str) -> Any:
        from std_msgs.msg import Header
        header = Header()
        header.stamp = self._stamp()
        header.frame_id = frame_id
        return header

    def _publish_lidar(self, payload: bytes, meta: Dict[str, Any]) -> None:
        """xyzI float32 → PointCloud2（Y 取反到 ROS 系）。"""
        point_bytes = int(meta.get("point_bytes") or LIDAR_POINT_BYTES)
        data = flip_lidar_payload(payload, point_bytes)
        if not data or len(data) % LIDAR_POINT_BYTES:
            return
        count = len(data) // LIDAR_POINT_BYTES
        msg = PointCloud2()
        msg.header = self._header(self.config["lidar_frame"])
        msg.height = 1
        msg.width = count
        msg.fields = [
            PointField(name="x", offset=0, datatype=PointField.FLOAT32, count=1),
            PointField(name="y", offset=4, datatype=PointField.FLOAT32, count=1),
            PointField(name="z", offset=8, datatype=PointField.FLOAT32, count=1),
            PointField(name="intensity", offset=12, datatype=PointField.FLOAT32, count=1),
        ]
        msg.is_bigendian = False
        msg.point_step = LIDAR_POINT_BYTES
        msg.row_step = LIDAR_POINT_BYTES * count
        msg.data = data
        msg.is_dense = True
        self.publishers[STREAM_LIDAR].publish(msg)

    def _publish_rgb(self, payload: bytes, meta: Dict[str, Any]) -> None:
        """JPEG/PNG → rgb8 Image（编码产物解码，非裸 BGRA）。"""
        decoded = decode_rgb(payload, meta)
        if decoded is None:
            return
        self.publishers[STREAM_RGB].publish(self._image_msg(decoded, self.config["camera_frame"]))

    def _publish_depth(self, payload: bytes, meta: Dict[str, Any]) -> None:
        """32FC1 米制深度 → Image（尺寸校验不过则丢帧，不产出错位深度）。"""
        decoded = decode_depth(payload, meta)
        if decoded is None:
            logger.warning("SIL 深度帧尺寸不符（width=%s height=%s bytes=%d），丢弃",
                           meta.get("width"), meta.get("height"), len(payload))
            return
        self.publishers[STREAM_DEPTH].publish(
            self._image_msg(decoded, self.config["camera_frame"]))

    def _image_msg(self, decoded: Dict[str, Any], frame_id: str) -> Any:
        msg = Image()
        msg.header = self._header(frame_id)
        msg.height = int(decoded["height"])
        msg.width = int(decoded["width"])
        msg.encoding = str(decoded["encoding"])
        msg.is_bigendian = 0
        msg.step = int(decoded["step"])
        msg.data = decoded["data"]
        return msg

    def _publish_imu(self, payload: bytes, meta: Dict[str, Any]) -> None:
        """IMU JSON → Imu（加速度真向量 / 陀螺伪向量分别翻系）。"""
        decoded = decode_imu(payload)
        if decoded is None:
            return
        msg = Imu()
        msg.header = self._header(self.config["imu_frame"])
        # 姿态由 ego_state 提供（IMU 流无姿态解算）；有缓存则带上，避免下游
        # 拿到全零四元数（非法姿态）而报错。
        ego = self._last_ego
        if ego is not None:
            qx, qy, qz, qw = ego["orientation"]
            msg.orientation.x, msg.orientation.y = qx, qy
            msg.orientation.z, msg.orientation.w = qz, qw
        else:
            msg.orientation.w = 1.0
        msg.orientation_covariance = decoded["orientation_covariance"]
        ax, ay, az = decoded["accel"]
        msg.linear_acceleration.x, msg.linear_acceleration.y = ax, ay
        msg.linear_acceleration.z = az
        gx, gy, gz = decoded["gyro"]
        msg.angular_velocity.x, msg.angular_velocity.y = gx, gy
        msg.angular_velocity.z = gz
        self.publishers[STREAM_IMU].publish(msg)

    def _publish_ego_state(self, payload: bytes, meta: Dict[str, Any]) -> None:
        """自车真值 → ChassisState + Odometry（×2）+ odom→base_link TF。"""
        decoded = decode_ego_state(payload)
        if decoded is None:
            return
        with self._lock:
            self._last_ego = decoded
        stamp = self._stamp()
        self._publish_chassis(decoded, stamp)
        odom = self._odom_msg(decoded, stamp)
        self.publishers["odom"].publish(odom)
        # mapping cruise 的巡航反馈源（原 FAST-LIO2 /Odometry）：同一份真值，
        # 保证 auto_mission 的航点反馈与 Nav2 定位严格同源，无 EKF 折算偏差。
        self.publishers["lio_odom"].publish(odom)
        self._publish_tf(decoded, stamp)

    def _publish_chassis(self, ego: Dict[str, Any], stamp: Any) -> None:
        cfg = self.config
        msg = ChassisState()
        msg.header.stamp = stamp
        msg.header.frame_id = cfg["base_frame"]
        msg.velocity = float(ego["speed_ms"])
        # SIL 无真实底盘转角反馈：按末帧 /cmd_vel 经阿克曼反解等效转角
        # δ = atan(L·ω / v)（与 auto_mission_node.cpp 的 ω = v·tan(δ)/L 互逆）。
        linear_x, angular_z = self._last_cmd
        speed = max(abs(linear_x), 0.5)
        msg.steering_angle = float(math.atan(cfg["wheelbase"] * angular_z / speed))
        msg.battery_voltage = float(cfg["battery_voltage"])
        msg.battery_soc = float(cfg["battery_soc"])
        msg.battery_current = float(cfg["battery_current"])
        msg.battery_temperature = float(cfg["battery_temperature"])
        msg.control_mode = "AUTO"
        msg.vehicle_state = "NORMAL"
        msg.fault_code = 0
        msg.motor_temperature = []
        self.publishers["chassis"].publish(msg)

    def _odom_msg(self, ego: Dict[str, Any], stamp: Any) -> Any:
        cfg = self.config
        msg = Odometry()
        msg.header.stamp = stamp
        msg.header.frame_id = cfg["odom_frame"]
        msg.child_frame_id = cfg["base_frame"]
        px, py, pz = ego["position"]
        msg.pose.pose.position.x, msg.pose.pose.position.y = px, py
        msg.pose.pose.position.z = pz
        qx, qy, qz, qw = ego["orientation"]
        msg.pose.pose.orientation.x, msg.pose.pose.orientation.y = qx, qy
        msg.pose.pose.orientation.z, msg.pose.pose.orientation.w = qz, qw
        vx, vy, vz = ego["linear_velocity"]
        msg.twist.twist.linear.x, msg.twist.twist.linear.y = vx, vy
        msg.twist.twist.linear.z = vz
        wx, wy, wz = ego["angular_velocity"]
        msg.twist.twist.angular.x, msg.twist.twist.angular.y = wx, wy
        msg.twist.twist.angular.z = wz
        # 仿真真值：位姿/速度协方差置 0 表示「精确已知」，让下游 EKF/NDT
        # 按真值处理（SIL 本就是要排除定位误差这一变量）。
        return msg

    def _publish_tf(self, ego: Dict[str, Any], stamp: Any) -> None:
        """接管 odom→base_link（原 EKF 发布）与 map→odom 恒等（原全局定位发布）。"""
        if self.tf_broadcaster is None:
            return
        cfg = self.config
        px, py, pz = ego["position"]
        qx, qy, qz, qw = ego["orientation"]
        transforms = []
        if cfg.get("publish_tf", True):
            tf = TransformStamped()
            tf.header.stamp = stamp
            tf.header.frame_id = cfg["odom_frame"]
            tf.child_frame_id = cfg["base_frame"]
            tf.transform.translation.x, tf.transform.translation.y = px, py
            tf.transform.translation.z = pz
            tf.transform.rotation.x, tf.transform.rotation.y = qx, qy
            tf.transform.rotation.z, tf.transform.rotation.w = qz, qw
            transforms.append(tf)
        if cfg.get("publish_map_tf", True):
            # SIL 无全局重定位：真值世界系即 map 系，map→odom 恒等。
            # 缺这条 TF 会让 Nav2 的 map→base_link 查询链断裂。
            tf = TransformStamped()
            tf.header.stamp = stamp
            tf.header.frame_id = cfg["map_frame"]
            tf.child_frame_id = cfg["odom_frame"]
            tf.transform.rotation.w = 1.0
            transforms.append(tf)
        if transforms:
            self.tf_broadcaster.sendTransform(transforms)

    # ------------------------------------------------------------------
    # 控制回传
    # ------------------------------------------------------------------
    def on_cmd_vel(self, msg: Any) -> None:
        """/cmd_vel → Kafka carla.{sim_id}.edge_control（Twist 语义原样透传）。

        **不做限幅/平滑**：真 SIL 的被测对象就是 HunterEdge 全栈，桥接层若再加工
        指令，评估裁决的就不是全栈真实表现（safety_guard 已负责安全闸）。
        """
        linear_x = float(getattr(msg.linear, "x", 0.0))
        angular_z = float(getattr(msg.angular, "z", 0.0))
        with self._lock:
            self._last_cmd = (linear_x, angular_z)
        self._send_control(linear_x, angular_z)

    def _send_control(self, linear_x: float, angular_z: float) -> bool:
        frame = self.session.pop_control(linear_x, angular_z)
        if frame is None:
            return False
        return self._produce_control(frame)

    def _flush_stop_zero(self) -> None:
        """会话 stop 收尾：补恰好一帧零速（pop_control 内部强制零并消耗待办）。"""
        if not self.session.control_pending():
            return
        self._send_control(0.0, 0.0)

    def _produce_control(self, frame: Dict[str, Any]) -> bool:
        producer = self.control_producer
        topic = self.session.control_topic
        if producer is None or not topic:
            return False
        try:
            producer.produce(
                topic,
                value=json.dumps(frame, ensure_ascii=False).encode("utf-8"),
                key=self.session.sim_id.encode("utf-8"),
                on_delivery=self._on_control_delivery)
        except Exception as exc:  # noqa: BLE001  发送失败计数降级，不冒泡阻断 ROS 回调
            self._send_errors += 1
            logger.warning("SIL 控制回传失败（topic=%s）：%s", topic, exc)
            return False
        return True

    def _on_control_delivery(self, err: Any, msg: Any) -> None:
        """投递证实回调（confluent_kafka 2.16 唯一可用入口是 produce(on_delivery=...)）。"""
        if err is not None:
            self._send_errors += 1
            logger.warning("SIL 控制帧投递失败：%s", err)

    # ------------------------------------------------------------------
    # 平台上报（现有契约通道）
    # ------------------------------------------------------------------
    def report_event(self, event_type: str, extra: Optional[Dict[str, Any]] = None) -> None:
        """链路事件 → ``hunter.<vid>.event``（只上报受控词表内类型 + 抑制期防风暴）。"""
        level = EVENT_LEVEL_BY_TYPE.get(event_type)
        if level is None:
            logger.info("SIL 事件（契约无此类型，仅本地留痕）：%s %s", event_type, extra or {})
            return
        now = time.time()
        last = self._last_event_ts.get(event_type, 0.0)
        if now - last < EVENT_MIN_INTERVAL_S:
            return
        self._last_event_ts[event_type] = now
        payload = {
            "vehicle_id": self.vehicle_id,
            "timestamp": int(now),
            "event_type": event_type,
            "event_level": level,
            "description": f"SIL 桥接：{event_type}",
        }
        if extra:
            payload["data"] = extra
        logger.info("SIL 事件上报：%s", json.dumps(payload, ensure_ascii=False))
        if self.event_producer is None:
            return
        try:
            from hunter_kafka.client import topic_name
            self.event_producer.produce(
                topic_name(self.vehicle_id, "event"),
                value=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                key=self.vehicle_id.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.error("SIL 事件投递失败：%s", exc)

    def report_health(self, now: Optional[float] = None) -> None:
        """链路健康 → ``hunter.<vid>.health``（默认关闭：data_agent 独占该通道）。"""
        if self.health_producer is None:
            return
        now = time.time() if now is None else now
        stats = self.session.stats(now)
        payload = {
            "vehicle_id": self.vehicle_id,
            "timestamp": int(now),
            "status": "auto_driving" if stats["sensor_fresh"] else "fault",
            "system": {
                "sil_link": {
                    "active": stats["active"],
                    "sim_id": stats["sim_id"],
                    "sensor_age_ms": stats["sensor_age_ms"],
                    "sensor_frames": stats["sensor_frames"],
                    "control_frames": stats["control_frames"],
                    "stale_episodes": stats["stale_episodes"],
                    "send_errors": self._send_errors,
                    "publish_errors": self._publish_errors,
                },
            },
        }
        try:
            from hunter_kafka.client import topic_name
            self.health_producer.produce(
                topic_name(self.vehicle_id, "health"),
                value=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                key=self.vehicle_id.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.error("SIL health 投递失败：%s", exc)

    def resolve_vehicle_id(self) -> None:
        """vehicle_id 以接入包为准（SASL 用户名 == 证书 CN == vehicle_id）。"""
        if not HAS_HUNTER_KAFKA:
            return
        path = self.config.get("kafka_properties", DEFAULT_PROPERTIES_PATH)
        if not os.path.isfile(path):
            return
        try:
            props = load_properties(path)
        except KafkaConfigError as exc:
            logger.warning("kafka.properties 读取失败：%s", exc)
            return
        props_vid = resolve_vehicle_id(props)
        if props_vid and props_vid != self.vehicle_id:
            logger.warning("vehicle_id 冲突：配置=%s 接入包=%s；以接入包为准",
                           self.vehicle_id, props_vid)
            self.vehicle_id = props_vid

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def run(self) -> None:
        """启动主循环（阻塞；SIGINT 走 finally 收拾干净，与 remote_agent 同口径）。"""
        self.resolve_vehicle_id()
        if not self.init_ros():
            raise SystemExit(1)
        if not self.init_kafka():
            self.shutdown()
            raise SystemExit(1)
        # running 已由 init_kafka() 在启动工作线程之前置位（见该方法注释），
        # **不要把它挪回这里**：挪回来就等于线程先起、标志后置，消费/看门狗/投递
        # 三个循环会瞬间退出（V0.2.6 回归点，test_init_kafka_sets_running_before_workers
        # 守着它）。
        logger.info("SIL Bridge Agent 启动：vehicle_id=%s watchdog=%dms（等待仿真 session boot 帧）",
                    self.vehicle_id, self.config.get("watchdog_ms", 500))
        try:
            while self.running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("收到 SIGINT，正在关闭 SIL 桥接")
        finally:
            self.running = False
            self.shutdown()

    def shutdown(self) -> None:
        """幂等收尾：补零速 → flush → 关消费者 → 销毁 ROS 节点。"""
        self.running = False
        # 进程退出等价于会话结束：即使没收到 stop 帧（SIGINT / systemd 重启）
        # 也补一帧零速，避免仿真自车沿用末帧指令滑行到看门狗超时。
        self.session.close()
        try:
            self._flush_stop_zero()
        except Exception as exc:  # noqa: BLE001
            logger.debug("stop 零速收尾异常：%s", exc)
        for producer in (self.control_producer, self.event_producer, self.health_producer):
            if producer is None:
                continue
            try:
                producer.flush(3.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("producer flush 异常：%s", exc)
        if self.sensor_consumer is not None:
            try:
                self.sensor_consumer.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("consumer 关闭异常：%s", exc)
            self.sensor_consumer = None
        try:
            if self.ros_node is not None and HAS_ROS and rclpy.ok():
                self.ros_node.destroy_node()
                rclpy.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ROS2 关闭异常：%s", exc)
        logger.info("SIL Bridge Agent 已关闭：%s", json.dumps(self.session.stats(), ensure_ascii=False))


def load_config(path: Optional[str]) -> Dict[str, Any]:
    """YAML 覆盖内置默认值；支持 ``sil_bridge_agent: ros__parameters:`` 或扁平结构。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg["kafka_properties"] = os.environ.get("HUNTER_KAFKA_PROPERTIES", cfg["kafka_properties"])
    if path and os.path.isfile(path) and HAS_YAML:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        section = data.get("sil_bridge_agent", data)
        cfg.update({k: v for k, v in section.get("ros__parameters", section).items()})
        logger.info("已加载配置：%s", path)
    elif path:
        logger.warning("配置文件不可用（缺文件或缺 PyYAML），使用内置默认值：%s", path)
    return cfg


def strip_ros_args(argv: list) -> list:
    """剔除 ros2 launch 注入的 ROS 参数，只留下本节点 argparse 认识的参数。

    ``launch_ros.actions.Node(name=...)`` 会无条件在命令行末尾追加
    ``--ros-args -r __node:=sil_bridge_agent``；本节点不是 rclpy 声明式参数节点，
    argparse 遇到未知参数会直接 ``exit code 2``，launch 里表现为
    ``sil_bridge_node: error: unrecognized arguments: --ros-args ...``，
    随后整条 SIL 链路无人消费 ``edge_sensor``，面板显示"SIL 等待车端"。
    """
    if not argv:
        return []
    if HAS_ROS:
        try:
            from rclpy.utilities import remove_ros_args
            return list(remove_ros_args(args=argv)[1:])
        except Exception:  # noqa: BLE001 —— 老版本 rclpy 无该函数时走手写兜底
            logger.debug("remove_ros_args 不可用，改用截断兜底")
    # 兜底：launch 只会把 ROS 参数追加在尾部，遇到 `--ros-args` 即截断；
    # 同时丢掉 ROS 段结束后可能出现的分隔符 `--`。
    cleaned = []
    for token in argv:
        if token == "--ros-args":
            break
        if token == "--":
            continue
        cleaned.append(token)
    return cleaned


def main(argv: Optional[list] = None) -> None:
    parser = argparse.ArgumentParser(description="HUNTER SIL Bridge Agent")
    parser.add_argument(
        "--config",
        default=os.environ.get("HUNTER_SIL_CONFIG", "/etc/hunter/sil_bridge_params.yaml"),
        help="YAML 参数文件（不含任何 Kafka 凭据）")
    args = parser.parse_args(strip_ros_args(sys.argv if argv is None else argv))
    agent = SilBridgeAgent(load_config(args.config))
    # systemd KillSignal=SIGINT → Python 默认抛 KeyboardInterrupt → run() 的 finally
    # 执行 shutdown()（补零速 + flush + 关节点）收拾干净再退出。
    # ⚠ 不用 SIGTERM：默认 SIGTERM 会直接终止进程、不走 finally（remote_agent 实机教训）。
    agent.run()


if __name__ == "__main__":
    main()
