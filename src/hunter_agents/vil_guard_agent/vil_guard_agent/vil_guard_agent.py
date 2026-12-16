#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""VIL Guard Agent — VIL 下行虚拟约束车端守卫（V0.1.0，HunterEdge V0.4.0）。

链路（契约 carla_vil_constraint.schema.json 1.0.0 / consumer-groups carla-vil-guard）::

    HunterSim vil-mapper → Kafka carla.{sim_id}.vil_constraint（10Hz latest-wins）
      → 本 Agent（vehicle_id + 会话 boot/stop 绑定、seq 去重、ttl 失效）
      → /safety/virtual_constraint（std_msgs/String JSON）
      → safety_guard 统一仲裁（ESTOP > 碰撞 > 虚拟 > 地图围栏）

安全约定：
* **只产生约束，不产生指令**：本 Agent 不发布任何 /cmd_vel 类控制话题；
  虚拟限速/危险区最终由 safety_guard 走既有平滑/制动减速路径仲裁。
* **fail-open**：ttl 过期/会话 stop/进程退出 → 发布一次空约束
  ``{"active": false}``；断流兜底由 safety_guard 的 virtual_constraint_timeout
  参数负责（本 Agent 不伪造约束维持活性）。
* **不新增自定义 ROS 消息**：输出用 std_msgs/String 承载 JSON（.ai-rules 约束）。
* 会话信令复用 SIL 上行 ``carla.{sim_id}.edge_sensor`` 的 session 帧
  （只读 boot/stop，不消费传感器 payload，不与 sil_bridge 抢数据——
  两者 consumer group 不同，各自独立收全量）。

与 sil_bridge_agent 同形态：独立进程内自建 ROS 节点，参数经 --config YAML
覆盖内置默认；缺 rclpy/confluent_kafka 时启动即报错退出（不静默降级）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from typing import Any, Dict, Optional

from .codec import (
    CONSTRAINT_TOPIC_REGEX,
    SESSION_TOPIC_REGEX,
    VIRTUAL_CONSTRAINT_TOPIC,
    constraint_payload,
    empty_constraint_payload,
    parse_constraint,
    sim_id_from_topic,
)
from .guard import GuardState

try:
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
    HAS_ROS = True
except ImportError:
    HAS_ROS = False

try:
    from std_msgs.msg import String
    HAS_MSGS = True
except ImportError:
    HAS_MSGS = False

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    from confluent_kafka import Consumer
    HAS_KAFKA = True
except ImportError:
    HAS_KAFKA = False

try:
    from hunter_kafka.config import (
        DEFAULT_BUNDLE_DIR,
        DEFAULT_PROPERTIES_PATH,
        KafkaConfigError,
        load_conf,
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
logger = logging.getLogger("vil_guard_agent")

#: 内置默认（裸默认不碰 /etc 真实文件；部署形态由参数 YAML 提供）。
DEFAULT_CONFIG: Dict[str, Any] = {
    "vehicle_id": "HUNTER-001",
    "kafka_properties": DEFAULT_PROPERTIES_PATH,
    "kafka_bundle_dir": DEFAULT_BUNDLE_DIR,
    # 非空 = 只接受该 sim_id 的会话（多实例隔离，与 sil_bridge 同口径）
    "sim_id_filter": "",
    "consumer_group": "carla-vil-guard",
    "constraint_topic_regex": CONSTRAINT_TOPIC_REGEX,
    "session_topic_regex": SESSION_TOPIC_REGEX,
    "virtual_constraint_topic": VIRTUAL_CONSTRAINT_TOPIC,
    # ttl 看门狗判定频率（Hz）：约束 10Hz 下发，10Hz 判定足够及时
    "publish_hz": 10.0,
    "stats_log_interval_s": 10.0,
    # 非法约束帧告警限频（秒）：避免逐帧刷屏，但不得完全静默
    "invalid_warn_interval_s": 10.0,
}


class VilGuardAgent:
    """VIL 虚拟约束守卫（Kafka 消费线程 + ROS 节点/定时器）。"""

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config
        self.running = False
        self.vehicle_id = str(config.get("vehicle_id") or "HUNTER-001")
        self.guard = GuardState(
            self.vehicle_id, sim_id_filter=str(config.get("sim_id_filter") or ""))
        self.ros_node: Any = None
        self.publisher: Any = None
        self.consumer: Any = None
        self._lock = threading.RLock()
        self._published = 0
        self._empty_published = 0
        self._invalid_frames = 0
        self._invalid_reasons: Dict[str, int] = {}
        self._last_invalid_warn_ts = 0.0
        self._last_stats_ts = 0.0
        self._assigned_partitions = 0
        self._first_frame_logged = False
        self._shutdown_done = False

    # ------------------------------------------------------------------
    # ROS
    # ------------------------------------------------------------------
    def init_ros(self) -> bool:
        if not HAS_ROS or not HAS_MSGS:
            logger.error("rclpy/std_msgs 不可用（HAS_ROS=%s HAS_MSGS=%s）——"
                         "无法发布虚拟约束。处置：source ROS2 与工作空间",
                         HAS_ROS, HAS_MSGS)
            return False
        try:
            rclpy.init(args=None)
            self.ros_node = Node("vil_guard_agent")
            # 安全约束话题用 reliable + KEEP_LAST(1)：低频（≤10Hz）且 latest-wins，
            # 与传感器 best_effort 语义不同——约束丢帧会让 safety_guard 误判解除。
            qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                             history=HistoryPolicy.KEEP_LAST)
            topic = str(self.config.get("virtual_constraint_topic", VIRTUAL_CONSTRAINT_TOPIC))
            self.publisher = self.ros_node.create_publisher(String, topic, qos)
            hz = max(1.0, float(self.config.get("publish_hz", 10.0)))
            self.ros_node.create_timer(1.0 / hz, self._on_timer)
            logger.info("VIL Guard ROS 就绪：发布 %s（%.0fHz ttl 判定）", topic, hz)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("VIL Guard ROS 初始化失败：%s", exc)
            return False

    # ------------------------------------------------------------------
    # Kafka
    # ------------------------------------------------------------------
    def init_kafka(self) -> bool:
        if not HAS_KAFKA or not HAS_HUNTER_KAFKA:
            logger.error("confluent_kafka/hunter_kafka 不可用（HAS_KAFKA=%s "
                         "HAS_HUNTER_KAFKA=%s）——VIL 下行无法建立。处置："
                         "pip3 install confluent-kafka 并 source 工作空间",
                         HAS_KAFKA, HAS_HUNTER_KAFKA)
            return False
        cfg = self.config
        try:
            conf = load_conf(
                properties_path=cfg.get("kafka_properties", DEFAULT_PROPERTIES_PATH),
                bundle_dir=cfg.get("kafka_bundle_dir", DEFAULT_BUNDLE_DIR),
                client_id=f"{self.vehicle_id}-vil-guard", role="consumer",
                extra={
                    "group.id": f"{cfg['consumer_group']}-{self.vehicle_id}",
                    "enable.auto.commit": "true",
                    # 约束是易逝数据（ttl ≤ 10s）：latest 起步，重启不回放历史约束
                    # （与 edge_sensor 的 earliest 不同——那里必须拿到 boot 帧）。
                    "auto.offset.reset": "latest",
                    "topic.metadata.refresh.interval.ms": "5000",
                    "session.timeout.ms": "15000",
                    "max.poll.interval.ms": "30000",
                })
            conf = strip_meta(conf)
            conf["error_cb"] = self._on_consumer_error
            self.consumer = Consumer(conf)
            self.consumer.subscribe(
                [str(cfg.get("constraint_topic_regex", CONSTRAINT_TOPIC_REGEX)),
                 str(cfg.get("session_topic_regex", SESSION_TOPIC_REGEX))],
                on_assign=self._on_assign, on_revoke=self._on_revoke)
        except KafkaConfigError as exc:
            logger.error("VIL Guard Kafka 接入失败（启动即失败，不静默降级）：%s", exc)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error("VIL Guard Kafka 客户端构建失败：%s: %s", type(exc).__name__, exc)
            return False
        logger.info("VIL Guard Kafka 就绪：订阅 %s + %s（group=%s-%s）",
                    cfg.get("constraint_topic_regex", CONSTRAINT_TOPIC_REGEX),
                    cfg.get("session_topic_regex", SESSION_TOPIC_REGEX),
                    cfg["consumer_group"], self.vehicle_id)
        # ⚠ 循环条件 self.running 必须在启动线程之前置位（sil_bridge V0.2.6 教训）。
        self.running = True
        threading.Thread(target=self.kafka_loop, name="vil-guard", daemon=True).start()
        return True

    def kafka_loop(self) -> None:
        """约束/会话消费主循环（独立线程；单帧异常不得中断消费）。"""
        while self.running:
            consumer = self.consumer
            if consumer is None:
                time.sleep(0.2)
                continue
            try:
                msg = consumer.poll(0.2)
            except Exception as exc:  # noqa: BLE001
                logger.error("VIL Guard 轮询异常：%s", exc)
                time.sleep(1.0)
                continue
            if msg is None:
                continue
            if msg.error():
                logger.error("VIL Guard 消费错误：%s", msg.error())
                continue
            if not self._first_frame_logged:
                self._first_frame_logged = True
                logger.info("VIL Guard 首帧到达：topic=%s partition=%s offset=%s",
                            msg.topic(), msg.partition(), msg.offset())
            try:
                self.on_message(msg.value(), msg.topic())
            except Exception as exc:  # noqa: BLE001
                logger.warning("VIL Guard 帧处理异常（topic=%s）：%s", msg.topic(), exc)

    def _on_consumer_error(self, err: Any) -> None:
        """librdkafka 全局错误回调（ACL/集群/认证不会让 poll 抛异常，必须点名）。"""
        if err is None:
            return
        fatal = getattr(err, "fatal", None)
        logger.warning("VIL Guard Kafka 客户端错误：%s（fatal=%s）",
                       err, fatal() if callable(fatal) else "?")

    def _on_assign(self, consumer: Any, partitions: Any) -> None:
        parts = list(partitions or ())
        self._assigned_partitions = len(parts)
        logger.info("VIL Guard 分区已分配：%s", ", ".join(
            "%s[%d]" % (p.topic, p.partition) for p in parts) or "-")

    def _on_revoke(self, consumer: Any, partitions: Any) -> None:
        self._assigned_partitions = 0
        logger.debug("VIL Guard 分区已收回：%d 个", len(list(partitions or ())))

    # ------------------------------------------------------------------
    # 帧处理
    # ------------------------------------------------------------------
    def on_message(self, raw: bytes, topic: str) -> None:
        """处理一条 Kafka 消息：session 信令或下行约束。"""
        if topic.endswith(".edge_sensor"):
            self._handle_session_frame(raw, topic)
            return
        constraint, reason = parse_constraint(raw)
        if constraint is None:
            self._invalid_frames += 1
            self._invalid_reasons[reason] = self._invalid_reasons.get(reason, 0) + 1
            now = time.time()
            interval = float(self.config.get("invalid_warn_interval_s", 10.0))
            if now - self._last_invalid_warn_ts >= interval:
                self._last_invalid_warn_ts = now
                logger.warning("VIL Guard 非法约束帧（累计 %d，原因分布 %s）",
                               self._invalid_frames, self._invalid_reasons)
            return
        if self.guard.ingest(constraint):
            self._publish(constraint_payload(self.guard.view()))

    def _handle_session_frame(self, raw: bytes, topic: str) -> None:
        """只读 session boot/stop（传感器 payload 一律忽略，不碰 sil_bridge 的数据语义）。"""
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return
        if not isinstance(envelope, dict) or envelope.get("stream") != "session":
            return
        meta = envelope.get("meta")
        meta = meta if isinstance(meta, dict) else {}
        phase = meta.get("phase")
        sim_id = str(meta.get("sim_id") or "") or sim_id_from_topic(topic)
        if phase == "boot":
            if self.guard.handle_boot(sim_id):
                logger.info("VIL Guard 会话绑定：sim_id=%s vehicle=%s", sim_id, self.vehicle_id)
        elif phase == "stop":
            if self.guard.handle_stop(sim_id):
                # 会话收尾有活跃约束 → 立即解除（fail-open），不等 ttl
                self._publish(empty_constraint_payload(), empty=True)
                logger.info("VIL Guard 会话结束：sim_id=%s（已发空约束解除虚拟限制）", sim_id)

    # ------------------------------------------------------------------
    # 发布与 ttl 看门狗
    # ------------------------------------------------------------------
    def _publish(self, payload: str, empty: bool = False) -> None:
        publisher = self.publisher
        if publisher is None:
            return
        try:
            msg = String()
            msg.data = payload
            publisher.publish(msg)
            with self._lock:
                self._published += 1
                if empty:
                    self._empty_published += 1
        except Exception as exc:  # noqa: BLE001  发布失败计数不炸消费循环
            logger.warning("VIL Guard 发布失败：%s", exc)

    def _on_timer(self) -> None:
        """ROS 定时器：ttl 过期判定（一次性空约束）+ 周期诊断行。"""
        now = time.time()
        if self.guard.tick(now) == "expire":
            self._publish(empty_constraint_payload(), empty=True)
            logger.warning("VIL Guard 约束 ttl 过期：已发空约束（fail-open），"
                           "stats=%s", self.guard.stats(now))
        interval = float(self.config.get("stats_log_interval_s", 10.0))
        if interval > 0.0 and now - self._last_stats_ts >= interval:
            self._last_stats_ts = now
            logger.info("VIL Guard 链路：%s", self.guard.stats(now))

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        """退出收尾：活跃约束发空约束解除 → 关消费者 → 关节点（幂等）。"""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.running = False
        try:
            if self.guard.bound and self.guard.constraint_active():
                self._publish(empty_constraint_payload(), empty=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VIL Guard 收尾空约束发布失败：%s", exc)
        consumer = self.consumer
        if consumer is not None:
            try:
                consumer.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("VIL Guard 消费者关闭异常：%s", exc)
            self.consumer = None
        if self.ros_node is not None:
            try:
                self.ros_node.destroy_node()
            except Exception as exc:  # noqa: BLE001
                logger.warning("VIL Guard 节点销毁异常：%s", exc)
            self.ros_node = None
        if HAS_ROS:
            try:
                rclpy.shutdown()
            except Exception:  # noqa: BLE001  重复 shutdown 容错
                pass

    def run(self) -> int:
        if not self.init_ros():
            return 1
        if not self.init_kafka():
            self.shutdown()
            return 1
        logger.info("VIL Guard 待命：等待仿真会话 boot 与下行虚拟约束（vehicle=%s）",
                    self.vehicle_id)
        try:
            rclpy.spin(self.ros_node)
        except KeyboardInterrupt:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.error("VIL Guard spin 退出：%s", exc)
        finally:
            self.shutdown()
        return 0


def load_config(path: Optional[str]) -> Dict[str, Any]:
    """YAML 覆盖内置默认值；支持 ``vil_guard_agent: ros__parameters:`` 或扁平结构。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg["kafka_properties"] = os.environ.get("HUNTER_KAFKA_PROPERTIES", cfg["kafka_properties"])
    if path and os.path.isfile(path) and HAS_YAML:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        section = data.get("vil_guard_agent", data)
        cfg.update({k: v for k, v in section.get("ros__parameters", section).items()})
        logger.info("已加载配置：%s", path)
    elif path:
        logger.warning("配置文件不可用（缺文件或缺 PyYAML），使用内置默认值：%s", path)
    return cfg


def strip_ros_args(argv: list) -> list:
    """剔除 ros2 launch 注入的 ``--ros-args`` 段（与 sil_bridge 同教训）。"""
    if not argv:
        return []
    if HAS_ROS:
        try:
            from rclpy.utilities import remove_ros_args
            return list(remove_ros_args(args=argv)[1:])
        except Exception:  # noqa: BLE001  老版本 rclpy 无该函数时走手写兜底
            logger.debug("remove_ros_args 不可用，改用截断兜底")
    cleaned = []
    for token in argv:
        if token == "--ros-args":
            break
        if token == "--":
            continue
        cleaned.append(token)
    return cleaned


def main(argv: Optional[list] = None) -> None:
    parser = argparse.ArgumentParser(description="HUNTER VIL Guard Agent")
    parser.add_argument(
        "--config",
        default=os.environ.get("HUNTER_VIL_GUARD_CONFIG", "/etc/hunter/vil_guard_params.yaml"),
        help="YAML 参数文件（不含任何 Kafka 凭据）")
    args = parser.parse_args(strip_ros_args(sys.argv if argv is None else argv))
    agent = VilGuardAgent(load_config(args.config))
    # systemd KillSignal=SIGINT → KeyboardInterrupt → run() finally 收尾空约束。
    sys.exit(agent.run())


if __name__ == "__main__":
    main()
