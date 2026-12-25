#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""SIL Bridge Agent — HunterSim ↔ HunterEdge 真 SIL 桥接（V0.2.0）。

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
import subprocess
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
    envelope_seq,
    envelope_sim_ts,
    envelope_step_id,
    flip_lidar_payload,
    latest_sensor_topic,
    sensor_topic_candidates,
    sim_id_from_topic,
    topic_age_s,
)
from .session import (
    STREAM_LOG_PREFIX,
    SessionState,
    SimClockRelay,
    StreamRateLimiter,
    StreamTelemetry,
)
from .sil_waypoints import (
    boot_ego_ros_xy,
    parse_boot_waypoints,
    render_waypoint_yaml,
    validate_boot_waypoints,
)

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
#: ``_INVALID_ARG``）。构建子进程探针 conf 时必须剔除（V0.2.11）。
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
    # ── 统一时钟契约（V0.2.0；V0.4.1 起默认墙钟）──
    # True：ROS 消息 stamp 用信封 sim_ts（仿真时钟）；前置条件是**整条联调链路
    #   同按仿真时间轴**（仿真端发布 /clock 且各节点 use_sim_time=true）。只开本端
    #   会把非 Unix epoch 的 stamp 送进墙钟下游：sensor_fusion 新鲜度判定
    #   (this->now() 墙钟 − 消息 sim 秒戳) 恒超时 → /perception/fused_objects
    #   零发布 → 巡航判感知超时停车（2026-12-16 V0.4.0 现场）。
    # False（默认）：墙钟 stamp，与 hunter_sil.launch.py「时钟纪律」一致
    #   （SIL 固定墙钟、链路无 /clock 发布者）。控制回传帧的 sim_ts/step_id 透传
    #   由会话缓存驱动，不受本开关影响。墙钟诊断仍由 wall_ts_ns/sensor_age_ms 承载。
    "use_sim_time": False,
    # ── 仿真时钟中继（V0.5.0 E-A）──
    # sil_clock_source=sim：本 Agent 中继 /clock（rosgraph_msgs/Clock，stamp 源于
    #   上行信封 sim_ts、单调不倒退，sim_ts 停滞超 watchdog_ms 停发），且本端
    #   ROS stamp 改用 sim_ts；hunter_sil.launch.py 切 sim 档时统一给整栈注入
    #   use_sim_time:=true（并打印时钟纪律横幅）。
    # wall（默认，保持 V0.4.1 现场稳定）：墙钟 stamp、不发布 /clock。
    # ⚠ 禁止单独打开 use_sim_time=true 而下游仍墙钟（2026-12-16 V0.4.0 现场）。
    "sil_clock_source": "wall",
    "clock_topic": "/clock",
    "sensor_topic_regex": SENSOR_TOPIC_REGEX,
    "consumer_group": "hunter-sil-bridge",
    # ── Topic 发现与静默自检（V0.2.6 / V0.2.7）──
    # carla.* 是每轮仿真按 sim_id 新建的一次性主题，broker 上会长期堆积历史轮次。
    # 宽正则 + earliest 会把历史会话整个回放（旧 boot 顶掉当轮会话、旧 map_id 覆盖
    # 航点文件、历史积压堵住当轮数据）。V0.2.7 改为**启动即收敛**：看得见就直接
    # 实名订阅最新一轮，一个都看不见才退回正则；发现线程持续巡检（换轮次自动跟上、
    # 并终止旧会话），同时把「看不见 Topic」「拿不到分区」两种完全静默的失败点名。
    "topic_discovery_interval_s": 5.0,
    "idle_discovery_interval_s": 60.0,   # 无会话空闲时巡检退避上限（V0.5.5）
    "topic_discovery_timeout_s": 5.0,
    # V0.2.11：元数据探针改**子进程隔离**（meta_probe.py）：每轮巡检 spawn 短命
    # 子进程查一次 list_topics，超时父进程直接 kill——零线程、零句柄、零泄漏。
    # 现场 py-spy 证明进程内 list_topics 一旦挂起永不返回（自身 timeout 不生效），
    # V0.2.8 线程探针硬截止 / V0.2.9 连续失败重建句柄 / V0.2.10 无会话借消费者
    # 三套同进程机制全部退役；对应配置键 admin_rebuild_after_failures /
    # metadata_fallback_timeout_s / admin_degraded_retry_rounds 一并移除（旧 YAML
    # 残留键被忽略）。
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
    # ── SIL 数据处理明细（V0.3.6）──
    # 每 `stream_detail_interval_s` 打一组 `SIL 数据｜…` 行：每条上行流的
    # 「Kafka 收到 → 解码 → ROS 发布」三层计数、实测 Hz、窗口内最大到达间隔，
    # 以及每个发布器的**下游订阅者数**与 /cmd_vel 的发布者数。
    # 存在理由：`_publish_*` 解码失败原本是静默 return，与「仿真端没发」在日志里
    # 完全同形；而「发布成功但没人订阅」同样一片绿。2026-12-08 面板 depth 0.0Hz
    # 时，现场无法从车端日志判断该查仿真端限流还是查车端解码。
    "stream_detail_log": True,
    "stream_detail_interval_s": 10.0,
    # 解码/尺寸失败的单流告警限频（秒）：明细行是汇总，这条是「立即能看到」的快照。
    "decode_warn_interval_s": 10.0,
    # 首轮会话「秒结束」判据（V0.2.8）：绑定到的轮次在这么短时间内就 stop/断流，
    # 几乎必然是「启动瞬间可见的最新轮次其实已是停写的旧轮」。
    "startup_round_alive_s": 3.0,
    # ── 常驻待命与自动接入（V0.3.9）──
    # 车端不设超时等待：启动即待命，随时接收仿真端下发的新场景。
    # round_max_age_s >0：最新轮 sim_id 时间戳年龄超过该值时视为已停写的
    # 历史轮，不绑定、也不退回正则回放历史；内置默认 0 关闭（裸默认保持旧行为，
    # YAML 才设 900.0）。
    "round_max_age_s": 0.0,
    # 会话 boot 后自动调用 start_mapping_cruise（车端常驻无人值守）；
    # 内置默认 False，YAML 才开（单测与裸默认不触碰 auto_mission）。
    "auto_start_cruise": False,
    "auto_start_service": "/auto_mission/start_mapping_cruise",
    "auto_start_delay_s": 2.0,
    "auto_start_retries": 30,
    "auto_start_retry_interval_s": 1.0,
    "auto_start_service_timeout_s": 5.0,
    "standby_log_interval_s": 30.0,   # 无会话待命心跳周期（秒），<=0 关闭
    # ── 重流异步发布（V0.5.6）──
    # 点云/彩色图/深度图（大 payload 解码 + ROS publish）从 Kafka 消费线程移出到
    # 独立发布线程：现场（2026-12-24）消费线程被重流占住 ~1s → 控制帧回传的
    # sim_ts/step_id 冻结 → 仿真端 sim_lag 看门狗反复强刹。session.note_sensor 与
    # 限频仍留在消费线程（控制帧时钟权威不被拖慢），仅 decode+publish 异步。
    # 内置默认 False（裸调用 on_message 的单测路径不变），YAML 开 true。
    "async_heavy_publish": False,
}


def run_meta_probe(conf: Dict[str, Any], timeout: float) -> List[str]:
    """V0.2.11：在**独立子进程**里查一次 ``list_topics``，返回主题名列表。

    子进程为同目录 ``meta_probe.py``：conf 走 stdin JSON（凭据不进 argv），
    ``subprocess.run(timeout=timeout+1)`` 到期直接 kill 子进程——父进程
    **零线程、零句柄、零泄漏**；子进程内 librdkafka 即使再挂死也随进程消失，
    下一轮全新子进程不受本进程状态影响（现场证明毒化限定在进程内）。
    失败抛 TimeoutError / RuntimeError，由调用方记日志并保持现状。
    """
    payload = dict(conf)
    payload["__timeout__"] = float(timeout)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meta_probe.py")
    try:
        proc = subprocess.run(
            [sys.executable, script],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout + 1.0)
    except subprocess.TimeoutExpired:
        # run() 已 kill 子进程：挂死的 librdkafka 随进程消失，父进程无残留
        raise TimeoutError("子进程探针超过 %.1fs 未返回（已 kill）" % (timeout + 1.0))
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    try:
        data = json.loads(out) if out else {}
    except ValueError:
        data = {}
    if proc.returncode != 0 or "topics" not in data:
        err = data.get("error") or (proc.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError("子进程探针退出码 %s：%s" % (proc.returncode, err or "无输出"))
    return list(data["topics"])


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
        # V0.5.0 E-A：仿真时钟中继（/clock）状态机，与会话时钟缓存同源
        self.sim_clock = SimClockRelay(watchdog_ms=int(config.get("watchdog_ms", 500)))
        self._clock_pub: Any = None
        self._clock_msg_cls: Any = None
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
        # V0.2.0：当前处理帧的仿真时钟（use_sim_time 时 ROS stamp 来源；
        # 旧版仿真端无 sim_ts 字段为 None，_stamp 自动回退墙钟）。
        self._frame_sim_ts: Optional[float] = None
        self._last_event_ts: Dict[str, float] = {}
        self._send_errors = 0
        self._publish_errors = 0
        self._stale_logged = False

        # ── 重流异步发布（V0.5.6）──
        # _heavy_pending 按流只保留最新一帧（旧帧被覆盖计入 telemetry drop），
        # worker 在独立线程里 decode + publish，消费线程不再被重流解码阻塞。
        self._tls = threading.local()          # 每线程的帧时钟覆盖（_stamp 用）
        self._heavy_lock = threading.Lock()
        self._heavy_cond = threading.Condition(self._heavy_lock)
        self._heavy_pending: Dict[str, Any] = {}
        self._heavy_worker_started = False

        # ── SIL 数据处理明细（V0.3.6）──
        # telemetry 记录「Kafka 到达 → 解码 → ROS 发布」三层计数；
        # _decode_warn_ts 给「解码失败」做单流限频告警，避免逐帧刷屏同时又不能静默。
        self.telemetry = StreamTelemetry([
            STREAM_LIDAR, STREAM_RGB, STREAM_DEPTH, STREAM_IMU, STREAM_EGO_STATE])
        self._cmd_vel_sub: Any = None          # 存句柄：明细行报 /cmd_vel 发布者数
        self._delivery_errors = 0              # Kafka 投递证实回调里的失败数
        self._decode_warn_ts: Dict[str, float] = {}
        self._limiter_dropped_prev: Dict[str, int] = {}
        self._control_frames_prev = 0          # 下行帧窗口增量基准
        self._detail_ts = 0.0

        # ── 订阅收敛与静默自检（V0.2.6 / V0.2.7）──
        self._meta_conf: Optional[Dict[str, Any]] = None   # 子进程探针 conf 快照（V0.2.11）
        self._meta_probe_fn = run_meta_probe               # 可注入探针缝（单测用）
        self._sensor_topic = ""           # 已收敛到的实名 Topic（空 = 仍用正则）
        self._pending_topic = ""          # 巡检排队的换轮目标（V0.2.12，由消费线程执行）
        self._visible_sensor_topics: List[str] = []
        self._assigned_partitions = 0     # 由 on_assign / on_revoke 维护
        self._subscribe_ts = 0.0
        self._start_ts = time.time()
        # 首次静默告警延迟一个周期（启动瞬间的「无会话」是正常态，不该刷 WARN）
        self._last_silence_warn = self._start_ts
        self._first_frame_logged = False
        # 已打过「会话开始」的 sim_id：仿真端会重发 boot，不能每帧都打一条 INFO
        self._boot_logged_sim = ""

        # ── 子进程隔离探针（V0.2.11）──
        # 连续失败计数只用于「探针已恢复」日志：每轮子进程天然全新，无需重建
        # 句柄/降级重试（V0.2.8~V0.2.10 三套同进程自愈机制已退役）。
        self._meta_fail_streak = 0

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

        # ── 常驻待命与自动巡航（V0.3.9）──
        # 轮次超龄只跳过不绑定，等仿真端下发新场景后由巡检自动实名接入；
        # 会话 boot 后由独立线程（sil-arm）延迟调用 start_mapping_cruise。
        self._cruise_client: Any = None
        self._cruise_srv_type: Any = None
        self._arm_lock = threading.Lock()
        self._arm_target_sim = ""
        self._arm_due_ts = 0.0
        self._arm_attempts = 0
        self._arm_done_sim = ""
        self._stale_skip_logged = ""
        self._standby_last_ts = 0.0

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

        # V0.5.0 E-A：sim 档才建 /clock 发布器（wall 档不发布，避免多发布者）。
        # QoS：best_effort + keep_last(1)——高频时钟只保最新；rclpy TimeSource /
        # rclcpp ClockQoS 均以 best_effort 订阅，与仿真端 /clock 语义一致。
        if self.clock_source == "sim":
            try:
                from rosgraph_msgs.msg import Clock  # noqa: PLC0415  惰性导入
                clock_qos = QoSProfile(
                    reliability=ReliabilityPolicy.BEST_EFFORT,
                    history=HistoryPolicy.KEEP_LAST,
                    depth=1,
                )
                self._clock_msg_cls = Clock
                self._clock_pub = self.ros_node.create_publisher(
                    Clock, str(cfg.get("clock_topic") or "/clock"), clock_qos)
                logger.info(
                    "SIL 时钟源=sim：中继 %s（sim_ts 单调，停滞超 %dms 停发）",
                    cfg.get("clock_topic") or "/clock",
                    int(cfg.get("watchdog_ms", 500)))
            except ImportError:
                logger.warning(
                    "rosgraph_msgs 不可用，/clock 中继关闭（sim 档本端 stamp 仍用 sim_ts）")

        if HAS_TF2 and cfg.get("publish_tf", True):
            self.tf_broadcaster = TransformBroadcaster(self.ros_node)
        elif cfg.get("publish_tf", True):
            logger.warning("tf2_ros 不可用，odom→base_link TF 无法发布；"
                           "Nav2/costmap 会因缺 TF 丢帧（处置：确认 tf2_ros 已安装）")

        # /cmd_vel 由 safety_guard（nav 模式）或 auto_mission cruise（mapping 模式）发布，
        # 本 Agent 是**唯一订阅者→Kafka 回传**，不参与控制决策（真 SIL 的被测系统是全栈）。
        # V0.3.6：句柄留存，明细行报「/cmd_vel 发布者数」—— auto_mission 崩溃时
        #   这个数直接归零，比等「仿真端 edge_control_unavailable」早整整 30s。
        self._cmd_vel_sub = self.ros_node.create_subscription(
            Twist, cfg["cmd_vel_topic"], self.on_cmd_vel, 10)

        # V0.3.9：常驻无人值守——会话 boot 后自动调用 start_mapping_cruise。
        # 只在显式开启 auto_start_cruise 时建 client（内置默认关）；service client
        # 不增加订阅者，/cmd_vel 仍是唯一订阅。创建失败只 WARN，退回人工调服务。
        if bool(cfg.get("auto_start_cruise", False)):
            create_client = getattr(self.ros_node, "create_client", None)
            if callable(create_client):
                try:
                    from std_srvs.srv import Trigger
                    service = str(cfg.get("auto_start_service",
                                          "/auto_mission/start_mapping_cruise"))
                    self._cruise_srv_type = Trigger
                    # V0.4.1：client 挂独立 ReentrantCallbackGroup，与 /cmd_vel 订阅
                    # 所在的默认 MutuallyExclusive 组隔离。2026-12-16 现场：长驻进程里
                    # call_async 连续 120 次 5s 拿不到应答（服务端每次都执行了），新建
                    # 同写法的短命 probe 却 0.05s 成功——同组回调竞争下的应答回程不可
                    # 依赖，隔离回调组后再叠加脚本兜底（hunter_sil_up.sh ③）。
                    client_kwargs: Dict[str, Any] = {}
                    try:
                        from rclpy.callback_groups import (  # noqa: PLC0415
                            ReentrantCallbackGroup,
                        )
                        client_kwargs["callback_group"] = ReentrantCallbackGroup()
                    except Exception:  # noqa: BLE001  旧 rclpy 无该模块时退回默认组
                        logger.debug("ReentrantCallbackGroup 不可用，巡航 client 用默认回调组")
                    self._cruise_client = create_client(Trigger, service, **client_kwargs)
                    logger.info(
                        "SIL 自动巡航客户端已就绪：%s（会话 boot 后 %.1fs 自动调用）",
                        service, float(cfg.get("auto_start_delay_s", 2.0) or 0.0))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "SIL 自动巡航客户端创建失败（不影响 SIL 链路，可手动发起巡航）：%s",
                        exc)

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
        """ROS 时间戳（V0.2.0 统一时钟契约）。

        **默认墙钟**（``sil_clock_source=wall``，V0.4.1 起）：SIL 全栈固定墙钟、
        链路无 /clock 发布者（hunter_sil.launch.py「时钟纪律」）。只有显式
        ``use_sim_time=True`` 或 ``sil_clock_source=sim``（V0.5.0 时钟中继档）
        且当前帧携带 sim_ts 时才用仿真时钟构造 stamp（前置条件：本端发布
        /clock 且全链路各节点 use_sim_time=true，由 hunter_sil.launch.py 统一注入）。

        ⚠ 2026-12-16 现场教训（V0.4.0 回归）：只把本端切成 sim_ts、下游仍墙钟
        时，sensor_fusion 用 ``this->now()``（墙钟 epoch）减消息 sim 秒戳恒超时
        → ``/perception/fused_objects`` 零发布 → 巡航判感知超时停车，且 TF 被
        tf2 判「data from the past」整轮丢弃。
        仿真时刻与墙钟的对照另经 ``wall_ts_ns``/``sim_ts`` 在链路诊断里透出。
        """
        # V0.5.6：重流异步发布线程自带帧时钟（thread-local 覆盖），避免读到消费线程刚更新的其它帧时钟
        sim_ts = getattr(self._tls, "frame_sim_ts", self._frame_sim_ts)
        if (self.clock_source == "sim"
                or bool(self.config.get("use_sim_time", False))) and sim_ts is not None:
            from builtin_interfaces.msg import Time  # noqa: PLC0415  惰性导入
            sec = int(sim_ts)
            nanosec = int(round((sim_ts - sec) * 1e9))
            if nanosec >= 1_000_000_000:  # 浮点 rounding 边界归一
                sec += 1
                nanosec -= 1_000_000_000
            return Time(sec=sec, nanosec=max(0, nanosec))
        return self.ros_node.get_clock().now().to_msg()

    @property
    def clock_source(self) -> str:
        """SIL 时钟源档位：``sim``（中继 /clock + sim_ts stamp）或 ``wall``（默认）。"""
        source = str(self.config.get("sil_clock_source") or "wall").strip().lower()
        return "sim" if source == "sim" else "wall"

    def _publish_sim_clock(self, now: Optional[float] = None) -> bool:
        """仿真时钟中继（V0.5.0 E-A）：把会话缓存 sim_ts 以单调 stamp 发 /clock。

        只在 ``sil_clock_source=sim``、发布器就绪且会话活跃时发布；sim_ts 停滞
        超 ``watchdog_ms`` 后 :meth:`SimClockRelay.poll` 返回 None → 停发
        （下游 use_sim_time 节点随之报时钟超时，不拿旧时钟续命）。跨机抖动/
        乱序由 ``stamp = max(prev, sim_ts)`` 钳位，不产生时间倒退。
        """
        pub = self._clock_pub
        msg_cls = self._clock_msg_cls
        if pub is None or msg_cls is None or self.clock_source != "sim":
            return False
        if not self.session.active:
            return False
        stamp = self.sim_clock.poll(now)
        if stamp is None:
            return False
        sec = int(stamp)
        nanosec = int(round((stamp - sec) * 1e9))
        if nanosec >= 1_000_000_000:
            sec += 1
            nanosec -= 1_000_000_000
        try:
            from builtin_interfaces.msg import Time  # noqa: PLC0415  惰性导入
            msg = msg_cls()
            msg.clock = Time(sec=sec, nanosec=max(0, nanosec))
        except Exception as exc:  # noqa: BLE001  /clock 失败不影响传感器链路
            logger.debug("SIL /clock 构造失败：%s", exc)
            return False
        pub.publish(msg)
        return True

    def clock_loop(self) -> None:
        """仿真时钟中继线程（V0.5.0 E-A）：sim 档以 20Hz 发布 /clock。"""
        while self.running:
            if self.clock_source == "sim":
                try:
                    self._publish_sim_clock(time.time())
                except Exception as exc:  # noqa: BLE001  时钟中继异常不得终止线程
                    logger.debug("SIL /clock 发布异常：%s", exc)
            time.sleep(0.05)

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

    def _build_meta_conf(self, sensor_conf: Dict[str, Any]) -> Dict[str, Any]:
        """子进程探针 conf 快照：剔除消费者专属键 + 收紧自身超时（V0.2.11）。

        不再在父进程建 AdminClient（进程内句柄正是毒化载体）：conf 走 stdin
        交给 ``meta_probe.py``，由子进程自建 AdminClient。消费者专属键必须剔除
        （见 ``CONSUMER_ONLY_KEYS``）；librdkafka 默认 socket.timeout.ms=60s 会把
        mTLS 挂起拖满，收紧到 3s 让子进程快速放弃（metadata.request.timeout.ms
        在新版 librdkafka 已 deprecated，保留兼容）。
        """
        conf = strip_meta(sensor_conf)
        for key in CONSUMER_ONLY_KEYS:
            conf.pop(key, None)
        conf["socket.timeout.ms"] = "3000"
        conf["metadata.request.timeout.ms"] = "3000"
        conf["reconnect.backoff.ms"] = "500"
        conf["reconnect.backoff.max.ms"] = "2000"
        return conf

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
            self._meta_conf = self._build_meta_conf(sensor_conf)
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
                if self._visible_sensor_topics:
                    # V0.3.9 常驻待命：看得见轮次但最新轮已超龄 → 不绑定任何轮次、
                    # 也**不退回正则**（正则会回放历史轮），保持零订阅等新场景。
                    logger.info(
                        "SIL 待命：可见 %d 轮但最新轮已超龄（>%.0fs），不订阅任何历史轮次；"
                        "等仿真端下发新场景后由巡检每 %.0fs 自动实名接入",
                        len(self._visible_sensor_topics),
                        float(cfg.get("round_max_age_s", 0.0) or 0.0),
                        float(cfg.get("topic_discovery_interval_s", 5.0)))
                else:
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
        if bool(cfg.get("async_heavy_publish", False)):
            self._start_heavy_worker()
        threading.Thread(target=self.kafka_loop, name="sil-sensor", daemon=True).start()
        threading.Thread(target=self.producer_loop, name="sil-producer", daemon=True).start()
        threading.Thread(target=self.watchdog_loop, name="sil-watchdog", daemon=True).start()
        # V0.5.0 E-A：sim 时钟档启动 /clock 中继线程（20Hz 发布，wall 档不起）
        if self.clock_source == "sim":
            threading.Thread(target=self.clock_loop, name="sil-clock", daemon=True).start()
        # 单独一条发现线程：元数据探针是阻塞的子进程等待（硬截止 timeout+1s），放进
        # 看门狗会把断流判定一起卡住；它同时负责静默自检与「新一轮仿真换了 sim_id」的跟踪。
        # V0.2.12：本线程判出新一轮后**不再触碰 consumer 句柄**——只排队 _pending_topic，
        # 订阅动作由 sil-sensor 线程执行（跨线程 subscribe 会卡死在 cimpl 句柄串行化锁）。
        threading.Thread(target=self.discovery_loop, name="sil-discovery", daemon=True).start()
        # V0.3.9：自动巡航调度（只在 auto_start_cruise 开启且 client 建好时启动）
        if self._cruise_client is not None:
            threading.Thread(target=self.cruise_arm_loop, name="sil-arm", daemon=True).start()
        return True

    def kafka_loop(self) -> None:
        """传感器消费主循环（独立线程）。

        V0.2.12：本线程同时是换轮订阅的**唯一执行者**——poll 与 subscribe 同线程顺序
        调用，cimpl 的句柄串行化锁永不与其他线程互等（现场活体栈证明跨线程 subscribe
        会永久卡死在 Handle_serialize_enter 自旋，见 _subscribe_topic 注释）。
        """
        while self.running:
            self._apply_pending_subscribe()        # V0.2.12：执行巡检排队的换轮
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
                # V0.3.7：把 Kafka 消息自身时间戳带进 on_message 供限频判定——用处理时刻
                #   会把同一 fetch 批的连续消息判成「早到」全丢（限频丢 50~60%）。
                try:
                    _ts_type, ts_ms = msg.timestamp()
                except Exception:  # noqa: BLE001  伪造/旧版消息对象无 timestamp()
                    ts_ms = None
                frame_ts = (float(ts_ms) / 1000.0) \
                    if isinstance(ts_ms, (int, float)) and ts_ms > 0 else None
                self.on_message(msg.value(), msg.topic(), frame_ts=frame_ts)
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

    # ------------------------------------------------------------------
    # V0.2.11：子进程隔离元数据探针
    # ------------------------------------------------------------------
    def _metadata_topics(self) -> Optional[List[str]]:
        """broker 可见主题名；失败返回 None（调用方保持现状，不清空可见列表）。

        与「查询成功但一个都没有」（返回 ``[]``）必须区分：后者才是 ACL / 另一个
        集群的证据。

        V0.2.11：查询跑在**短命子进程**里（:func:`run_meta_probe`），每轮全新
        librdkafka/OpenSSL 状态，超时父进程直接 kill 子进程。现场证据（2026-12-03
        16:50 py-spy）：进程内 ``list_topics`` C 调用一旦挂起就**永不返回**（连
        librdkafka 自身 timeout 都不生效），V0.2.8 硬截止每轮泄漏一条永久阻塞的
        daemon 线程（30 分钟约 230 条），V0.2.9 同进程重建句柄与 V0.2.10 借消费者
        句柄均结构性无效——毒化限定在本进程（同配置新进程一次性探针 0.2s 成功）。
        故线程探针 / 重建句柄 / 借消费者三套同进程机制全部退役，父进程不再持有
        任何元数据句柄与探针线程。
        """
        if self._meta_conf is None:
            return None
        timeout = float(self.config.get("topic_discovery_timeout_s", 5.0))
        started = time.time()
        try:
            topics = self._meta_probe_fn(self._meta_conf, timeout)
        except Exception as exc:  # noqa: BLE001  元数据查不到不等于消费失败
            self._meta_fail_streak += 1
            logger.warning("SIL 元数据查询失败（%s），保持当前订阅", exc)
            return None
        if self._meta_fail_streak:
            logger.info("SIL 元数据探针已恢复（子进程隔离，耗时 %.2fs，连续失败 %d 轮后）",
                        time.time() - started, self._meta_fail_streak)
        self._meta_fail_streak = 0
        return topics

    def _subscribe_topic(self, topic: str) -> bool:
        """实名订阅单个 Topic（rebalance 回调必须一直挂着，否则分区静默空转）。

        ⚠ V0.2.12：只允许在**消费线程启动之前**（init_kafka 同步收敛）或 **sil-sensor
        （kafka_loop）线程内**调用。现场 py-spy 活体栈（2026-12-07，pid 6007）：poll
        in-flight 时跨线程调用 subscribe 会卡死在 confluent_kafka cimpl 的句柄串行化锁
        （``Consumer_subscribe → Handle_serialize_enter → usleep`` 自旋），**永不进入**
        ``rd_kafka_subscribe``——发现线程冻结、换轮与会话整场随之停摆。巡检线程已改为
        只排队 ``_pending_topic``，由 :meth:`_apply_pending_subscribe` 在本消费线程落地。
        """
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

    def _is_stale_round(self, topic: str, now: Optional[float] = None) -> bool:
        """常驻待命（V0.3.9）：该轮是否已超龄（视为已停写的历史轮）。

        ``round_max_age_s <= 0`` 关闭本机制（内置默认）；时间戳解析不出不据此跳过。
        """
        max_age = float(self.config.get("round_max_age_s", 0.0) or 0.0)
        if max_age <= 0.0 or not topic:
            return False
        age = topic_age_s(topic, now=now)
        return age >= 0.0 and age > max_age

    def _discover_sensor_topic(self, defer_subscribe: bool = False) -> str:
        """收敛到 broker 上「最新一轮」的 ``carla.{sim_id}.edge_sensor``。

        ``carla.*`` 是每轮仿真按 sim_id 新建的一次性主题，broker 会长期堆积历史
        轮次。宽正则 + ``earliest`` 会把历史会话整个回放（旧 boot 顶掉当轮会话、
        旧 ``map_id`` 覆盖航点文件、历史积压堵住当轮数据），所以只要看得见 Topic
        列表，就改成**实名订阅最新一轮**（sim_id 内嵌 14 位时间戳，字典序即时间序）。

        V0.2.7：本方法同时是**启动时的首轮订阅入口**（init_kafka 先调它、再决定是否
        退回正则），且换轮次时会终止旧会话。返回当前绑定的实名 Topic；看不见或查询
        失败返回空串/原值。所有失败只 WARN，绝不打断消费。

        V0.2.12：``defer_subscribe=True``（运行期巡检）时判出新一轮后**只排队**
        ``_pending_topic`` 就返回，订阅由消费线程执行——本线程绝不触碰 consumer 句柄；
        启动时 ``init_kafka`` 默认 False 直接同步订阅（那会儿 poll 线程还没启动，无串行化竞争）。
        """
        if self.sensor_consumer is None:
            return ""
        try:
            visible = self._metadata_topics()
            if visible is None:
                self._discovery_last_error = "元数据查询失败"
                return self._sensor_topic
            self._discovery_last_error = ""
            candidates = sensor_topic_candidates(visible)
            self._visible_sensor_topics = candidates
            latest = latest_sensor_topic(candidates)
            if not latest or latest == self._sensor_topic:
                self._note_round_wait(latest)
                return latest
            if self._is_stale_round(latest):
                # V0.3.9 常驻待命：最新轮已超龄 = 停写的历史轮，不绑定也不退回正则
                # 回放历史；保持当前订阅（通常为空）等仿真端下发新场景。
                if self._stale_skip_logged != latest:
                    self._stale_skip_logged = latest
                    logger.info(
                        "SIL 待命：最新轮 %s 已超龄（创建于 %.0fs 前 > %.0fs），视为已停写的"
                        "历史轮，跳过不绑定；等仿真端下发新场景后由巡检每 %.0fs 自动实名接入"
                        "（可见 %d 轮）",
                        latest, topic_age_s(latest),
                        float(self.config.get("round_max_age_s", 0.0) or 0.0),
                        float(self.config.get("topic_discovery_interval_s", 5.0)),
                        len(candidates))
                self._note_round_wait(latest)
                return self._sensor_topic
            previous = self._sensor_topic
            if defer_subscribe:
                # V0.2.12：跨线程 subscribe 会永久卡在 cimpl 句柄串行化锁（现场活体栈），
                # 运行期换轮只排队，订阅/旧会话收尾全部交给 sil-sensor 线程。
                if self._pending_topic != latest:
                    self._pending_topic = latest
                    logger.info(
                        "SIL 换轮已排队：%s → %s（订阅由消费线程执行；可见 %d 轮）",
                        previous or "正则", latest, len(candidates))
                return previous
            if not self._subscribe_topic(latest):
                return previous
            self._stale_skip_logged = ""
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

    def _apply_pending_subscribe(self) -> None:
        """V0.2.12：换轮订阅的唯一落地点——只在 sil-sensor（kafka_loop）线程调用。

        poll 与 subscribe 同线程顺序执行，cimpl 句柄串行化永不与其他线程互等；
        订阅成功后在同一处收尾旧会话（补一帧零速），保持 V0.2.6 的「换轮必须
        终止旧会话」约束不变。
        """
        topic = self._pending_topic
        if not topic:
            return
        self._pending_topic = ""
        previous = self._sensor_topic
        if topic == previous:
            return
        if not self._subscribe_topic(topic):
            return
        self._stale_skip_logged = ""
        logger.info(
            "SIL 订阅收敛：%s（可见 %d 轮：%s）；只订最新一轮，历史轮次不再回放",
            topic, len(self._visible_sensor_topics),
            ", ".join(sim_id_from_topic(t) or t for t in self._visible_sensor_topics))
        self._retire_stale_session(previous, topic)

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
        # V0.3.7：无帧时 sensor_age_ms 是 None，原 `%sms` 会打成「传感器 age=Nones」；
        #   hunter_sil_up.sh ⑥ 的 `age=[0-9.]+ms` 取不到 → 档 1 判据静默失效（现场误报档 7）。
        #   无帧显式打 "-"，有值保持 `<ms>ms`。
        age_ms = stats["sensor_age_ms"]
        logger.info(
            "SIL 发现心跳：巡检 #%d（上次 %.1fs 前%s），可见 %d 轮，订阅=%s，"
            "分区=%d，会话=%s，传感器 age=%s",
            self._discovery_round, ago,
            "" if not self._discovery_last_error
            else "，异常=%s" % self._discovery_last_error,
            len(self._visible_sensor_topics), self._sensor_topic or "正则",
            self._assigned_partitions, stats["sim_id"] or "-",
            "-" if age_ms is None else "%sms" % age_ms)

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

    def _log_standby(self, now: float) -> None:
        """常驻待命心跳（V0.3.9）：无会话时定期点名「车端已就绪，在等什么」。

        车端不设超时等待：栈起来后随时接收仿真端下发的新场景。这条 INFO 让现场
        一眼确认「待命是正常态」而不是卡死（与 10s「SIL 链路：无会话」互补）。
        """
        interval = float(self.config.get("standby_log_interval_s", 30.0) or 0.0)
        if interval <= 0.0 or now - self._standby_last_ts < interval:
            return
        self._standby_last_ts = now
        if self.session.active:
            return
        latest = latest_sensor_topic(self._visible_sensor_topics) \
            if self._visible_sensor_topics else ""
        age = topic_age_s(latest, now=now) if latest else -1.0
        age_text = ("%.0fs 前" % age) if age >= 0.0 else "未知"
        if self._sensor_topic:
            sub_text = self._sensor_topic
        elif self._visible_sensor_topics:
            sub_text = "未订阅（等待新场景）"
        else:
            sub_text = "正则（等仿真端建主题）"
        logger.info(
            "SIL 待命：车端已就绪，随时接收仿真端下发的新场景，不设超时等待"
            "（订阅=%s，可见 %d 轮，最新=%s（创建于 %s），巡检 #%d，自动巡航=%s）",
            sub_text, len(self._visible_sensor_topics),
            sim_id_from_topic(latest) or "-", age_text, self._discovery_round,
            "开" if self.config.get("auto_start_cruise", False) else "关")

    def _publisher_audience(self) -> str:
        """各发布器的**下游订阅者数**（V0.3.6）——车端链路访问的直接取证。

        SIL 最隐蔽的一种失败：帧都发出去了、日志一片绿，但订阅者为 0
        （感知节点崩了 / 没起来 / 话题名对不上），表现为「/cmd_vel 正常、车不动」。
        ``get_subscription_count`` 是 rclpy 发布器的本地计数，不需要额外节点。
        """
        parts = []
        for key in (STREAM_LIDAR, STREAM_RGB, STREAM_DEPTH, STREAM_IMU,
                    "chassis", "odom", "lio_odom"):
            pub = self.publishers.get(key)
            if pub is None:
                continue
            try:
                count = int(pub.get_subscription_count())
            except Exception:  # noqa: BLE001  伪造/旧版本 rclpy 无此方法
                count = -1
            parts.append("%s=%s" % (key, count if count >= 0 else "?"))
        # V0.3.7：Subscription.get_publisher_count() 在车端 rclpy(Humble) 已不可用——现场
        #   明细恒输出「/cmd_vel 发布者=?」（异常被吞）。改用图 API Node.count_publishers()，
        #   旧调用只作降级回退。
        try:
            cmd_pubs = int(self.ros_node.count_publishers(self.config["cmd_vel_topic"]))
        except Exception:  # noqa: BLE001
            try:
                cmd_pubs = int(self._cmd_vel_sub.get_publisher_count())
            except Exception:  # noqa: BLE001
                cmd_pubs = -1
        return "%s ｜ /cmd_vel 发布者=%s" % (
            " ".join(parts) or "-", cmd_pubs if cmd_pubs >= 0 else "?")

    #: 明细「距上次到达」判超阈的兜底下限（毫秒，V0.3.7）
    STREAM_AGE_FLOOR_MS = 1000.0
    #: 每流允许的最大到达间隔 = 标称周期的倍数（配合 stream *_fps 配置）
    STREAM_AGE_PERIOD_FACTOR = 3.0

    def _stream_age_limit_ms(
        self, stream: str, watchdog_ms: float, observed_hz: float = 0.0
    ) -> float:
        """每流「距上次到达」多久算超阈（V0.3.7；V0.5.2 实测频率自适应）。

        原用会话 ``watchdog_ms``（500ms，为 /chassis/state、/Odometry 这类 20Hz 状态流的
        停车安全语义设计）去判**所有**流：图像/深度流在仿真端被降载到 0.1~2Hz，天然
        > 500ms ⇒ 每个 10s 窗口必挂「⚠ 距上次到达超看门狗」，纯噪声把真断流淹没。
        改为每流 3×标称周期、1s 兜底下限：正常抖动不报，真停摆才报。

        V0.5.2：``{stream}_fps`` 只是车端 ROS 发布限频上限，不代表仿真端实际上行频率
        （现场建图轮 depth 上行 1Hz、配置仍 10Hz ⇒ 阈值 1s 对正常 1s 间隔误报）。
        传入窗口实测 ``observed_hz``（调用方仅在窗口收到≥2 帧时传）时取
        ``min(标称, 实测)`` 作有效频率，阈值随实际上行节奏放大。
        """
        try:
            fps = float(self.config.get("%s_fps" % stream, 0.0) or 0.0)
        except (TypeError, ValueError):
            fps = 0.0
        try:
            observed = float(observed_hz or 0.0)
        except (TypeError, ValueError):
            observed = 0.0
        if observed > 0.0:
            fps = min(fps, observed) if fps > 0.0 else observed
        if fps <= 0.0:
            return float(watchdog_ms)
        return max(self.STREAM_AGE_FLOOR_MS,
                   self.STREAM_AGE_PERIOD_FACTOR * 1000.0 / fps)

    def _log_sil_detail(self, now: float) -> None:
        """SIL 数据处理明细（V0.3.6）：每条上行流「收→解码→发」一层不漏。

        存在的理由（2026-12-08 现场）：面板 depth 0.0Hz 时，车端日志只有
        ``传感器={'depth': 15} 限频丢弃={}``——看不出是仿真端没发、还是发到了
        车端解不开、还是发出去没人订。本节把这三个环节写成一组带固定前缀
        ``SIL 数据｜`` 的多行（``hunter_sil_up.sh`` 的 ⑦ 闸门直接 grep 这个前缀）：

        1. **窗口头**：订阅到的 Topic（实名/正则）、分区数、会话、被拒帧、本窗限频丢；
        2. **逐流流水**：收 / 发 / 丢 + 实测 Hz + 窗口内最大到达间隔 + 距上次到达
           + 进程累计；零收/零发、到达但零发布、超看门狗均当场标记；
        3. **ROS 订阅者**：每个发布器的下游数量（0 ⇒ 没人听，帧等于发入虚空）；
        4. **下行**：/cmd_vel → edge_control 的帧数、末值、发送/投递失败。

        不做跨主机时延：信封里的 ``wall_ts_ns`` 是仿真机墙钟，与车端未做 NTP
        对齐（实测差数小时），相减只会计出一个无意义的数；抖动改用「同主机
        相邻帧到达间隔」，这也是能撞穿 0.5s 超时的真实量。
        """
        report = self.telemetry.report(now)
        elapsed = float(report["elapsed_s"])
        if elapsed <= 0.0:
            return
        stats = self.session.stats(now)
        # 限频丢弃取窗口增量（累计值由 10s 链路行负责）
        limiter_now = self.limiter.dropped
        limiter_win = {}
        for key, total in limiter_now.items():
            delta = int(total) - int(self._limiter_dropped_prev.get(key, 0))
            if delta > 0:
                limiter_win[key] = delta
        self._limiter_dropped_prev = {k: int(v) for k, v in limiter_now.items()}
        logger.info(
            "%s窗口 %.1fs｜订阅=%s（%s）分区=%d 会话=%s 活跃=%s 被拒帧=%d 限频丢=%s",
            STREAM_LOG_PREFIX, elapsed, self._sensor_topic or "正则",
            "实名" if self._sensor_topic else "正则", self._assigned_partitions,
            stats["sim_id"] or "无", "是" if stats["active"] else "否",
            stats["rejected_frames"], limiter_win or "{}")
        for row in report["rows"]:
            marks = []
            if row["recv"] == 0 and row["recv_total"] == 0:
                marks.append("整场未收到帧←仿真端未发/断流")
            elif row["recv"] == 0:
                marks.append("本窗口无帧")
            if row["recv"] > 0 and row["pub"] == 0:
                marks.append("到达但零发布←车端解码/尺寸失败")
            age_ms = row["age_ms"]
            # V0.5.2：按窗口实测到达频率自适应阈值（样本 ≥ 2 帧才采信，防稀疏误放大）
            observed_hz = row["hz_in"] if int(row["recv"]) >= 2 else 0.0
            if age_ms is not None and age_ms > self._stream_age_limit_ms(
                    row["stream"], stats["watchdog_ms"], observed_hz):
                marks.append("距上次到达超看门狗")
            logger.info(
                "%s %s 收=%d(%.1fHz) 发=%d(%.1fHz) 丢=%d 间隔≤%.0fms 距上次=%s 累计 %d/%d/%d%s",
                STREAM_LOG_PREFIX, row["label"], row["recv"], row["hz_in"],
                row["pub"], row["hz_out"], row["drop"], row["gap_max_ms"],
                "-" if age_ms is None else "%.0fms" % age_ms,
                row["recv_total"], row["pub_total"], row["drop_total"],
                ("  ⚠ " + "；".join(marks)) if marks else "")
        dropped_by_reason = []
        for row in report["rows"]:
            for reason, count in sorted(row["reasons"].items()):
                dropped_by_reason.append("%s:%s=%d" % (row["label"], reason, count))
        if dropped_by_reason:
            logger.info("%s 丢弃明细（累计）%s", STREAM_LOG_PREFIX,
                        " ｜ ".join(dropped_by_reason))
        logger.info("%s ROS 订阅者 %s", STREAM_LOG_PREFIX, self._publisher_audience())
        control_total = int(stats["control_frames"])
        control_delta = control_total - self._control_frames_prev
        self._control_frames_prev = control_total
        with self._lock:
            last_cmd = self._last_cmd
        logger.info(
            "%s 下行 %s→%s 帧=%d(%.1fHz) 末值 v=%.2f ω=%.2f 发送失败=%d 投递失败=%d",
            STREAM_LOG_PREFIX, self.config["cmd_vel_topic"],
            stats["control_topic"] or "-", control_delta, control_delta / elapsed,
            last_cmd[0], last_cmd[1], self._send_errors, self._delivery_errors)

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
            latest = latest_sensor_topic(self._visible_sensor_topics)
            if latest and not self._sensor_topic and self._is_stale_round(latest, now):
                logger.warning(
                    "SIL 待命：启动 %.0fs 仍无会话；可见 %d 轮但最新轮 %s 已超龄（>%.0fs），"
                    "按常驻待命策略未订阅历史轮。车端已就绪，等仿真端下发新场景后由巡检"
                    "自动实名接入（巡检 #%d）。",
                    uptime, len(self._visible_sensor_topics), latest,
                    float(self.config.get("round_max_age_s", 0.0) or 0.0),
                    self._discovery_round)
                return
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
        # V0.5.5：无会话（如 session stop 后）时指数退避到 idle_discovery_interval_s——
        # 现场结束后空转 9 分钟仍每 5s 起子进程探元数据（巡检 #846），纯浪费日志/CPU。
        idle_interval = max(
            interval, float(self.config.get("idle_discovery_interval_s", 60.0) or interval))
        wait_s = interval
        while self.running:
            self._rediscover_evt.wait(timeout=wait_s)
            self._rediscover_evt.clear()
            if not self.running:
                break
            try:
                self._discover_sensor_topic(defer_subscribe=True)   # V0.2.12：只排队，不触碰句柄
                self._diagnose_silence(time.time())
            except Exception as exc:  # noqa: BLE001  发现失败绝不影响消费
                self._discovery_last_error = str(exc)
                logger.warning("SIL Topic 发现异常（不影响消费循环）：%s", exc)
            # 会话活跃回到基础周期；空闲则逐步退避（事件唤醒仍即时重选）
            if self.session.active:
                wait_s = interval
            elif wait_s < idle_interval:
                wait_s = min(idle_interval, wait_s * 2.0)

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
        detail_interval = float(cfg.get("stream_detail_interval_s", 10.0))
        detail_on = bool(cfg.get("stream_detail_log", True)) and detail_interval > 0.0
        health_interval = float(cfg.get("health_interval_s", 1.0))
        last_stats = 0.0
        last_detail = 0.0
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
            # V0.3.6：数据处理明细与 10s 链路行同频（可单独关/调），
            #   放在看门狗线程而不是消费线程：它要读 ROS 发布器计数，
            #   不能被 Kafka 消费节奏拖住，也绝不能反过来堵住消费。
            if detail_on and now - last_detail >= detail_interval:
                last_detail = now
                self._detail_ts = now
                self._log_sil_detail(now)
            if self.health_producer is not None and now - last_health >= health_interval:
                last_health = now
                self.report_health(now)
            self._tick_heartbeat(now)
            self._log_standby(now)
            time.sleep(0.1)

    # ------------------------------------------------------------------
    # 帧处理
    # ------------------------------------------------------------------
    def _apply_boot_waypoints(self, envelope: Dict[str, Any], map_id: str) -> bool:
        """V0.5.4：优先装载 boot 帧下发的航点（仿真端沿 ego 出生车道链生成）。

        旧版只按 map_id 拷贝静态 ``sil_waypoints_<map>.yaml``，而静态航点取自
        地图 spawn 列表前若干点，与仿真端按 scene_key 散列选出的实际出生位姿
        无关——车端 mapping cruise（纯方位角 P 控制无避障）从出生点斜插首个
        静态航点会冲出路外卡死（实测 22.5m 后草地/路缘物理卡滞、全程不动）。

        Args:
            envelope: 会话 boot 信封。
            map_id: 会话 map_id（渲染注释/YAML 头用）。

        Returns:
            True 表示已用 boot 航点写入活动文件；False 时调用方回退静态航点。
        """
        target = str(self.config.get("waypoints_active_file") or "")
        if not target:
            return False
        meta = envelope_meta(envelope)
        waypoints = parse_boot_waypoints(meta)
        if not waypoints:
            logger.info(
                "boot 帧未携带 waypoints（旧版仿真端），回退静态航点文件装载")
            return False
        ok, reason = validate_boot_waypoints(waypoints, boot_ego_ros_xy(meta))
        if not ok:
            logger.warning(
                "boot 航点校验未通过（回退静态航点文件）：%s", reason)
            return False
        text = render_waypoint_yaml(waypoints, map_id or str(meta.get("map_id") or ""))
        tmp = target + ".tmp"
        try:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            # 原子替换：避免 auto_mission 热重载读到半截文件
            os.replace(tmp, target)
        except OSError:
            # 目录不可写但活动文件本身可写时退回原地覆写
            try:
                with open(target, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
            except OSError as exc:
                hint = ""
                if exc.errno in (errno.EACCES, errno.EPERM):
                    hint = (
                        "（属主问题：活动文件通常是 sudo cp 出来的 root 文件，而桥接以"
                        "普通用户运行。处置：sudo chown $(id -un) %s && sudo chmod 664 %s）"
                        % (target, target))
                logger.warning(
                    "boot 航点写入失败（不影响链路，但巡航仍用旧航点）：%s%s", exc, hint)
                return False
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        first = waypoints[0]
        logger.info(
            "boot 航点已装载：沿 ego 出生车道 %d 点（CARLA 首点=(%.2f,%.2f,yaw=%.1f°)）"
            "→ %s（下次 start_mapping_cruise 热重载生效）",
            len(waypoints), first["x"], first["y"], math.degrees(first["yaw"]), target)
        return True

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

    # ------------------------------------------------------------------
    # 自动巡航（常驻无人值守，V0.3.9）
    # ------------------------------------------------------------------
    def _schedule_auto_start(self, sim_id: str) -> None:
        """会话 boot 后安排自动调用 start_mapping_cruise（仅 auto_start_cruise 开启时）。

        仿真端下发新场景（新 sim_id）后自动重新排队；同一 sim_id 只排一次。
        """
        if not bool(self.config.get("auto_start_cruise", False)):
            return
        if not sim_id:
            return
        delay = max(0.0, float(self.config.get("auto_start_delay_s", 2.0) or 0.0))
        now = time.time()
        with self._arm_lock:
            if self._arm_target_sim == sim_id or self._arm_done_sim == sim_id:
                return
            self._arm_target_sim = sim_id
            self._arm_done_sim = ""
            self._arm_due_ts = now + delay
            self._arm_attempts = 0
        logger.info(
            "SIL 自动巡航已排队：会话 sim_id=%s 建立，%.1fs 后调用 %s（最多 %d 次，间隔 %.1fs）",
            sim_id, delay,
            str(self.config.get("auto_start_service", "/auto_mission/start_mapping_cruise")),
            int(self.config.get("auto_start_retries", 30) or 0),
            float(self.config.get("auto_start_retry_interval_s", 1.0) or 0.0))

    def _cancel_auto_start(self, sim_id: str) -> None:
        """会话 stop：取消尚未完成的自动巡航与已完成标记（同一实例重连后重新 arm）。"""
        with self._arm_lock:
            if sim_id and self._arm_target_sim == sim_id:
                self._arm_target_sim = ""
            if sim_id and self._arm_done_sim == sim_id:
                self._arm_done_sim = ""

    def cruise_arm_loop(self) -> None:
        """自动巡航调度线程：阻塞服务调用不拖慢 watchdog / 发现 / 消费。"""
        while self.running:
            try:
                self._tick_auto_start(time.time())
            except Exception as exc:  # noqa: BLE001  调度异常不得终止线程
                logger.warning("SIL 自动巡航调度异常：%s", exc)
            time.sleep(0.2)

    def _make_trigger_request(self) -> Any:
        srv_type = self._cruise_srv_type
        if srv_type is None:
            from std_srvs.srv import Trigger as srv_type  # noqa: PLC0415
            self._cruise_srv_type = srv_type
        return srv_type.Request()

    def _call_start_service(self, client: Any, target: str) -> Any:
        """调用 start_mapping_cruise，返回应答对象；未就绪/超时/异常返回 None。"""
        timeout = max(0.5, float(
            self.config.get("auto_start_service_timeout_s", 5.0) or 5.0))
        try:
            is_ready = getattr(client, "service_is_ready", None)
            if callable(is_ready) and not is_ready():
                return None
            request = self._make_trigger_request()
            future = client.call_async(request)
            if future is None:
                return None
            deadline = time.time() + timeout
            while not future.done() and time.time() < deadline:
                time.sleep(0.05)
            if not future.done():
                logger.warning(
                    "SIL 自动巡航：等待服务应答超时（%.1fs，sim_id=%s）", timeout, target)
                return None
            return future.result()
        except Exception as exc:  # noqa: BLE001  服务异常只降级重试，不向外冒泡
            logger.warning("SIL 自动巡航：服务调用异常（sim_id=%s）：%s", target, exc)
            return None

    def _tick_auto_start(self, now: float) -> bool:
        """自动巡航状态机的一次推进：到期则调用服务，成功置完成，失败重试。"""
        with self._arm_lock:
            target = self._arm_target_sim
            client = self._cruise_client
            attempts = self._arm_attempts
            due = self._arm_due_ts
        if not target or client is None or now < due:
            return False
        stats = self.session.stats(now)
        if not stats["active"] or stats["sim_id"] != target:
            with self._arm_lock:
                if self._arm_target_sim == target:
                    self._arm_target_sim = ""
            return False
        service = str(self.config.get(
            "auto_start_service", "/auto_mission/start_mapping_cruise"))
        call_started = time.time()
        resp = self._call_start_service(client, target)
        # V0.4.1：重试间隔从**阻塞调用返回之后**起算（原实现用调用前入参 now +
        # interval，而一次超时等待就 5s，把 due 远远甩在过去 ⇒ 重试退化成 5.2s
        # 连打 30 次≈157s 烧光整轮，2026-12-16 现场）。elapsed 用墙钟实测，
        # 保持单测可注入 now 的确定性。
        call_elapsed = max(0.0, time.time() - call_started)
        if resp is not None and bool(getattr(resp, "success", False)):
            message = str(getattr(resp, "message", "") or "")
            with self._arm_lock:
                self._arm_done_sim = target
                if self._arm_target_sim == target:
                    self._arm_target_sim = ""
                self._arm_attempts = attempts + 1
            logger.info(
                "SIL 自动巡航：调用 %s 成功（sim_id=%s，第 %d 次尝试）%s",
                service, target, attempts + 1, ("：%s" % message) if message else "")
            return True
        attempts += 1
        with self._arm_lock:
            self._arm_attempts = attempts
        max_retries = int(self.config.get("auto_start_retries", 30) or 0)
        if max_retries > 0 and attempts >= max_retries:
            with self._arm_lock:
                if self._arm_target_sim == target:
                    self._arm_target_sim = ""
            logger.warning(
                "SIL 自动巡航：连续 %d 次未能调用 %s（sim_id=%s）——车端链路仍在线，"
                "请手动执行 ros2 service call %s std_srvs/srv/Trigger",
                attempts, service, target, service)
            return False
        retry_interval = max(
            0.2, float(self.config.get("auto_start_retry_interval_s", 1.0) or 0.0))
        with self._arm_lock:
            if self._arm_target_sim == target:
                self._arm_due_ts = now + call_elapsed + retry_interval
        if resp is None:
            reason = "服务未就绪/应答超时"
        else:
            reason = "服务返回失败：%s" % (
                str(getattr(resp, "message", "") or "success=false"))
        logger.warning(
            "SIL 自动巡航调用未成功（第 %d/%s 次，sim_id=%s）：%s",
            attempts, max_retries if max_retries > 0 else "∞", target, reason)
        return False

    def on_message(self, raw: Any, topic: str,
                   frame_ts: Optional[float] = None) -> None:
        """处理一条上行信封（会话帧先于准入判定，迟到帧也必须按序执行）。

        ``frame_ts``：该帧自身时间戳（秒，取自 Kafka 消息 timestamp）。限频判定用它而
        不是处理时刻（原因见下方 V0.3.7 注释）；缺省（None）回退处理时刻。
        """
        envelope = decode_envelope(raw)
        if envelope is None:
            self.session.reject()
            return
        # decode_envelope 已保证 stream 为非空 str（非法信封在那里即返回 None
        # 并被 reject），此处 cast 只向类型检查器表达该不变量，不新增运行时判定。
        stream = cast(str, envelope.get("stream"))
        # V0.2.0：逐帧刷新仿真时钟缓存（use_sim_time 时 _stamp 的唯一来源；
        # 会话帧同样携带 sim_ts，boot 后的首帧 ROS 消息即可用仿真时钟）。
        self._frame_sim_ts = envelope_sim_ts(envelope)
        if stream == STREAM_SESSION:
            envelope["_topic"] = topic
            phase = self.session.handle_session(envelope)
            if phase == "boot":
                stats = self.session.stats()
                sim_id = stats["sim_id"]
                # V0.5.0 E-A：/clock 中继与上行 sim_ts 同源。新一轮会话 sim_ts 从 0
                #   重新计数，必须先 reset 解除上一轮的单调钳位；同 sim_id 重复 boot
                #   （仿真端重连重发）在单调钳位下幂等刷新。
                boot_sim_ts = envelope_sim_ts(envelope)
                if boot_sim_ts is None:
                    boot_sim_ts = envelope_sim_ts(envelope_meta(envelope))
                # 仿真端会重发 boot（重连 / 确保收到）：**同一 sim_id 的重复 boot
                # 只算一次**——否则每 100ms 一条「会话开始」+ 一次航点装载，日志
                # 被刷爆且看不出真正的轮次切换（V0.2.6 旧 Topic 回放 2 秒刷了 15 条）。
                if sim_id != self._boot_logged_sim:
                    self._boot_logged_sim = sim_id
                    self._sessions_seen += 1
                    self._session_boot_ts = time.time()
                    self._await_new_round = False   # 新一轮已到，不再等
                    self.sim_clock.reset()
                    logger.info("SIL 会话开始：sim_id=%s scene=%s map=%s watchdog=%dms",
                                sim_id, stats["scene_id"], stats["map_id"],
                                stats["watchdog_ms"])
                    # V0.2.0：run/标定/种子溯源（单实例执行时三者均空，不打扰旧日志形态）
                    if stats["run_id"] or stats["calib_version"] or stats["seed"] is not None:
                        logger.info("SIL 会话溯源：run_id=%s calib_version=%s seed=%s",
                                    stats["run_id"] or "-", stats["calib_version"] or "-",
                                    stats["seed"])
                    self._last_ego = None
                    # V0.5.4：优先用 boot 帧下发的出生车道链航点（与散列出生点自洽），
                    # 缺失/校验失败才回退按 map_id 拷贝静态航点文件。
                    if not self._apply_boot_waypoints(envelope, stats["map_id"]):
                        self._apply_map_waypoints(stats["map_id"])
                    self._schedule_auto_start(sim_id)
                if boot_sim_ts is not None:
                    self.sim_clock.note_sim_ts(boot_sim_ts)
            elif phase == "stop":
                self._boot_logged_sim = ""       # 同一实例重连时重新报「会话开始」
                logger.info("SIL 会话结束：sim_id=%s（补一帧零速后停发）", self.session.sim_id)
                self._cancel_auto_start(self.session.sim_id)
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
            # V0.3.6：payload 空（base64 非法 / 缺字段）原本与「根本没收到帧」同形。
            self._note_drop(stream, "payload 为空/base64 非法")
            return
        now = time.time()
        # 刷新链路时间戳（看门狗基准）。发布是**帧驱动**的：上行断流时本方法
        # 根本不被调用，ROS 帧自然停发 → 车端 safety_guard 的 scan_timeout/
        # cmd_timeout 超时停车语义生效，无需（也不得）伪造零速点云填充。
        # 断流的检测/告警/事件上报由 watchdog_loop 低频负责。
        # V0.3.7：提到限频**之前**——被限频丢掉的帧同样证明链路还在来数据；放在限频后
        #   会让突发流（多数帧被丢）的 sensor age 失真，甚至误判注入断流。
        # V0.5.0：HunterSim 的同步步号打在 meta.step_id（顶层信封严格只有
        #   {stream,sim_ts,wall_ts_ns,seq,meta,payload_b64}），单读顶层会恒 None
        #   → 控制回传 step_id 缺失 → 仿真端帧屏障（S-B1）误判 barrier_miss。
        step_id = envelope_step_id(envelope)
        if step_id is None:
            step_id = envelope_step_id(meta)
        frame_sim_ts = self._frame_sim_ts   # V0.5.0 E-A：_frame_sim_ts 与 sim_clock 同源
        # V0.5.5：ego_state 为会话时钟权威；混钟流（如另一套绝对时间）的 sim_ts
        #   既不推进会话时钟/步序缓存，也不推进 /clock 中继。
        clock_ok = self.session.note_sensor(
            stream, now,
            sim_ts=frame_sim_ts, step_id=step_id, seq=envelope_seq(envelope),
        )
        if frame_sim_ts is not None:
            if clock_ok:
                self.sim_clock.note_sim_ts(frame_sim_ts, now=now)
            else:
                # 混钟帧：本帧 ROS stamp 改用会话权威时钟，避免单流时间戳跳变
                self._frame_sim_ts = self.session.sim_ts
        # V0.3.7：限频用**帧自身时间戳**而不是处理时刻。consumer.poll(0.2) 逐条吐出同一
        #   fetch 批的积压消息，连续处理的时间差是微秒级；用处理时刻会把 14.9Hz 的
        #   ego_state 砍到 6.1Hz（现场 10s 窗口：收 61 + 限频丢 88 ⇒ 59% 误丢，配置 20fps）。
        #   帧时间戳缺失（伪造消息/旧版无时间戳）才回退处理时刻。
        lim_ts = float(frame_ts) if frame_ts and frame_ts > 0.0 else now
        if not self.limiter.allow(stream, lim_ts):
            # V0.5.0 E-B：限频丢弃计入车端质量快照（quality.recv.<stream>.drop）
            self.session.note_drop(stream)
            return
        # V0.3.6：准入通过 → 记一帧「到达」，与随后的「发布」凑成一条完整流水，
        #   二者之差就是「解码失败/尺寸不符」被丢的量。
        self.telemetry.note_recv(stream, now)
        # V0.5.6：重流（点云/彩色图/深度图）解码+publish 交独立线程，消费线程只做
        # 时钟/限频/入槽，避免重流解码占住消费循环导致控制帧 sim_ts 冻结。
        if (bool(self.config.get("async_heavy_publish", False))
                and stream in self._HEAVY_STREAMS):
            self._enqueue_heavy(stream, payload, meta, self._frame_sim_ts)
            return
        try:
            if stream == STREAM_LIDAR:
                published = self._publish_lidar(payload, meta)
            elif stream == STREAM_RGB:
                published = self._publish_rgb(payload, meta)
            elif stream == STREAM_DEPTH:
                published = self._publish_depth(payload, meta)
            elif stream == STREAM_IMU:
                published = self._publish_imu(payload, meta)
            elif stream == STREAM_EGO_STATE:
                published = self._publish_ego_state(payload, meta)
            else:
                published = False
        except Exception as exc:  # noqa: BLE001  单流发布失败不阻断其它流
            self._publish_errors += 1
            logger.warning("SIL 发布失败（stream=%s）：%s", stream, exc)
            return
        if published:
            self.telemetry.note_pub(stream)

    _HEAVY_STREAMS = (STREAM_LIDAR, STREAM_RGB, STREAM_DEPTH)

    def _start_heavy_worker(self) -> None:
        """启动重流异步发布线程（V0.5.6，幂等）。"""
        with self._heavy_lock:
            if self._heavy_worker_started:
                return
            self._heavy_worker_started = True
        threading.Thread(
            target=self.heavy_publish_loop, name="sil-heavy-pub", daemon=True).start()

    def _enqueue_heavy(self, stream: str, payload: bytes, meta: Dict[str, Any],
                       frame_sim_ts: Optional[float]) -> None:
        """按流只保留最新一帧入槽；被覆盖的旧帧计入 telemetry/session drop。"""
        meta_copy = dict(meta) if isinstance(meta, dict) else {}
        with self._heavy_cond:
            replaced = self._heavy_pending.get(stream) is not None
            self._heavy_pending[stream] = (payload, meta_copy, frame_sim_ts)
            self._heavy_cond.notify()
        if replaced:
            self.telemetry.note_drop(stream, "异步发布覆盖")
            self.session.note_drop(stream)

    def heavy_publish_loop(self) -> None:
        """重流发布线程（V0.5.6）：从槽里取最新帧 decode+publish，不阻塞消费线程。"""
        while self.running or self._heavy_has_pending():
            item: Optional[Any] = None
            with self._heavy_cond:
                if not self._heavy_pending and self.running:
                    self._heavy_cond.wait(timeout=0.2)
                if self._heavy_pending:
                    stream = next(iter(self._heavy_pending))
                    item = (stream,) + self._heavy_pending.pop(stream)
            if item is None:
                continue
            stream, payload, meta, frame_sim_ts = item
            self._tls.frame_sim_ts = frame_sim_ts
            try:
                self._publish_heavy(stream, payload, meta)
            finally:
                self._tls.frame_sim_ts = None

    def _heavy_has_pending(self) -> bool:
        with self._heavy_lock:
            return bool(self._heavy_pending)

    def _publish_heavy(self, stream: str, payload: bytes, meta: Dict[str, Any]) -> bool:
        """发布单帧重流（调用方为 heavy_publish_loop 或直调单测）。"""
        try:
            if stream == STREAM_LIDAR:
                published = self._publish_lidar(payload, meta)
            elif stream == STREAM_RGB:
                published = self._publish_rgb(payload, meta)
            elif stream == STREAM_DEPTH:
                published = self._publish_depth(payload, meta)
            else:
                published = False
        except Exception as exc:  # noqa: BLE001  单流发布失败不阻断其它流
            self._publish_errors += 1
            logger.warning("SIL 发布失败（stream=%s）：%s", stream, exc)
            return False
        if published:
            self.telemetry.note_pub(stream)
        return published

    def _note_drop(self, stream: str, reason: str, detail: str = "") -> None:
        """一帧解码/装配失败：计入明细 + 单流限频告警（V0.3.6）。

        这些帧以前都是**静默 return**：面板 depth 0.0Hz 时，车端日志既不说
        「没收到」也不说「收到了但解不开」，现场只能在「仿真端限流」与
        「车端解码」之间反复猜。``reason`` 用固定短名（供明细聚合计数），
        可变细节（尺寸/字节数）走 ``detail`` 只进告警文本。
        """
        self.telemetry.note_drop(stream, reason)
        # V0.5.0 E-B：解码/装配失败同样计入车端质量快照（quality.recv.<stream>.drop）
        self.session.note_drop(stream)
        interval = float(self.config.get("decode_warn_interval_s", 10.0) or 0.0)
        now = time.time()
        if interval > 0.0 and now - self._decode_warn_ts.get(stream, 0.0) < interval:
            return
        self._decode_warn_ts[stream] = now
        logger.warning("SIL 上行帧丢弃（stream=%s）：%s%s",
                       stream, reason, ("（%s）" % detail) if detail else "")

    def _header(self, frame_id: str) -> Any:
        from std_msgs.msg import Header
        header = Header()
        header.stamp = self._stamp()
        header.frame_id = frame_id
        return header

    def _publish_lidar(self, payload: bytes, meta: Dict[str, Any]) -> bool:
        """xyzI float32 → PointCloud2（Y 取反到 ROS 系）。返回是否已发布。"""
        point_bytes = int(meta.get("point_bytes") or LIDAR_POINT_BYTES)
        data = flip_lidar_payload(payload, point_bytes)
        if not data or len(data) % LIDAR_POINT_BYTES:
            # 字节数不是 xyzI(16B) 的整数倍：宁可丢帧也不产出错位点云（下游会按错点聚类）。
            self._note_drop(STREAM_LIDAR, "点云字节布局不符",
                            "bytes=%d point_bytes=%d" % (len(payload), point_bytes))
            return False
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
        return True

    def _publish_rgb(self, payload: bytes, meta: Dict[str, Any]) -> bool:
        """JPEG/PNG → rgb8 Image（编码产物解码，非裸 BGRA）。返回是否已发布。"""
        decoded = decode_rgb(payload, meta)
        if decoded is None:
            # 两种成因同形：cv2/cv2-python 未装，或上行码流损坏。vision_perception
            # 只认 rgb8，丢帧后表现就是「彩色图像超时」。
            self._note_drop(STREAM_RGB, "JPEG/PNG 解码失败",
                            "bytes=%d（cv2 未安装或码流损坏）" % len(payload))
            return False
        self.publishers[STREAM_RGB].publish(self._image_msg(decoded, self.config["camera_frame"]))
        return True

    def _publish_depth(self, payload: bytes, meta: Dict[str, Any]) -> bool:
        """32FC1 米制深度 → Image（尺寸校验不过则丢帧，不产出错位深度）。"""
        decoded = decode_depth(payload, meta)
        if decoded is None:
            # 尺寸不符时仍 publish 会让感知把障碍距离算到错误像素上；但只丢不说，
            # 面板就只剩一个 0.0Hz——故带上期望/实际尺寸点名。
            width = int(meta.get("width") or 0)
            height = int(meta.get("height") or 0)
            self._note_drop(STREAM_DEPTH, "深度尺寸不符",
                            "width=%d height=%d bytes=%d（应=%d）"
                            % (width, height, len(payload), width * height * 4))
            return False
        self.publishers[STREAM_DEPTH].publish(
            self._image_msg(decoded, self.config["camera_frame"]))
        return True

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

    def _publish_imu(self, payload: bytes, meta: Dict[str, Any]) -> bool:
        """IMU JSON → Imu（加速度真向量 / 陀螺伪向量分别翻系）。返回是否已发布。"""
        decoded = decode_imu(payload)
        if decoded is None:
            self._note_drop(STREAM_IMU, "IMU JSON 解析失败", "bytes=%d" % len(payload))
            return False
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
        return True

    def _publish_ego_state(self, payload: bytes, meta: Dict[str, Any]) -> bool:
        """自车真值 → ChassisState + Odometry（×2）+ odom→base_link TF。"""
        decoded = decode_ego_state(payload)
        if decoded is None:
            # ego_state 是**必需流**：丢它 → /chassis/state 与 /Odometry 同时断 →
            # decision_making 判 chassis_stale → ESTOP → 巡航发零速。
            self._note_drop(STREAM_EGO_STATE, "ego_state JSON 解析失败",
                            "bytes=%d（/chassis/state 与 /Odometry 会同时断流）" % len(payload))
            return False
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
        return True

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
            # _send_errors = 发送侧失败总数（含 produce() 当场抛错），保持既有口径；
            # _delivery_errors 只数本回调（Kafka 已收但 broker 拒/超时），明细行分开打。
            self._send_errors += 1
            self._delivery_errors += 1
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
        with self._arm_lock:
            arm_target = self._arm_target_sim or ""
            cruise_started = self._arm_done_sim or ""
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
                    # V0.3.9：常驻待命/自动接入可观测字段（向后兼容追加）
                    "standby": not stats["active"],
                    "visible_rounds": len(self._visible_sensor_topics),
                    "auto_start_cruise": bool(self.config.get("auto_start_cruise", False)),
                    "arm_target_sim": arm_target,
                    "cruise_started_sim": cruise_started,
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
    def _check_clock_discipline(self) -> None:
        """启动自检（V0.5.1 L4）：sim 时钟档但未由 launch 注入且 use_sim_time 未开 → WARN。

        正常路径 ``hunter_sil.launch.py sil_clock_source:=sim`` 会把整栈注入
        ``use_sim_time:=true`` 并经环境变量 ``HUNTER_SIL_CLOCK_SOURCE=sim`` 通知本节点，
        不告警；仅在「直接改 YAML 为 ``sil_clock_source: sim``」或绕过 launch 单独起桥接时
        触发——此时下游各节点仍是墙钟（use_sim_time=false），本端按 sim_ts 打 stamp
        会被 TF/融合判为远古时间全量丢弃（2026-12-16 V0.4.0 现场教训）。
        """
        if self.clock_source != "sim":
            return
        if bool(self.config.get("use_sim_time", False)):
            return
        env_clock = os.environ.get("HUNTER_SIL_CLOCK_SOURCE", "").strip().lower()
        if env_clock == "sim":
            return
        logger.warning(
            "时钟自检：sil_clock_source=sim 但 use_sim_time=false 且非 hunter_sil.launch.py 注入"
            "（HUNTER_SIL_CLOCK_SOURCE!=sim）——若下游节点仍为墙钟，消息将被 TF/融合判为"
            "远古时间丢弃；请改用 `ros2 launch hunter_bringup hunter_sil.launch.py "
            "sil_clock_source:=sim` 统一注入 use_sim_time:=true，或整条链路一致切换")

    def run(self) -> None:
        """启动主循环（阻塞；SIGINT 走 finally 收拾干净，与 remote_agent 同口径）。"""
        self.resolve_vehicle_id()
        if not self.init_ros():
            raise SystemExit(1)
        self._check_clock_discipline()
        if not self.init_kafka():
            self.shutdown()
            raise SystemExit(1)
        # running 已由 init_kafka() 在启动工作线程之前置位（见该方法注释），
        # **不要把它挪回这里**：挪回来就等于线程先起、标志后置，消费/看门狗/投递
        # 三个循环会瞬间退出（V0.2.6 回归点，test_init_kafka_sets_running_before_workers
        # 守着它）。
        logger.info(
            "SIL Bridge Agent 启动：vehicle_id=%s watchdog=%dms sil_clock_source=%s（常驻待命："
            "随时接收仿真端下发的场景，不设超时等待，等待 session boot 帧）",
            self.vehicle_id, self.config.get("watchdog_ms", 500), self.clock_source)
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
        # V0.3.6：退出前再打一次明细 = 「整轮终判」。现场只要看最后一组
        #   `SIL 数据｜` 行即可对账「收了多少/发出去多少/丢在哪一步/谁在订」，
        #   不必等下一个 10s 窗口（而该窗口在 Ctrl+C 后永远不会再来）。
        try:
            self._log_sil_detail(time.time())
        except Exception as exc:  # noqa: BLE001  收尾日志不得阻断关闭
            logger.debug("SIL 明细终判异常：%s", exc)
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
    """YAML 覆盖内置默认值；支持 ``sil_bridge_agent: ros__parameters:`` 或扁平结构。

    V0.5.0：环境变量 ``HUNTER_SIL_CLOCK_SOURCE``（sim|wall）优先于 YAML——
    hunter_sil.launch.py 的 ``sil_clock_source:=sim`` 经 sil_bridge.launch.py
    注入，无需改写 /etc 下的 YAML。
    """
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
    env_clock = os.environ.get("HUNTER_SIL_CLOCK_SOURCE", "").strip().lower()
    if env_clock in ("sim", "wall"):
        cfg["sil_clock_source"] = env_clock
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
