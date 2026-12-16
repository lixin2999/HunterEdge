# -*- coding: utf-8 -*-
"""vil_guard 节点层单测：假 rclpy / std_msgs / confluent_kafka / hunter_kafka 驱动。

覆盖「错了不报错、只是静默不工作」的高危约定：
* 输出话题 /safety/virtual_constraint 必须 reliable（约束丢帧 = 误判解除）
* 会话 boot 绑定前不得发布任何约束；异车/异实例约束静默丢弃但计数
* stop / ttl 过期 / 进程退出必须发空约束（fail-open），不得让虚拟限制残留
本文件不依赖任何真实 ROS/Kafka，可在 Windows CI 直接 pytest 运行。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

SIM = "SIM-001"
VID = "HUNTER-001"
CONSTRAINT_TOPIC = "carla.%s.vil_constraint" % SIM
SENSOR_TOPIC = "carla.%s.edge_sensor" % SIM


# ---------------------------------------------------------------------------
# 假 ROS / Kafka 依赖
# ---------------------------------------------------------------------------
class FakeString:
    def __init__(self):
        self.data = ""


class FakePublisher:
    def __init__(self, msg_type, topic, qos):
        self.msg_type, self.topic, self.qos = msg_type, topic, qos
        self.published = []

    def publish(self, msg):
        self.published.append(msg)


class FakeNode:
    def __init__(self, name):
        self.name = name
        self.pubs = []
        self.timers = []
        self.destroyed = False

    def create_publisher(self, msg_type, topic, qos):
        pub = FakePublisher(msg_type, topic, qos)
        self.pubs.append(pub)
        return pub

    def create_timer(self, period, callback):
        self.timers.append((period, callback))
        return self.timers[-1]

    def destroy_node(self):
        self.destroyed = True


class FakeQoS:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeReliability:
    BEST_EFFORT = "BEST_EFFORT"
    RELIABLE = "RELIABLE"


class FakeHistory:
    KEEP_LAST = "KEEP_LAST"
    KEEP_ALL = "KEEP_ALL"


class FakeConsumer:
    def __init__(self, conf=None):
        self.conf = conf or {}
        self.subscribed = []
        self.closed = False

    def subscribe(self, topics, on_assign=None, on_revoke=None, on_lost=None):
        self.subscribed = list(topics)

    def poll(self, timeout):
        time.sleep(min(float(timeout), 0.05))
        return None

    def close(self):
        self.closed = True


FAKES = types.SimpleNamespace(rclpy_init=0, rclpy_shutdown=0, load_conf_calls=[])


def _fake_load_conf(*, properties_path=None, bundle_dir=None, client_id=None,
                    role="producer", acks=None, extra=None, fallback=None):
    FAKES.load_conf_calls.append({"role": role, "client_id": client_id,
                                  "extra": dict(extra or {})})
    conf = {"bootstrap.servers": "fake:9092"}
    conf.update(extra or {})
    return conf


def _install_fakes() -> None:
    """在导入被测模块前注入假依赖（HAS_* 标志在导入期确定）。"""
    def mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    def pkg(name):
        if name not in sys.modules:
            m = types.ModuleType(name)
            m.__path__ = []
            sys.modules[name] = m
        return sys.modules[name]

    pkg("rclpy")
    mod("rclpy", init=lambda args=None: FAKES.__setattr__(
        "rclpy_init", FAKES.rclpy_init + 1),
        ok=lambda: True,
        shutdown=lambda: FAKES.__setattr__("rclpy_shutdown", FAKES.rclpy_shutdown + 1),
        spin=lambda node: None)
    mod("rclpy.node", Node=FakeNode)
    mod("rclpy.qos", QoSProfile=FakeQoS, ReliabilityPolicy=FakeReliability,
        HistoryPolicy=FakeHistory)
    pkg("std_msgs")
    mod("std_msgs.msg", String=FakeString)
    mod("confluent_kafka", Consumer=FakeConsumer)

    pkg("hunter_kafka")

    class KafkaConfigError(RuntimeError):
        pass

    mod("hunter_kafka.config", DEFAULT_BUNDLE_DIR="/etc/hunter/kafka",
        DEFAULT_PROPERTIES_PATH="/etc/hunter/kafka/kafka.properties",
        KafkaConfigError=KafkaConfigError, load_conf=_fake_load_conf,
        strip_meta=lambda conf: dict(conf))


_install_fakes()

from vil_guard_agent import vil_guard_agent as mod          # noqa: E402


@pytest.fixture(autouse=True)
def _vil_fakes_per_test():
    """V0.4.0：逐用例重注本文件的假依赖。

    与 sil_bridge 的 test_sil_bridge_node 合跑时，两文件都在导入期向
    sys.modules 注入同名假模块（rclpy / std_msgs.msg / confluent_kafka 等），
    后导入者覆盖先导入者；逐用例重注保证本文件用例的延迟导入始终解析到
    本文件的假依赖，合跑与单跑行为一致。
    """
    _install_fakes()
    yield


# ---------------------------------------------------------------------------
# 脚手架
# ---------------------------------------------------------------------------
def _agent(**overrides):
    cfg = dict(mod.DEFAULT_CONFIG)
    cfg.update(overrides)
    agent = mod.VilGuardAgent(cfg)
    assert agent.init_ros() is True
    assert agent.init_kafka() is True
    return agent


def _constraint_raw(seq=1, vehicle_id=VID, sim_id=SIM, ttl_ms=1000, **over):
    body = {
        "schema_version": "1.0.0", "sim_id": sim_id, "vehicle_id": vehicle_id,
        "seq": seq, "sim_ts": 10.0, "step_id": 50,
        "constraint_type": "speed_limit", "speed_limit_ms": 0.5,
        "level": "warn", "issued_at": 1724035200.0, "ttl_ms": ttl_ms,
    }
    body.update(over)
    return json.dumps(body).encode("utf-8")


def _session_raw(phase, sim_id=SIM):
    return json.dumps({"stream": "session", "meta": {"phase": phase, "sim_id": sim_id},
                       "payload_b64": ""}).encode("utf-8")


def _boot(agent, sim_id=SIM):
    agent.on_message(_session_raw("boot", sim_id), SENSOR_TOPIC)


def _published_json(agent):
    return [json.loads(m.data) for m in agent.publisher.published]


# ---------------------------------------------------------------------------
# 配置与话题契约
# ---------------------------------------------------------------------------
def test_default_config_contract() -> None:
    cfg = mod.DEFAULT_CONFIG
    assert cfg["virtual_constraint_topic"] == "/safety/virtual_constraint"
    assert cfg["constraint_topic_regex"] == r"^carla\..+\.vil_constraint$"
    assert cfg["session_topic_regex"] == r"^carla\..+\.edge_sensor$"
    assert cfg["consumer_group"] == "carla-vil-guard"
    assert not any(("password" in k or "sasl" in k or "secret" in k) for k in cfg)


def test_publisher_qos_reliable_latest_wins() -> None:
    """约束话题必须 reliable + KEEP_LAST(1)：丢帧会让 safety_guard 误判解除。"""
    agent = _agent()
    pub = agent.publisher
    assert pub.topic == "/safety/virtual_constraint"
    assert pub.msg_type is FakeString
    assert pub.qos.reliability == FakeReliability.RELIABLE
    assert pub.qos.history == FakeHistory.KEEP_LAST
    assert pub.qos.depth == 1
    assert len(agent.ros_node.timers) == 1                 # ttl 看门狗定时器


def test_kafka_subscribes_both_regexes_with_group_suffix() -> None:
    agent = _agent()
    assert agent.consumer.subscribed == [
        r"^carla\..+\.vil_constraint$", r"^carla\..+\.edge_sensor$"]
    extra = FAKES.load_conf_calls[-1]["extra"]
    assert extra["group.id"] == "carla-vil-guard-%s" % VID
    assert extra["auto.offset.reset"] == "latest"          # 易逝约束不回放历史
    assert extra["enable.auto.commit"] == "true"
    agent.running = False


def test_load_config_nested_yaml_override() -> None:
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "p.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("vil_guard_agent:\n  ros__parameters:\n"
                     "    publish_hz: 5.0\n    sim_id_filter: \"SIM-9\"\n")
        cfg = mod.load_config(path)
    assert cfg["publish_hz"] == 5.0 and cfg["sim_id_filter"] == "SIM-9"
    assert cfg["virtual_constraint_topic"] == "/safety/virtual_constraint"


def test_strip_ros_args_keeps_own_cli() -> None:
    argv = ["vil_guard_node", "--config", "/tmp/p.yaml",
            "--ros-args", "-r", "__node:=vil_guard_agent"]
    assert mod.strip_ros_args(argv) == ["vil_guard_node", "--config", "/tmp/p.yaml"]
    assert mod.strip_ros_args([]) == []


# ---------------------------------------------------------------------------
# 会话绑定与约束转发
# ---------------------------------------------------------------------------
def test_constraint_before_boot_not_published() -> None:
    agent = _agent()
    agent.on_message(_constraint_raw(), CONSTRAINT_TOPIC)
    assert agent.publisher.published == []
    assert agent.guard.stats()["rejected_session"] == 1
    agent.running = False


def test_boot_then_constraint_publishes_active_json() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_constraint_raw(seq=7), CONSTRAINT_TOPIC)
    frames = _published_json(agent)
    assert len(frames) == 1
    assert frames[0]["active"] is True and frames[0]["seq"] == 7
    assert frames[0]["speed_limit_ms"] == 0.5
    assert frames[0]["sim_ts"] == 10.0 and frames[0]["step_id"] == 50
    agent.running = False


def test_other_vehicle_and_instance_dropped() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_constraint_raw(seq=2, vehicle_id="HUNTER-002"), CONSTRAINT_TOPIC)
    agent.on_message(_constraint_raw(seq=3, sim_id="SIM-002"), CONSTRAINT_TOPIC)
    assert agent.publisher.published == []
    st = agent.guard.stats()
    assert st["rejected_vehicle"] == 1 and st["rejected_session"] == 1
    agent.running = False


def test_latest_wins_old_seq_not_republished() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_constraint_raw(seq=5), CONSTRAINT_TOPIC)
    agent.on_message(_constraint_raw(seq=4), CONSTRAINT_TOPIC)
    frames = _published_json(agent)
    assert len(frames) == 1 and frames[0]["seq"] == 5
    agent.running = False


def test_sensor_payload_ignored_only_session_signal() -> None:
    """edge_sensor 上只读 session 信令；传感器帧不得触发任何发布。"""
    agent = _agent()
    _boot(agent)
    agent.on_message(json.dumps({"stream": "lidar", "payload_b64": ""}).encode(),
                     SENSOR_TOPIC)
    assert agent.publisher.published == []
    agent.running = False


def test_stop_publishes_empty_constraint() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_constraint_raw(), CONSTRAINT_TOPIC)
    agent.on_message(_session_raw("stop"), SENSOR_TOPIC)
    frames = _published_json(agent)
    assert frames[-1] == {"active": False}
    assert agent.guard.bound is False
    agent.running = False


def test_invalid_frame_counted_not_crashing() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(b"not json", CONSTRAINT_TOPIC)
    agent.on_message(_constraint_raw(level="critical"), CONSTRAINT_TOPIC)
    assert agent.publisher.published == []
    assert agent._invalid_frames == 2
    assert agent._invalid_reasons == {"bad_json": 1, "level": 1}
    agent.running = False


# ---------------------------------------------------------------------------
# ttl fail-open 与收尾
# ---------------------------------------------------------------------------
def test_timer_expiry_publishes_empty_once(monkeypatch) -> None:
    agent = _agent()
    _boot(agent)
    clock = [1000.0]
    monkeypatch.setattr(mod.time, "time", lambda: clock[0])
    agent.on_message(_constraint_raw(ttl_ms=500), CONSTRAINT_TOPIC)
    assert len(agent.publisher.published) == 1
    clock[0] = 1000.6                                      # 超过 ttl
    agent._on_timer()
    frames = _published_json(agent)
    assert frames[-1] == {"active": False}
    agent._on_timer()                                      # 一次性：不重复发
    assert len(agent.publisher.published) == 2
    agent.running = False


def test_shutdown_publishes_empty_when_active() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_constraint_raw(), CONSTRAINT_TOPIC)
    consumer, ros_node = agent.consumer, agent.ros_node
    agent.shutdown()
    frames = _published_json(agent)
    assert frames[-1] == {"active": False}
    assert consumer.closed is True
    assert ros_node.destroyed is True
    agent.shutdown()                                       # 幂等：不再补发
    assert len(agent.publisher.published) == len(frames)


def test_shutdown_without_session_no_empty() -> None:
    agent = _agent()
    agent.shutdown()
    assert agent.publisher.published == []
