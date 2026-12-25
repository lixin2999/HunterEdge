# -*- coding: utf-8 -*-
"""节点层单测：用假 rclpy / ROS 消息 / confluent_kafka / hunter_kafka 驱动 SilBridgeAgent。

覆盖真 SIL 闭环里「错了不报错、只是静默不工作」的高危约定：
* 话题名与 frame_id 必须等于 sensor_params.yaml（相机双层 namespace、/Odometry）
* 传感器 QoS 必须 best_effort（reliable 会因 QoS 不兼容静默收不到）
* ego_state 必须同时发 /localization/odom 与 /Odometry，并接管两条 TF
* 控制回传不限幅不平滑、seq 严格递增、stop 补恰好一帧零速
* 事件只上报受控词表内类型（自造类型/错等级会被平台判非法进 DLQ）

本文件不依赖任何真实 ROS/Kafka，可在 Windows CI 直接 pytest 或 python 运行。
"""
from __future__ import annotations

import base64
import contextlib
import errno
import json
import logging
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

SIM = "SIM-001"
OTHER = "SIM-002"
TOPIC = "carla.%s.edge_sensor" % SIM
OTHER_TOPIC = "carla.%s.edge_sensor" % OTHER


# ---------------------------------------------------------------------------
# 假 ROS / Kafka 依赖
# ---------------------------------------------------------------------------
# 假消息必须复刻 ROS 的**默认零值语义**：未赋值字段是 0.0 而不是空对象，
# 否则「朝向回落单位四元数」这类安全断言无法成立。
class _Vec3:
    def __init__(self):
        self.x = self.y = self.z = 0.0


class _Quat:
    def __init__(self):
        self.x = self.y = self.z = 0.0
        self.w = 0.0


class _Header:
    def __init__(self):
        self.stamp = None
        self.frame_id = ""


class _Pose:
    def __init__(self):
        self.position = _Vec3()
        self.orientation = _Quat()


class _PoseWithCov:
    def __init__(self):
        self.pose = _Pose()
        self.covariance = [0.0] * 36


class _Twist:
    def __init__(self):
        self.linear = _Vec3()
        self.angular = _Vec3()


class _TwistWithCov:
    def __init__(self):
        self.twist = _Twist()
        self.covariance = [0.0] * 36


class _Transform:
    def __init__(self):
        self.translation = _Vec3()
        self.rotation = _Quat()


class FakeImage:
    def __init__(self):
        self.header = _Header()
        self.height = self.width = self.step = 0
        self.encoding = ""
        self.is_bigendian = 0
        self.data = b""


class FakeImu:
    def __init__(self):
        self.header = _Header()
        self.orientation = _Quat()
        self.orientation_covariance = [0.0] * 9
        self.angular_velocity = _Vec3()
        self.angular_velocity_covariance = [0.0] * 9
        self.linear_acceleration = _Vec3()
        self.linear_acceleration_covariance = [0.0] * 9


class FakePointCloud2:
    def __init__(self):
        self.header = _Header()
        self.height = self.width = 0
        self.fields = []
        self.is_bigendian = False
        self.point_step = self.row_step = 0
        self.data = b""
        self.is_dense = False


class FakePointField:
    FLOAT32 = 7

    def __init__(self, name="", offset=0, datatype=0, count=0):
        self.name, self.offset, self.datatype, self.count = name, offset, datatype, count


class FakeTwist:
    def __init__(self):
        self.linear = _Vec3()
        self.angular = _Vec3()


class FakeTransformStamped:
    def __init__(self):
        self.header = _Header()
        self.child_frame_id = ""
        self.transform = _Transform()


class FakeOdometry:
    def __init__(self):
        self.header = _Header()
        self.child_frame_id = ""
        self.pose = _PoseWithCov()
        self.twist = _TwistWithCov()


class FakeChassisState:
    def __init__(self):
        self.header = _Header()
        self.velocity = 0.0
        self.steering_angle = 0.0
        self.battery_voltage = 0.0
        self.battery_soc = 0.0
        self.battery_current = 0.0
        self.battery_temperature = 0.0
        self.control_mode = ""
        self.vehicle_state = ""
        self.fault_code = 0
        self.motor_temperature = []


class FakeServiceClient:
    """假 service client：记录构造入参（含 callback_group），默认服务未就绪。"""

    def __init__(self, srv_type, service_name, **kwargs):
        self.srv_type = srv_type
        self.service_name = service_name
        self.kwargs = kwargs

    def service_is_ready(self):
        return False

    def call_async(self, request):
        return None


class FakeReentrantCallbackGroup:
    pass


class FakeMutuallyExclusiveCallbackGroup:
    pass


class FakeTriggerService:
    """假 std_srvs/srv/Trigger 类型。"""

    @staticmethod
    def Request():
        return types.SimpleNamespace()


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
        self.subs = []
        self.clients = []
        self.destroyed = False
        # V0.3.7：/cmd_vel 发布者数改走 Node.count_publishers()（原 get_publisher_count 不可用）
        self.publisher_counts = {}

    def count_publishers(self, topic):
        return int(self.publisher_counts.get(topic, 0))

    def create_publisher(self, msg_type, topic, qos):
        pub = FakePublisher(msg_type, topic, qos)
        self.pubs.append(pub)
        return pub

    def create_subscription(self, msg_type, topic, callback, qos):
        self.subs.append((msg_type, topic, callback, qos))
        return self.subs[-1]

    def create_client(self, srv_type, service_name, **kwargs):
        client = FakeServiceClient(srv_type, service_name, **kwargs)
        self.clients.append(client)
        return client

    def get_clock(self):
        return FakeClock()

    def destroy_node(self):
        self.destroyed = True


class _Stamp:
    sec = 1760313600
    nanosec = 500000000


CLOCK_STAMP = _Stamp()


class FakeTime:
    """builtin_interfaces/msg/Time 假类：记录 sec/nanosec 供断言。"""

    def __init__(self, sec=0, nanosec=0):
        self.sec = sec
        self.nanosec = nanosec


class FakeClockMsg:
    """rosgraph_msgs/msg/Clock 假类（V0.5.0 E-A /clock 中继）：记录 .clock。"""

    def __init__(self):
        self.clock = None


class FakeClock:
    def now(self):
        return self

    def to_msg(self):
        return CLOCK_STAMP


class FakeQoS:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeReliability:
    BEST_EFFORT = "BEST_EFFORT"
    RELIABLE = "RELIABLE"


class FakeHistory:
    KEEP_LAST = "KEEP_LAST"
    KEEP_ALL = "KEEP_ALL"


class FakeTF:
    def __init__(self, node):
        self.node = node
        self.sent = []

    def sendTransform(self, transforms):
        self.sent.append(list(transforms))


class FakeProducer:
    def __init__(self, conf=None):
        self.conf = conf or {}
        self.produced = []
        self.flushed = 0
        self.raise_on_produce = None

    def produce(self, topic, value=None, key=None, on_delivery=None, **kwargs):
        if self.raise_on_produce is not None:
            raise self.raise_on_produce
        self.produced.append({"topic": topic, "value": value, "key": key,
                              "on_delivery": on_delivery})

    def poll(self, timeout):
        return 0

    def flush(self, timeout=None):
        self.flushed += 1
        return 0


class FakeConsumer:
    """假消费者：``topics`` 模拟 broker 可见主题（用例按需覆盖实例属性）。"""

    topics: dict = {}

    def __init__(self, conf=None):
        self.conf = conf or {}
        self.subscribed = []
        self.on_assign = None
        self.on_revoke = None
        self.closed = False

    def subscribe(self, topics, on_assign=None, on_revoke=None, on_lost=None):
        self.subscribed = list(topics)
        self.on_assign = on_assign
        self.on_revoke = on_revoke

    def list_topics(self, timeout=None):
        return types.SimpleNamespace(
            topics={name: types.SimpleNamespace(partitions={0: None}) for name in self.topics})

    def poll(self, timeout):
        return None

    def close(self):
        self.closed = True


class FakeAdminClient:
    """假 AdminClient：与被消费的 Consumer **独立**，模拟 broker 元数据视图。

    V0.2.7 起发现线程不再拿消费消费者的 ``list_topics()`` 查主题（两者共用同一
    客户端句柄，长超时查询会阻塞 ``poll()``），所以用例把可见主题放在这里。
    """

    def __init__(self, conf=None):
        self.conf = conf or {}
        self.topics = {}
        self.calls = 0
        self.raise_on_list = None

    def list_topics(self, timeout=None):
        self.calls += 1
        if self.raise_on_list is not None:
            raise self.raise_on_list
        return types.SimpleNamespace(
            topics={name: types.SimpleNamespace(partitions={0: None})
                    for name in self.topics})


class _Fakes:
    """收集假依赖的调用痕迹，供断言。"""

    def __init__(self):
        self.load_conf_calls = []
        self.make_producer_calls = []
        self.rclpy_init = 0
        self.rclpy_shutdown = 0


FAKES = _Fakes()


def _fake_load_conf(*, properties_path=None, bundle_dir=None, client_id=None,
                    role="producer", acks=None, extra=None, fallback=None):
    FAKES.load_conf_calls.append({"role": role, "acks": acks, "client_id": client_id,
                                  "extra": dict(extra or {})})
    conf = {"bootstrap.servers": "fake:9092", "__properties_path__": properties_path}
    conf.update(extra or {})
    return conf


def _fake_strip_meta(conf):
    return {k: v for k, v in conf.items() if not k.startswith("__")}


def _fake_make_producer(vehicle_id, kind, **kwargs):
    FAKES.make_producer_calls.append((vehicle_id, kind))
    return FakeProducer({"kind": kind})


def _fake_topic_name(vehicle_id, kind):
    return "hunter.%s.%s" % (vehicle_id, kind)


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
        shutdown=lambda: FAKES.__setattr__("rclpy_shutdown", FAKES.rclpy_shutdown + 1))
    mod("rclpy.node", Node=FakeNode)
    mod("rclpy.qos", QoSProfile=FakeQoS, ReliabilityPolicy=FakeReliability,
        HistoryPolicy=FakeHistory)

    class _Executor:
        def __init__(self, num_threads=1):
            self.num_threads = num_threads

        def add_node(self, node):
            pass

        def spin(self):
            pass                      # 立即返回，测试不起真实 spin

    mod("rclpy.executors", MultiThreadedExecutor=_Executor)
    mod("rclpy.callback_groups",
        ReentrantCallbackGroup=FakeReentrantCallbackGroup,
        MutuallyExclusiveCallbackGroup=FakeMutuallyExclusiveCallbackGroup)

    pkg("sensor_msgs")
    mod("sensor_msgs.msg", Image=FakeImage, Imu=FakeImu, PointCloud2=FakePointCloud2,
        PointField=FakePointField)
    pkg("geometry_msgs")
    mod("geometry_msgs.msg", Twist=FakeTwist, TransformStamped=FakeTransformStamped)
    pkg("nav_msgs")
    mod("nav_msgs.msg", Odometry=FakeOdometry)
    pkg("hunter_msgs")
    mod("hunter_msgs.msg", ChassisState=FakeChassisState)
    pkg("std_msgs")
    mod("std_msgs.msg", Header=_Header)
    pkg("builtin_interfaces")
    mod("builtin_interfaces.msg", Time=FakeTime)
    pkg("rosgraph_msgs")
    mod("rosgraph_msgs.msg", Clock=FakeClockMsg)
    mod("tf2_ros", TransformBroadcaster=FakeTF)
    std_srvs_pkg = mod("std_srvs")
    std_srvs_pkg.__path__ = []
    std_srvs_pkg.srv = mod("std_srvs.srv", Trigger=FakeTriggerService)
    ck = mod("confluent_kafka", Consumer=FakeConsumer, Producer=FakeProducer)
    ck.__path__ = []                       # 让 confluent_kafka.admin 可被导入
    ck.admin = mod("confluent_kafka.admin", AdminClient=FakeAdminClient)

    pkg("hunter_kafka")
    mod("hunter_kafka.client", make_producer=_fake_make_producer,
        topic_name=_fake_topic_name)

    class KafkaConfigError(RuntimeError):
        pass

    mod("hunter_kafka.config", DEFAULT_BUNDLE_DIR="/etc/hunter/kafka",
        DEFAULT_PROPERTIES_PATH="/etc/hunter/kafka/kafka.properties",
        KafkaConfigError=KafkaConfigError, load_conf=_fake_load_conf,
        load_properties=lambda path: {}, resolve_vehicle_id=lambda props: "",
        strip_meta=_fake_strip_meta)


_install_fakes()

from sil_bridge_agent import sil_bridge_agent as mod          # noqa: E402


@pytest.fixture(autouse=True)
def _sil_fakes_per_test():
    """V0.4.0：逐用例重注本文件的假依赖。

    pytest 收集期会先导入所有测试文件：vil_guard 的 test_vil_node 同样在导入期
    注入同名假模块（std_msgs.msg 只有 String 没有 Header 等），后导入者覆盖
    sys.modules，导致本文件用例的**延迟导入**（如 _publish_lidar 里的
    ``from std_msgs.msg import Header``）解析到别家假模块而整批发布失败。
    每个用例开跑前重注一次，保证合跑与单跑行为一致。
    """
    _install_fakes()
    yield


# ---------------------------------------------------------------------------
# 日志捕获（自给自足，不依赖宿主 pytest logging 插件把 handler 挂到 root）
# ---------------------------------------------------------------------------
# V0.5.0 车端实测（Jetson / Ubuntu 22.04）：同一套用例本机 Windows（pytest 9.0.2）
# 217 passed，车端却 27 failed——所有 caplog 断言都拿到 ''，日志只以**裸消息**落到
# stderr（lastResort，无 basicConfig 的格式化前缀），INFO 级日志整体不输出：宿主上
# pytest 的捕获 handler 未挂到 root、模块 import 期的 basicConfig 也未生效（root
# 已有 handler 时它是 no-op；随后该 handler 又被移走）。为不把单测绑死在 pytest
# 版本/宿主 logging 配置上，本模块用同名 fixture 覆盖内置 caplog：handler 直接挂
# 在 "sil_bridge_agent" logger 本身上，at_level 显式设/还原级别。
class _RecordsHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.NOTSET)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class _CaplogCompat:
    def __init__(self, logger_name="sil_bridge_agent"):
        self._logger = logging.getLogger(logger_name)
        self._handler = _RecordsHandler()
        self._old_level = self._logger.level
        self._old_propagate = self._logger.propagate
        self._logger.setLevel(logging.INFO)
        self._logger.addHandler(self._handler)

    @property
    def records(self):
        return self._handler.records

    def clear(self):
        self._handler.records.clear()

    @contextlib.contextmanager
    def at_level(self, level, logger=None):
        target = logging.getLogger(logger) if logger else self._logger
        old = target.level
        target.setLevel(level)
        try:
            yield
        finally:
            target.setLevel(old)

    def close(self):
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._old_level)
        self._logger.propagate = self._old_propagate


@pytest.fixture
def caplog():
    cap = _CaplogCompat()
    yield cap
    cap.close()


# ---------------------------------------------------------------------------
# 测试脚手架
# ---------------------------------------------------------------------------
def _agent(**overrides):
    cfg = dict(mod.DEFAULT_CONFIG)
    # 默认关闭限频，避免限频干扰路由断言（限频本身在 test_session 覆盖）
    cfg.update({k: 0.0 for k in
                ("lidar_fps", "rgb_fps", "depth_fps", "imu_fps", "ego_state_fps")})
    cfg.update(overrides)
    agent = mod.SilBridgeAgent(cfg)
    assert agent.init_ros() is True
    agent.control_producer = FakeProducer()
    return agent


def _env(stream, payload=b"", meta=None, sim_ts=12.5):
    return json.dumps({
        "stream": stream, "sim_ts": sim_ts, "wall_ts_ns": 1760313600000000000,
        "seq": 1, "meta": meta or {},
        "payload_b64": base64.b64encode(payload).decode("ascii"),
    }).encode("utf-8")


def _boot(agent, sim_id=SIM, topic=TOPIC):
    agent.on_message(_env("session", b"", {"phase": "boot", "sim_id": sim_id,
                                           "scene_id": "SCN-2056", "map_id": "Town03"}), topic)


def _feed(agent, stream, payload=b"", meta=None, topic=TOPIC):
    agent.on_message(_env(stream, payload, meta), topic)


def _lidar_payload(points):
    flat = []
    for p in points:
        flat.extend(p)
    return struct.pack("<%df" % len(flat), *flat)


def _ego_payload(**over):
    body = {"speed_ms": 3.5, "velocity": [3.5, 1.0, 0.0], "yaw_rate": 0.4,
            "angular_velocity": [0.0, 0.0, 0.4],
            "pose": {"x": 10.0, "y": -2.0, "z": 0.3, "yaw": 0.5, "pitch": 0.0, "roll": 0.0}}
    body.update(over)
    return json.dumps(body).encode()


def _twist(linear_x, angular_z):
    msg = FakeTwist()
    msg.linear.x = linear_x
    msg.angular.z = angular_z
    return msg


def _frames(producer):
    return [json.loads(p["value"].decode("utf-8")) for p in producer.produced]


# ---------------------------------------------------------------------------
# 配置与话题契约
# ---------------------------------------------------------------------------
def test_default_topics_match_sensor_params() -> None:
    """话题名/frame_id 必须等于 hunter_bringup/config/sensor_params.yaml。"""
    cfg = mod.DEFAULT_CONFIG
    assert cfg["lidar_topic"] == "/lidar_points" and cfg["lidar_frame"] == "rslidar"
    # RealSense 双层 namespace：写成单层会静默无消费者
    assert cfg["rgb_topic"] == "/camera/camera/color/image_raw"
    assert cfg["depth_topic"] == "/camera/camera/depth/image_rect_raw"
    assert cfg["camera_frame"] == "camera_color_optical_frame"
    assert cfg["imu_topic"] == "/imu/data" and cfg["imu_frame"] == "imu"
    assert cfg["chassis_topic"] == "/chassis/state"
    assert cfg["odom_topic"] == "/localization/odom"
    # auto_mission mapping cruise 的巡航反馈源（lio_odom_sub_）
    assert cfg["lio_odom_topic"] == "/Odometry"
    assert cfg["cmd_vel_topic"] == "/cmd_vel"
    assert (cfg["base_frame"], cfg["odom_frame"], cfg["map_frame"]) == \
        ("base_link", "odom", "map")


def test_default_config_carries_no_credentials() -> None:
    cfg = mod.DEFAULT_CONFIG
    assert not any(("password" in k or "sasl" in k or "secret" in k) for k in cfg)
    assert cfg["kafka_properties"] == "/etc/hunter/kafka/kafka.properties"
    assert cfg["watchdog_ms"] == 500
    # data_agent 独占 health 1Hz，默认必须关闭避免双发布者
    assert cfg["enable_health_report"] is False
    # battery_soc 置 0 会引发 data_agent 事件风暴
    assert cfg["battery_soc"] > 0.0 and cfg["battery_voltage"] > 0.0


def test_strip_ros_args_keeps_own_cli() -> None:
    """ros2 launch 会追加 `--ros-args -r __node:=...`，必须剔除后再给 argparse。

    否则 argparse 报 `unrecognized arguments` 退出（exit code 2），
    SIL 链路无人消费 edge_sensor，面板长期显示"SIL 等待车端"。
    """
    argv = ["sil_bridge_node", "--config", "/tmp/p.yaml",
            "--ros-args", "-r", "__node:=sil_bridge_agent"]
    assert mod.strip_ros_args(argv) == ["sil_bridge_node", "--config", "/tmp/p.yaml"]
    # 无 ROS 参数时原样返回；ROS 段后的 `--` 分隔符也要丢掉
    assert mod.strip_ros_args(["sil_bridge_node"]) == ["sil_bridge_node"]
    assert mod.strip_ros_args(
        ["sil_bridge_node", "--ros-args", "--"]) == ["sil_bridge_node"]
    assert mod.strip_ros_args([]) == []


def test_sensor_topic_regex_is_librdkafka_regex() -> None:
    assert mod.SENSOR_TOPIC_REGEX.startswith("^")
    assert mod.SENSOR_TOPIC_REGEX == r"^carla\..+\.edge_sensor$"


def test_load_config_nested_yaml_override() -> None:
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "p.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("sil_bridge_agent:\n  ros__parameters:\n"
                     "    watchdog_ms: 800\n    sim_id_filter: \"SIM-9\"\n")
        cfg = mod.load_config(path)
    assert cfg["watchdog_ms"] == 800 and cfg["sim_id_filter"] == "SIM-9"
    assert cfg["lidar_topic"] == "/lidar_points"      # 未覆盖项保留默认


def test_load_config_flat_yaml_and_missing_file() -> None:
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "flat.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("watchdog_ms: 250\n")
        assert mod.load_config(path)["watchdog_ms"] == 250
    fallback = mod.load_config(os.path.join(root, "absent.yaml"))
    assert fallback["watchdog_ms"] == mod.DEFAULT_CONFIG["watchdog_ms"]
    assert mod.load_config(None)["rgb_topic"] == mod.DEFAULT_CONFIG["rgb_topic"]


# ---------------------------------------------------------------------------
# ROS 初始化
# ---------------------------------------------------------------------------
def test_init_ros_qos_and_subscription() -> None:
    agent = _agent()
    by_topic = {p.topic: p for p in agent.ros_node.pubs}
    for topic in ("/lidar_points", "/camera/camera/color/image_raw",
                  "/camera/camera/depth/image_rect_raw", "/imu/data", "/Odometry"):
        assert by_topic[topic].qos.reliability == FakeReliability.BEST_EFFORT
        assert by_topic[topic].qos.history == FakeHistory.KEEP_LAST
    for topic in ("/chassis/state", "/localization/odom"):
        assert by_topic[topic].qos.reliability == FakeReliability.RELIABLE
    assert len(agent.ros_node.subs) == 1
    msg_type, topic, callback, _ = agent.ros_node.subs[0]
    assert topic == "/cmd_vel" and callback == agent.on_cmd_vel
    assert msg_type is FakeTwist
    assert isinstance(agent.tf_broadcaster, FakeTF)


def test_init_ros_respects_topic_overrides() -> None:
    agent = _agent(lidar_topic="/custom_points", publish_tf=False)
    assert "/custom_points" in {p.topic for p in agent.ros_node.pubs}
    assert agent.tf_broadcaster is None


# ---------------------------------------------------------------------------
# 会话与准入
# ---------------------------------------------------------------------------
def test_boot_binds_session() -> None:
    agent = _agent()
    _boot(agent)
    assert agent.session.active is True and agent.session.sim_id == SIM
    assert agent.session.control_topic == "carla.%s.edge_control" % SIM


def test_frames_before_boot_are_rejected() -> None:
    agent = _agent()
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    assert agent.publishers["lidar"].published == []
    assert agent.session.stats()["rejected_frames"] == 1


def test_other_instance_frames_are_rejected() -> None:
    agent = _agent()
    _boot(agent)
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]),
          {"point_bytes": 16}, topic=OTHER_TOPIC)
    assert agent.publishers["lidar"].published == []
    assert agent.session.stats()["rejected_frames"] == 1


def test_invalid_envelope_rejected_without_publish() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(b"{not json", TOPIC)
    agent.on_message(json.dumps({"meta": {}}).encode(), TOPIC)
    assert agent.publishers["lidar"].published == []
    assert agent.session.stats()["rejected_frames"] == 2


def test_empty_payload_does_not_refresh_watchdog() -> None:
    agent = _agent()
    _boot(agent)
    before = agent.session.stats()["sensor_frames"]
    _feed(agent, "lidar", b"", {"point_bytes": 16})
    assert agent.session.stats()["sensor_frames"] == before


# ---------------------------------------------------------------------------
# 各流发布
# ---------------------------------------------------------------------------
def test_lidar_publish_flips_y_and_layout() -> None:
    agent = _agent()
    _boot(agent)
    raw = _lidar_payload([(1.0, 2.0, 3.0, 100.0), (-4.0, -5.0, 6.0, 0.0)])
    _feed(agent, "lidar", raw, {"point_bytes": 16, "points": 2})
    msgs = agent.publishers["lidar"].published
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg.header.frame_id == "rslidar"
    assert (msg.height, msg.width) == (1, 2)
    assert (msg.point_step, msg.row_step) == (16, 32)
    assert msg.is_bigendian is False and msg.is_dense is True
    assert [(f.name, f.offset, f.datatype) for f in msg.fields] == [
        ("x", 0, 7), ("y", 4, 7), ("z", 8, 7), ("intensity", 12, 7)]
    assert struct.unpack("<8f", bytes(msg.data)) == \
        (1.0, -2.0, 3.0, 100.0, -4.0, 5.0, 6.0, 0.0)


def test_lidar_unknown_layout_not_published() -> None:
    agent = _agent()
    _boot(agent)
    _feed(agent, "lidar", b"\x01\x02\x03", {"point_bytes": 16})
    assert agent.publishers["lidar"].published == []


def test_depth_ok_and_size_mismatch() -> None:
    agent = _agent()
    _boot(agent)
    payload = struct.pack("<4f", 1.0, 2.0, 3.0, 4.0)
    _feed(agent, "depth", payload, {"width": 2, "height": 2})
    msgs = agent.publishers["depth"].published
    assert len(msgs) == 1
    assert msgs[0].encoding == "32FC1"
    assert (msgs[0].width, msgs[0].height, msgs[0].step) == (2, 2, 8)
    assert msgs[0].header.frame_id == "camera_color_optical_frame"
    # 尺寸错位必须丢帧（错位深度比丢帧危险）
    _feed(agent, "depth", payload, {"width": 4, "height": 4})
    assert len(agent.publishers["depth"].published) == 1


def test_imu_orientation_fallback_is_identity() -> None:
    """无 ego 缓存时朝向必须是单位四元数（全零四元数非法）。"""
    agent = _agent()
    _boot(agent)
    _feed(agent, "imu", json.dumps({"accel": [0.0, 0.0, 9.81],
                                    "gyro": [0.1, 0.2, 0.3]}).encode())
    msg = agent.publishers["imu"].published[0]
    assert msg.header.frame_id == "imu"
    assert (msg.orientation.x, msg.orientation.y, msg.orientation.z, msg.orientation.w) == \
        (0.0, 0.0, 0.0, 1.0)
    assert (msg.linear_acceleration.x, msg.linear_acceleration.y,
            msg.linear_acceleration.z) == (0.0, 0.0, 9.81)
    assert (msg.angular_velocity.x, msg.angular_velocity.y, msg.angular_velocity.z) == \
        (-0.1, 0.2, -0.3)


def test_imu_uses_cached_ego_orientation() -> None:
    agent = _agent()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    _feed(agent, "imu", json.dumps({"accel": [0, 0, 9.81], "gyro": [0, 0, 0]}).encode())
    msg = agent.publishers["imu"].published[0]
    ego = agent._last_ego
    assert (msg.orientation.x, msg.orientation.y, msg.orientation.z, msg.orientation.w) == \
        ego["orientation"]


def test_ego_state_publishes_chassis_and_dual_odom() -> None:
    agent = _agent()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    assert len(agent.publishers["chassis"].published) == 1
    odom_msgs = agent.publishers["odom"].published
    lio_msgs = agent.publishers["lio_odom"].published
    assert len(odom_msgs) == 1 and len(lio_msgs) == 1
    # 同一份真值对象：航点反馈与定位严格同源，无 EKF 折算偏差
    assert odom_msgs[0] is lio_msgs[0]
    odom = odom_msgs[0]
    assert odom.header.frame_id == "odom" and odom.child_frame_id == "base_link"
    assert (odom.pose.pose.position.x, odom.pose.pose.position.y,
            odom.pose.pose.position.z) == (10.0, 2.0, 0.3)
    assert (odom.twist.twist.linear.x, odom.twist.twist.linear.y) == (3.5, -1.0)
    assert odom.twist.twist.angular.z == -0.4        # CARLA 右转 → ROS 负


def test_ego_state_tf_takes_over_ekf_and_global_localization() -> None:
    agent = _agent()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    assert len(agent.tf_broadcaster.sent) == 1
    tfs = agent.tf_broadcaster.sent[0]
    pairs = [(t.header.frame_id, t.child_frame_id) for t in tfs]
    assert ("odom", "base_link") in pairs
    assert ("map", "odom") in pairs
    odom_tf = [t for t in tfs if t.child_frame_id == "base_link"][0]
    assert (odom_tf.transform.translation.x, odom_tf.transform.translation.y) == (10.0, 2.0)
    map_tf = [t for t in tfs if t.child_frame_id == "odom"][0]
    assert map_tf.transform.rotation.w == 1.0        # 恒等


def test_map_tf_can_be_disabled() -> None:
    agent = _agent(publish_map_tf=False)
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    pairs = [(t.header.frame_id, t.child_frame_id) for t in agent.tf_broadcaster.sent[0]]
    assert pairs == [("odom", "base_link")]


def test_chassis_steering_is_ackermann_inverse_of_last_cmd() -> None:
    """δ = atan(L·ω / max(|v|,0.5))，与 auto_mission 的 ω = v·tan(δ)/L 互逆。"""
    import math
    agent = _agent(wheelbase=0.46)
    _boot(agent)
    agent.on_cmd_vel(_twist(2.0, 0.8))
    _feed(agent, "ego_state", _ego_payload())
    msg = agent.publishers["chassis"].published[0]
    assert abs(msg.steering_angle - math.atan(0.46 * 0.8 / 2.0)) < 1e-12
    assert msg.velocity == 3.5                       # 真值速度，非指令速度
    assert msg.control_mode == "AUTO" and msg.vehicle_state == "NORMAL"
    assert msg.fault_code == 0
    assert msg.battery_soc == 100.0 and msg.battery_voltage == 48.0


def test_chassis_steering_low_speed_floor() -> None:
    import math
    agent = _agent(wheelbase=0.46)
    _boot(agent)
    agent.on_cmd_vel(_twist(0.0, 0.8))               # 零速时不得除零
    _feed(agent, "ego_state", _ego_payload())
    msg = agent.publishers["chassis"].published[0]
    assert abs(msg.steering_angle - math.atan(0.46 * 0.8 / 0.5)) < 1e-12


def test_stamp_wall_clock_fallback_when_sim_time_disabled() -> None:
    """混合时钟域（use_sim_time=False）必须回退墙钟。

    CARLA 经过秒不是 epoch，当 stamp 会被 TF/消息滤波器判远古全丢（V0.1.x 历史教训）。
    """
    agent = _agent(use_sim_time=False)
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    assert agent.publishers["odom"].published[0].header.stamp is CLOCK_STAMP
    assert agent.publishers["chassis"].published[0].header.stamp is CLOCK_STAMP


def test_default_config_uses_wall_clock_stamp() -> None:
    """V0.4.1 回归守卫：默认 use_sim_time=False，stamp 用墙钟。

    2026-12-16 现场：默认切 sim_ts 而全栈其余节点是墙钟 → sensor_fusion
    用 now()(墙钟) 减 sim 秒戳恒超时 → /perception/fused_objects 零发布。
    只有仿真端发布 /clock 且全链路 use_sim_time=true 时才可切 sim_ts。
    """
    assert mod.DEFAULT_CONFIG["use_sim_time"] is False
    agent = _agent()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    assert agent.publishers["odom"].published[0].header.stamp is CLOCK_STAMP
    assert agent.publishers["chassis"].published[0].header.stamp is CLOCK_STAMP


def test_stamp_uses_envelope_sim_ts_when_sim_time_enabled() -> None:
    """显式开启 use_sim_time=True 时 stamp 用信封 sim_ts。"""
    agent = _agent(use_sim_time=True)
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    odom_stamp = agent.publishers["odom"].published[0].header.stamp
    chassis_stamp = agent.publishers["chassis"].published[0].header.stamp
    assert (odom_stamp.sec, odom_stamp.nanosec) == (12, 500000000)
    assert (chassis_stamp.sec, chassis_stamp.nanosec) == (12, 500000000)


def test_stamp_sim_ts_nanosec_rounding_carry() -> None:
    """浮点舍入使 nanosec 达到 1e9 时必须进位到秒，不得越界。"""
    agent = _agent(use_sim_time=True)
    _boot(agent)
    agent.on_message(_env("ego_state", _ego_payload(), sim_ts=3.9999999999), TOPIC)
    stamp = agent.publishers["odom"].published[0].header.stamp
    assert stamp.sec == 4 and stamp.nanosec == 0


def test_stamp_falls_back_to_wall_clock_without_sim_ts() -> None:
    """旧版仿真端信封无 sim_ts → 即使开启 sim_time 也回退墙钟，不得抛异常。"""
    agent = _agent(use_sim_time=True)
    _boot(agent)
    raw = json.dumps({"stream": "ego_state", "wall_ts_ns": 1760313600000000000,
                      "seq": 2, "meta": {},
                      "payload_b64": base64.b64encode(_ego_payload()).decode("ascii")
                      }).encode("utf-8")
    agent.on_message(raw, TOPIC)
    assert agent.publishers["odom"].published[0].header.stamp is CLOCK_STAMP


def test_publish_error_isolated_per_stream() -> None:
    agent = _agent()
    _boot(agent)

    def boom(*a, **k):
        raise RuntimeError("publish failed")

    agent._publish_lidar = boom
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    assert agent._publish_errors == 1
    # 同一批其它流必须照常发布
    _feed(agent, "ego_state", _ego_payload())
    assert len(agent.publishers["odom"].published) == 1


def test_rate_limit_drops_excess_frames() -> None:
    agent = _agent(lidar_fps=10.0)
    _boot(agent)
    raw = _env("lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    # V0.4.0：显式传同一帧时间戳（生产路径 kafka_loop 恒传 msg.timestamp()）。
    # 旧写法走墙钟回退：慢机上首帧处理耗时可能超过 100ms 限频间隔，第二帧被
    # 误放行 ⇒ 用例随机器负载偶发失败。限频语义断言不变。
    base = time.time()
    for _ in range(5):
        agent.on_message(raw, TOPIC, frame_ts=base)
    assert len(agent.publishers["lidar"].published) == 1
    assert agent.limiter.dropped.get("lidar") == 4


def test_rate_limit_uses_frame_timestamp_not_processing_time() -> None:
    """V0.3.7：同批积压帧（处理时刻挤在微秒级）按帧自身时间戳放行，不得砍半。"""
    agent = _agent(lidar_fps=10.0)
    _boot(agent)
    raw = _env("lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    base = time.time() - 5.0
    for i in range(10):
        agent.on_message(raw, TOPIC, frame_ts=base + i * 0.1)
    assert len(agent.publishers["lidar"].published) == 10
    assert agent.limiter.dropped.get("lidar", 0) == 0


def test_rate_limited_frame_still_refreshes_sensor_timestamp() -> None:
    """V0.3.7：被限频丢的帧同样证明链路在来数据，note_sensor 必须在限频之前。"""
    agent = _agent(lidar_fps=5.0)                    # 200ms 间隔，余量充足
    _boot(agent)
    raw = _env("lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    # V0.4.0：限频判定显式用帧时间戳（间隔 50ms < 200ms 必丢），不再依赖
    # 「首帧处理 + sleep 一定 < 200ms」的墙钟假设（慢机偶发放行第二帧）。
    base = time.time()
    agent.on_message(raw, TOPIC, frame_ts=base)
    assert len(agent.publishers["lidar"].published) == 1
    t0 = agent.session._last_sensor_ts
    assert t0 is not None
    time.sleep(0.05)
    agent.on_message(raw, TOPIC, frame_ts=base + 0.05)  # 50ms < 200ms → 被限频丢
    assert len(agent.publishers["lidar"].published) == 1
    assert agent.limiter.dropped.get("lidar") == 1
    assert agent.session._last_sensor_ts > t0


# ---------------------------------------------------------------------------
# 数据可观测性（V0.3.7）
# ---------------------------------------------------------------------------
def test_publisher_audience_uses_count_publishers() -> None:
    """V0.3.7：/cmd_vel 发布者改走 Node.count_publishers（现场恒为 ?）。"""
    agent = _agent()
    agent.ros_node.publisher_counts["/cmd_vel"] = 2
    out = agent._publisher_audience()
    assert "/cmd_vel 发布者=2" in out


def test_publisher_audience_cmd_vel_unknown_when_graph_fails() -> None:
    agent = _agent()

    def _boom(topic):
        raise RuntimeError("graph unavailable")

    agent.ros_node.count_publishers = _boom
    out = agent._publisher_audience()
    assert "/cmd_vel 发布者=?" in out


def test_stream_age_limit_is_per_stream() -> None:
    """V0.3.7：阈值 = max(1000ms, 3×周期)，不再用 500ms 会话看门狗判所有流。"""
    agent = _agent(lidar_fps=10.0, rgb_fps=2.0, depth_fps=1.0, imu_fps=50.0)
    assert agent._stream_age_limit_ms("depth", 500.0) == 3000.0
    assert agent._stream_age_limit_ms("rgb", 500.0) == 1500.0
    assert agent._stream_age_limit_ms("lidar", 500.0) == 1000.0
    assert agent._stream_age_limit_ms("imu", 500.0) == 1000.0
    agent.config["depth_fps"] = 0.0                 # 未配置限频 → 回退会话看门狗
    assert agent._stream_age_limit_ms("depth", 500.0) == 500.0


def test_stream_age_limit_adapts_to_observed_rate() -> None:
    """V0.5.2：配置 fps 是上限；实测到达频率更低时阈值按实测放大。"""
    agent = _agent(lidar_fps=10.0, rgb_fps=10.0, depth_fps=10.0, imu_fps=50.0)
    assert agent._stream_age_limit_ms("depth", 500.0, observed_hz=1.0) == 3000.0
    # 实测高于标称时仍按标称（不得放宽原来的 3×标称周期）
    assert agent._stream_age_limit_ms("depth", 500.0, observed_hz=20.0) == 1000.0
    # 未传 / 0 保持原口径
    assert agent._stream_age_limit_ms("depth", 500.0) == 1000.0


def test_sil_detail_depth_1hz_not_marked_with_default_fps(caplog) -> None:
    """V0.5.2：depth 配置 10Hz 但实际 1Hz 到达时，2s 帧龄不再误挂超看门狗。"""
    now = time.time()
    agent = _agent(depth_fps=10.0)
    _boot(agent)
    for i in range(10):
        agent.telemetry.note_recv("depth", now - 11.0 + i)  # 10s 窗口 10 帧 → 1Hz
    agent.telemetry.note_pub("depth")
    agent.telemetry._win_start = now - 10.0
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_sil_detail(now)
    rows = [r.getMessage() for r in caplog.records if " 深度图 " in r.getMessage()]
    assert len(rows) == 1 and "距上次到达超看门狗" not in rows[0]


def test_sil_detail_marks_age_only_beyond_stream_limit(caplog) -> None:
    """V0.3.7：depth 400ms 不再被 500ms 看门狗误标；超过每流阈值才挂 ⚠。"""
    now = time.time()
    agent = _agent(depth_fps=1.0)                    # 阈值 3000ms
    _boot(agent)
    agent.telemetry.note_recv("depth", now - 0.4)
    agent.telemetry.note_pub("depth")
    agent.telemetry._win_start = now - 10.0
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_sil_detail(now)
    rows = [r.getMessage() for r in caplog.records if " 深度图 " in r.getMessage()]
    assert len(rows) == 1 and "距上次到达超看门狗" not in rows[0]

    caplog.clear()
    agent2 = _agent(depth_fps=1.0)
    _boot(agent2)
    agent2.telemetry.note_recv("depth", now - 3.5)   # 3500ms > 3000ms
    agent2.telemetry.note_pub("depth")
    agent2.telemetry._win_start = now - 10.0
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent2._log_sil_detail(now)
    rows = [r.getMessage() for r in caplog.records if " 深度图 " in r.getMessage()]
    assert len(rows) == 1 and "距上次到达超看门狗" in rows[0]


# ---------------------------------------------------------------------------
# 控制回传
# ---------------------------------------------------------------------------
def test_cmd_vel_produces_control_frame_without_clamping() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_cmd_vel(_twist(9.0, -3.0))              # 超常值也不得被桥接层加工
    frames = _frames(agent.control_producer)
    assert len(frames) == 1
    assert frames[0]["linear_x"] == 9.0 and frames[0]["angular_z"] == -3.0
    assert frames[0]["seq"] == 1
    assert frames[0]["wall_ts_ns"] > 0
    produced = agent.control_producer.produced[0]
    assert produced["topic"] == "carla.%s.edge_control" % SIM
    assert produced["key"] == SIM.encode("utf-8")
    # confluent_kafka 2.16 唯一可用投递证实入口
    assert produced["on_delivery"] == agent._on_control_delivery


def test_control_seq_strictly_increasing() -> None:
    agent = _agent()
    _boot(agent)
    for i in range(4):
        agent.on_cmd_vel(_twist(1.0 + i, 0.1))
    seqs = [f["seq"] for f in _frames(agent.control_producer)]
    assert seqs == [1, 2, 3, 4]


def test_reverse_command_preserved() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_cmd_vel(_twist(-1.5, 0.0))
    assert _frames(agent.control_producer)[0]["linear_x"] == -1.5


def test_cmd_vel_before_boot_not_produced() -> None:
    agent = _agent()
    agent.on_cmd_vel(_twist(1.0, 0.0))
    assert agent.control_producer.produced == []


def test_stop_flushes_exactly_one_zero_frame() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_cmd_vel(_twist(2.0, 0.5))
    agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": SIM}), TOPIC)
    frames = _frames(agent.control_producer)
    assert len(frames) == 2
    assert frames[-1]["linear_x"] == 0.0 and frames[-1]["angular_z"] == 0.0
    assert frames[-1]["seq"] == 2
    # 收尾后不得继续回传
    agent.on_cmd_vel(_twist(2.0, 0.5))
    assert len(agent.control_producer.produced) == 2
    assert agent.session.active is False


def test_stop_without_preceding_cmd_still_sends_zero() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": SIM}), TOPIC)
    frames = _frames(agent.control_producer)
    assert len(frames) == 1 and frames[0]["linear_x"] == 0.0


def test_produce_failure_counted_not_raised() -> None:
    agent = _agent()
    _boot(agent)
    agent.control_producer.raise_on_produce = RuntimeError("broker down")
    agent.on_cmd_vel(_twist(1.0, 0.0))               # 不得冒泡打断 ROS 回调
    assert agent._send_errors == 1


def test_delivery_error_counted() -> None:
    agent = _agent()
    agent._on_control_delivery("broker timeout", None)
    assert agent._send_errors == 1
    agent._on_control_delivery(None, None)
    assert agent._send_errors == 1


# ---------------------------------------------------------------------------
# Kafka 接入与事件契约
# ---------------------------------------------------------------------------
def test_init_kafka_roles_regex_and_channels() -> None:
    FAKES.load_conf_calls.clear()
    FAKES.make_producer_calls.clear()
    agent = _agent()
    assert agent.init_kafka() is True
    roles = [c["role"] for c in FAKES.load_conf_calls]
    assert roles == ["consumer", "producer"]         # 消费者不写生产者键（防 CONFWARN）
    sensor_conf = FAKES.load_conf_calls[0]
    # V0.2.5：earliest（新 Topic 的 offset 0 是 boot 帧）+ 5s 元数据刷新
    assert sensor_conf["extra"]["auto.offset.reset"] == "earliest"
    assert sensor_conf["extra"]["topic.metadata.refresh.interval.ms"] == "5000"
    assert sensor_conf["extra"]["enable.auto.commit"] == "true"
    assert FAKES.load_conf_calls[1]["acks"] == "1"
    assert "__properties_path__" not in agent.sensor_consumer.conf
    assert agent.sensor_consumer.subscribed == [mod.SENSOR_TOPIC_REGEX]
    # V0.2.6：error_cb 必须吊上（ACL/集群/认证类错误只在这里可见，poll 不抛）
    assert callable(agent.sensor_consumer.conf["error_cb"])
    assert callable(agent.sensor_consumer.on_assign)      # 分区到手才是硬证据
    assert callable(agent.sensor_consumer.on_revoke)
    # 事件走契约通道；health 默认关闭（data_agent 独占）
    assert FAKES.make_producer_calls == [(agent.vehicle_id, "event")]
    assert agent.health_producer is None
    # ⚠ init_kafka 会在启动工作线程前置位 running（V0.2.6），这里必须复位：
    #   否则三个 daemon 线程会带着假消费者一直空转，污染后续用例。
    agent.running = False


def test_init_kafka_sets_running_before_workers() -> None:
    """回归（V0.2.6）：``self.running`` 必须在工作线程启动**之前**置位。

    历史缺陷：``self.running = True`` 写在 run() 里 init_kafka() 之后，而三个工作
    线程正是在 init_kafka() 尾部启动的——线程一创建就判 False 并立即退出。现象是
    进程活着、日志停在「等待仿真 session boot 帧」，之后既无会话绑定、也无 10s
    统计/断流告警/消费错误，看起来像 Kafka 静默收不到帧（查 ACL/偏移/主题全白查），
    实为消费循环从未跑过，整场 control_received=0。
    """
    agent = _agent()
    assert agent.running is False
    assert agent.init_kafka() is True
    assert agent.running is True                     # 线程启动时循环条件必须已为真
    try:
        alive = {t.name for t in threading.enumerate()}
        assert {"sil-sensor", "sil-producer", "sil-watchdog"} <= alive
    finally:
        agent.running = False                        # 让工作线程退出，避免空转


# ---------------------------------------------------------------------------
# 订阅收敛与静默自检（V0.2.6）
# ---------------------------------------------------------------------------
OLD_ROUND = "carla.sim-20261130090000-aaaaaaaa.edge_sensor"
NEW_ROUND = "carla.sim-20261203112128-bbbbbbbb.edge_sensor"
OLD_SIM = "sim-20261130090000-aaaaaaaa"      # 与 OLD_ROUND 同轮次的 sim_id


def _set_view(agent, *topics):
    """注入探针缝：让本轮子进程探针返回指定可见主题（V0.2.11）。"""
    agent._meta_probe_fn = lambda conf, timeout: list(topics)


def _set_probe_error(agent, exc):
    """注入探针失败（挂死/退出码/ACL 等统一以异常表达）。"""
    def _boom(conf, timeout):
        raise exc
    agent._meta_probe_fn = _boom


def _preset_probe(*topics):
    """预置 init_kafka 期的视图（用例 monkeypatch ``mod.run_meta_probe``）。"""
    return lambda conf, timeout: list(topics)


def test_discovery_converges_to_latest_round() -> None:
    """broker 上堆着历史轮次时，订阅必须收敛到**最新一轮**的实名 Topic。

    宽正则 + earliest 会把历史会话整个回放：旧 boot 顶掉当轮会话、旧 map_id
    覆盖航点文件、历史积压堵住当轮数据。收敛靠 sim_id 内嵌的 14 位时间戳
    （定宽字符串字典序 = 时间序，不受两侧时区差影响）。

    V0.2.11：可见主题来自**子进程隔离探针**（父进程不持任何元数据句柄）。
    """
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False                            # 停掉 discovery 线程自动巡检
    consumer = agent.sensor_consumer
    _set_view(agent, OLD_ROUND, NEW_ROUND, "carla.%s.edge_control" % SIM)
    assert agent._discover_sensor_topic() == NEW_ROUND
    assert consumer.subscribed == [NEW_ROUND]        # 从正则改为实名订阅
    assert set(agent._visible_sensor_topics) == {OLD_ROUND, NEW_ROUND}
    # 同一轮次不得反复订阅（每次 subscribe 都是一次 rebalance）
    consumer.subscribed = []
    assert agent._discover_sensor_topic() == NEW_ROUND
    assert consumer.subscribed == []


def test_discovery_keeps_regex_when_nothing_visible() -> None:
    """看不见任何 carla.*.edge_sensor 时保持正则订阅——不把桥接改坏。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    consumer = agent.sensor_consumer
    _set_view(agent, "hunter.HUNTER-001.health")
    consumer.subscribed = []
    assert agent._discover_sensor_topic() == ""
    assert consumer.subscribed == []
    assert agent._sensor_topic == ""


# ---------------------------------------------------------------------------
# 先收敛后订阅（V0.2.7）
# ---------------------------------------------------------------------------
# 历史缺陷（V0.2.6）：启动时**先**按宽正则 subscribe，再由发现线程收敛。正则 +
# earliest 在收敛前的那几秒里已经把 broker 上堆积的九个历史轮次从 offset 0 回放
# 一遍，旧 boot 帧先到 → 会话绑到旧 sim_id → 控制帧发往旧 edge_control，仿真端
# 永远 control_received=0。下面几条用例锁住「启动就实名」「查不到才正则」。
def test_init_kafka_subscribes_named_topic_when_visible(monkeypatch, caplog) -> None:
    """启动时看得见轮次 → 直接实名订阅最新一轮，**从不**走过正则。"""
    monkeypatch.setattr(mod, "run_meta_probe", _preset_probe(OLD_ROUND, NEW_ROUND))
    agent = _agent()
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent.init_kafka() is True
    try:
        consumer = agent.sensor_consumer
        assert consumer.subscribed == [NEW_ROUND]
        assert mod.SENSOR_TOPIC_REGEX not in consumer.subscribed
        assert agent._sensor_topic == NEW_ROUND
        # 回调必须跟着实名订阅一起挂（漏挂会让分区静默空转）
        assert callable(consumer.on_assign) and callable(consumer.on_revoke)
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "SIL 订阅收敛：%s" % NEW_ROUND in text
        assert "（实名）" in text            # 「就绪」行不得再谎报正则
    finally:
        agent.running = False


def test_init_kafka_falls_back_to_regex_when_admin_fails(monkeypatch, caplog) -> None:
    """元数据查询失败（ACL/集群）不得阻止启动：退回正则并明说原因。"""
    def _broken(conf, timeout):
        raise RuntimeError("metadata timeout")

    monkeypatch.setattr(mod, "run_meta_probe", _broken)
    agent = _agent()
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent.init_kafka() is True
    try:
        assert agent.sensor_consumer.subscribed == [mod.SENSOR_TOPIC_REGEX]
        assert agent._sensor_topic == ""
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "SIL 元数据查询失败" in text
        assert "启动时 broker 未返回任何 carla.*.edge_sensor" in text
        assert "（正则）" in text
    finally:
        agent.running = False


def test_converge_retires_stale_session_and_zeroes_old_control() -> None:
    """换轮次时必须终止旧会话，并向**旧** edge_control 补一帧零速。

    不补：旧轮次会话继续 active，``/cmd_vel`` 继续发往无人订阅的旧主题，日志看
    上去「一直在发控制」，仿真端永远 control_received=0（2026-12-03 现场）。
    """
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    _boot(agent, sim_id=OLD_SIM, topic=OLD_ROUND)
    agent.on_cmd_vel(_twist(2.0, 0.0))
    assert agent.session.active is True
    old_topic = "carla.%s.edge_control" % OLD_SIM
    assert _frames(agent.control_producer)[-1]["linear_x"] == 2.0

    _set_view(agent, OLD_ROUND, NEW_ROUND)
    assert agent._discover_sensor_topic() == NEW_ROUND
    assert agent.session.active is False             # 旧轮次已停
    assert agent._boot_logged_sim == ""              # 下一轮 boot 重新报会话开始
    frames = agent.control_producer.produced
    assert frames[-1]["topic"] == old_topic         # 零速发往旧主题而非新主题
    assert _frames(agent.control_producer)[-1]["linear_x"] == 0.0
    # 旧轮次的迟到帧不得再被接受（否则串实例数据回流）
    _feed(agent, "ego_state", _ego_payload(), topic=OLD_ROUND)
    assert agent.session.stats()["active"] is False


# ---------------------------------------------------------------------------
# 换轮订阅只由消费线程执行（V0.2.12）
# ---------------------------------------------------------------------------
# 现场活体栈（2026-12-07，pid 6007）：发现线程跨线程调 subscribe 永久卡在
# cimpl 句柄串行化锁（Handle_serialize_enter → usleep），从未进入
# rd_kafka_subscribe。以下用例锁死「巡检只排队、消费线程才碰句柄」。


def test_deferred_discovery_only_queues_without_touching_consumer(caplog) -> None:
    """运行期巡检判出新一轮 → 只置 _pending_topic，**不得**调用 consumer.subscribe。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    consumer = agent.sensor_consumer
    assert agent._subscribe_topic(OLD_ROUND) is True
    _set_view(agent, OLD_ROUND, NEW_ROUND)
    consumer.subscribed = []                           # 记录后续任何句柄调用
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic(defer_subscribe=True) == OLD_ROUND
    assert consumer.subscribed == []                   # 巡检线程没碰过句柄
    assert agent._pending_topic == NEW_ROUND
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 换轮已排队" in text
    # 同一目标重复巡检：不重复排队、不重复打日志（每 5s 一轮，否则刷屏）
    caplog.clear()
    assert agent._discover_sensor_topic(defer_subscribe=True) == OLD_ROUND
    assert agent._pending_topic == NEW_ROUND
    assert "SIL 换轮已排队" not in "\n".join(r.getMessage() for r in caplog.records)


def test_apply_pending_subscribes_and_retires_on_consumer_thread(caplog) -> None:
    """消费线程执行排队的换轮：实名订阅 + 收敛日志 + 旧会话收尾补零速。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    assert agent._subscribe_topic(OLD_ROUND) is True   # 当前已绑在旧轮实名 Topic
    _boot(agent, sim_id=OLD_SIM, topic=OLD_ROUND)
    agent.on_cmd_vel(_twist(2.0, 0.0))
    assert agent.session.active is True
    old_topic = "carla.%s.edge_control" % OLD_SIM
    _set_view(agent, OLD_ROUND, NEW_ROUND)
    assert agent._discover_sensor_topic(defer_subscribe=True) == OLD_ROUND
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._apply_pending_subscribe()
    consumer = agent.sensor_consumer
    assert consumer.subscribed == [NEW_ROUND]
    assert agent._sensor_topic == NEW_ROUND
    assert agent._pending_topic == ""
    assert agent.session.active is False               # 旧轮次已停
    assert agent.control_producer.produced[-1]["topic"] == old_topic
    assert _frames(agent.control_producer)[-1]["linear_x"] == 0.0
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 订阅收敛：%s" % NEW_ROUND in text
    # 无排队任务 → 完全静默（本函数每拍都被调，不得反复触发 rebalance）
    consumer.subscribed = []
    agent._apply_pending_subscribe()
    assert consumer.subscribed == []


def test_kafka_loop_applies_pending_subscribe() -> None:
    """端到端：消费线程启动后，排队的换轮在下一拍自动执行（不依赖巡检线程）。"""
    agent = _agent()
    assert agent.init_kafka() is True                  # sil-sensor 线程已启动
    try:
        _set_view(agent, OLD_ROUND, NEW_ROUND)
        assert agent._discover_sensor_topic(defer_subscribe=True) == ""   # 只排队，不立即生效
        assert agent._pending_topic == NEW_ROUND
        deadline = time.time() + 2.0
        while time.time() < deadline and agent._sensor_topic != NEW_ROUND:
            time.sleep(0.05)
        assert agent._sensor_topic == NEW_ROUND
        assert agent._pending_topic == ""
        assert agent.sensor_consumer.subscribed == [NEW_ROUND]
    finally:
        agent.running = False


def test_repeated_boot_logged_once_per_session(caplog) -> None:
    """仿真端会重发 boot：同一 sim_id 只打一条「会话开始」+ 只装载一次航点。

    V0.2.6 现场：旧 Topic 回放 2 秒刷 15 条会话开始，真正的轮次切换反而看不到。
    """
    agent = _agent()
    applied = []
    agent._apply_map_waypoints = applied.append
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        for _ in range(5):
            _boot(agent)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text.count("SIL 会话开始") == 1
    assert applied == ["Town03"]
    # 真正换轮次才重报（并重新装载该地图的航点）
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        _boot(agent, sim_id="sim-20261203112128-bbbbbbbb", topic=NEW_ROUND)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text.count("SIL 会话开始") == 2
    assert len(applied) == 2


def test_waypoint_permission_error_hints_chown(monkeypatch, caplog) -> None:
    """EACCES 必须给出可执行的处置命令（否则现场只会看到 Permission denied）。"""
    def _deny(src, dst):
        raise PermissionError(errno.EACCES, "Permission denied", dst)

    monkeypatch.setattr(mod.shutil, "copyfile", _deny)
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town03.yaml"), "T3\n")
        agent, target = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
            _boot(agent)
        assert agent.session.active is True          # 权限问题不得炸链路
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "sudo chown $(id -un)" in text and "chmod 664" in text
    assert target in text
    assert "巡航仍用旧航点" in text


def test_waypoint_other_oserror_has_no_chown_hint(monkeypatch, caplog) -> None:
    """非权限类 OSError（如目标是目录）不得误导人去 chown。"""
    def _boom(src, dst):
        raise IsADirectoryError(errno.EISDIR, "Is a directory", dst)

    monkeypatch.setattr(mod.shutil, "copyfile", _boom)
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town03.yaml"), "T3\n")
        agent, _ = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
            _boot(agent)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "航点文件装载失败" in text
    assert "chown" not in text


def test_heartbeat_age_none_prints_dash(caplog) -> None:
    """V0.3.7：无帧时原打「传感器 age=Nones」⇒ ⑥ 取不到 age 静默失效；改打 '-'。"""
    agent = _agent()
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_discovery_heartbeat(now=time.time())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "传感器 age=-" in text
    assert "Nones" not in text


def test_discovery_heartbeat_reports_state(caplog) -> None:
    """心跳必须一眼可判「线程活着 / 盯的哪一轮 / 会话绑在哪」。"""
    agent = _agent()
    _boot(agent, sim_id=OLD_SIM, topic=OLD_ROUND)
    agent._sensor_topic = OLD_ROUND
    agent._visible_sensor_topics = [OLD_ROUND, NEW_ROUND]
    agent._assigned_partitions = 1
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_discovery_heartbeat(now=time.time())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 发现心跳" in text
    assert "可见 2 轮" in text and "订阅=%s" % OLD_ROUND in text
    assert "分区=1" in text and "会话=%s" % OLD_SIM in text


def test_missing_meta_conf_keeps_current_subscription(caplog) -> None:
    """探针 conf 缺失（Kafka 未接入）时不得清空可见证据/改订阅。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    agent._meta_conf = None
    agent._sensor_topic = OLD_ROUND
    agent._visible_sensor_topics = [OLD_ROUND]
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == OLD_ROUND
    assert agent._visible_sensor_topics == [OLD_ROUND]


def test_metadata_failure_keeps_current_subscription(caplog) -> None:
    """查询失败 ≠ 什么都看不见：不得清空可见列表、不得改订阅。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    agent._subscribe_topic(TOPIC)
    agent._visible_sensor_topics = [TOPIC]
    _set_probe_error(agent, RuntimeError("metadata timeout"))
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == TOPIC
    assert agent._visible_sensor_topics == [TOPIC]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "保持当前订阅" in text


def test_meta_conf_drops_consumer_only_keys() -> None:
    """探针 conf 里混入消费者专属键会 CONFWARN / _INVALID_ARG——必须剔除。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    conf = agent._meta_conf
    for key in mod.CONSUMER_ONLY_KEYS:
        assert key not in conf
    assert conf["bootstrap.servers"] == "fake:9092"
    assert "__properties_path__" not in conf          # strip_meta 已生效


# ---------------------------------------------------------------------------
# 巡检可观测性与硬截止（V0.2.8）
# ---------------------------------------------------------------------------
# 2026-12-03 现场：桥接启动时收敛到"可见 10 轮里最新"的那一轮，而它其实已是停写的
# 旧轮（当轮主题 19 s 后才创建）；会话 2.9 s 就收到 stop。之后巡检线程再无任何输出
# ——心跳、静默自检、收敛日志全无，进程却还活着（卡在 list_topics）。整场因此只剩
# "无会话 + 静默"，看起来像车端死了。下面几条锁住：巡检卡死不得再带走进度可观测性。
def test_metadata_hard_deadline_kills_subprocess(caplog, monkeypatch) -> None:
    """探针挂死：父进程硬截止 kill 子进程，只丢一轮巡检，父进程零线程残留。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    before = agent._discovery_round
    killed = []

    def _hang(cmd, **kwargs):
        killed.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(mod.subprocess, "run", _hang)
    agent.config["topic_discovery_timeout_s"] = 0.1
    agent._sensor_topic = TOPIC
    agent._visible_sensor_topics = [TOPIC]
    started = time.time()
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == TOPIC
    assert time.time() - started < 2.0                # 硬截止生效（而非等满挂死时长）
    assert killed and abs(killed[0] - 1.1) < 1e-6     # timeout+1 传给 subprocess.run
    assert agent._visible_sensor_topics == [TOPIC]     # 查询失败不清空可见证据
    assert agent._discovery_round == before + 1       # 但仍算"完成一轮"（ago 判据）
    assert not [t for t in threading.enumerate() if t.name == "sil-meta"]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "保持当前订阅" in text and "未返回" in text
    assert "SIL 元数据查询失败" in text


def test_probe_runs_in_subprocess_with_conf_via_stdin(monkeypatch) -> None:
    """探针必须走独立子进程：conf 走 stdin JSON、硬截止 timeout+1、父进程零句柄。"""
    calls = {}

    def _run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["input"] = kwargs.get("input")
        calls["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"topics": [TOPIC]}).encode("utf-8"), stderr=b"")

    monkeypatch.setattr(mod.subprocess, "run", _run)
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    assert agent._metadata_topics() == [TOPIC]
    assert calls["cmd"][0] == sys.executable
    assert calls["cmd"][1].endswith("meta_probe.py")
    assert calls["timeout"] == agent.config["topic_discovery_timeout_s"] + 1.0
    payload = json.loads(calls["input"].decode("utf-8"))
    assert payload["__timeout__"] == agent.config["topic_discovery_timeout_s"]
    assert "group.id" not in payload                  # 消费者专属键已剔除
    assert not [t for t in threading.enumerate() if t.name == "sil-meta"]


def test_probe_child_error_json_surfaces_as_failure(caplog, monkeypatch) -> None:
    """子进程退出码 1 + error JSON：父进程记失败并保持现状（不炸收敛）。"""
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps({"error": "KafkaError: broker down"}).encode("utf-8"),
            stderr=b"")

    monkeypatch.setattr(mod.subprocess, "run", _run)
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    agent._sensor_topic = TOPIC
    agent._visible_sensor_topics = [TOPIC]
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == TOPIC
    assert agent._visible_sensor_topics == [TOPIC]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "子进程探针退出码 1" in text and "KafkaError" in text


def test_heartbeat_ticks_independently_of_discovery(caplog) -> None:
    """心跳由看门狗节拍输出，且带「巡检 #N / 上次巡检 ago」——卡死时 ago 一直变大。"""
    agent = _agent()
    agent._discovery_round = 7
    agent._discovery_last_ts = 1000.0
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._tick_heartbeat(1030.0) is True   # 首个节拍可打
        assert agent._tick_heartbeat(1050.0) is False  # 60s 内不重复
        assert agent._tick_heartbeat(1091.0) is True
    lines = [r.getMessage() for r in caplog.records if "SIL 发现心跳" in r.getMessage()]
    assert len(lines) == 2
    assert "巡检 #7" in lines[0] and "上次 30.0s 前" in lines[0]
    assert "上次 91.0s 前" in lines[1]


def test_heartbeat_reports_patrol_error(caplog) -> None:
    """巡检失败原因要带进心跳，免得现场只看到"可见 N 轮"却不知道查不到。"""
    agent = _agent()
    agent._discovery_last_error = "元数据查询失败"
    agent._discovery_round = 2
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_discovery_heartbeat(now=time.time())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "异常=元数据查询失败" in text


def test_no_session_stats_line_keeps_logging(caplog) -> None:
    """无会话时 10s 统计行也必须打——否则"没会话"与"桥接卡死"在日志里完全同形。"""
    agent = _agent()
    agent._sensor_topic = TOPIC
    agent._visible_sensor_topics = [TOPIC]
    agent._discovery_round = 3
    agent._discovery_last_ts = 100.0
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_link_stats(105.0)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 链路：无会话" in text
    assert "巡检 #3" in text and "上次巡检 5.0s 前" in text
    assert "发现线程卡死" in text


def test_stop_frame_wakes_discovery_and_explains_wait(caplog) -> None:
    """停止帧后必须立刻唤醒巡检，并明说"在等新一轮"（而非沉默 5s+）。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    agent._sensor_topic = OLD_ROUND
    _set_view(agent, OLD_ROUND)
    _boot(agent, sim_id=OLD_SIM, topic=OLD_ROUND)
    agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": OLD_SIM}), OLD_ROUND)
    assert agent._rediscover_evt.is_set()          # 巡检线程会被立即唤醒
    assert agent._await_new_round is True
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == OLD_ROUND
    assert agent._await_new_round is False         # 只提示一次
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 轮次待换" in text and "已结束" in text


def test_rediscover_event_triggers_immediate_patrol() -> None:
    """stop/断流 set 事件后，30s 周期的巡检必须立刻跑一拍（不等满 interval）。"""
    agent = _agent(topic_discovery_interval_s=30.0)
    # V0.4.0：注入零延迟探针（代码预留的单测缝）。本用例验证「事件唤醒巡检」，
    # 不验证子进程探针本身；真实探针要 spawn 子进程，慢机上超过 2s 等待窗
    # （甚至撞 6s 探针超时）⇒ 用例随机器负载偶发失败。
    agent._meta_probe_fn = lambda conf, timeout: [TOPIC]
    assert agent.init_kafka() is True
    before = agent._discovery_round
    agent._request_rediscover("test")               # 模拟 stop 帧 / 断流
    deadline = time.time() + 2.0
    while time.time() < deadline and agent._discovery_round == before:
        time.sleep(0.02)
    agent.running = False
    agent._rediscover_evt.set()                    # 让线程立即退出等待
    assert agent._discovery_round > before


def test_first_short_round_warns_startup_order(caplog) -> None:
    """首轮只活几秒 = 绑到了停写的旧轮：必须点名启动顺序，且只提示一次。"""
    agent = _agent()
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        _boot(agent)
        agent._session_boot_ts = time.time() - 1.0     # 只活了 1s
        agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": SIM}), TOPIC)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 旧轮警示" in text
    assert "先起仿真" in text and "停写的旧轮" in text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        _boot(agent, sim_id=OTHER, topic=OTHER_TOPIC)
        agent._session_boot_ts = time.time() - 1.0
        agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": OTHER}),
                         OTHER_TOPIC)
    assert "SIL 旧轮警示" not in "\n".join(r.getMessage() for r in caplog.records)


def test_self_check_names_acl_when_no_topic_visible(caplog) -> None:
    """启动长时间无会话且看不到任何主题 → 点名 ACL / 集群，而不是空等。"""
    agent = _agent()
    agent._start_ts = 0.0
    agent._last_silence_warn = 0.0
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        agent._diagnose_silence(now=1000.0)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 自检" in text
    assert "DESCRIBE" in text and "另一个集群" in text


def test_self_check_flags_duplicate_consumer(caplog) -> None:
    """可见但未分配到分区 → 同 group 第二个消费者独吞唯一分区（1 分区）。"""
    agent = _agent()
    agent._start_ts = 0.0
    agent._last_silence_warn = 0.0
    agent._sensor_topic = TOPIC
    agent._subscribe_ts = 0.0
    agent._visible_sensor_topics = [TOPIC]
    agent._assigned_partitions = 0
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        agent._diagnose_silence(now=1000.0)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "未分配到分区" in text and "pgrep -af sil_bridge" in text


def test_self_check_is_quiet_once_session_active(caplog) -> None:
    """会话已绑定就不该再报静默（正常态不能刷 WARN）。"""
    agent = _agent()
    _boot(agent)
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        agent._diagnose_silence(now=time.time() + 1e6)
    assert not [r for r in caplog.records if "SIL 自检" in r.getMessage()]


def test_assign_and_revoke_callbacks_track_partitions() -> None:
    """分区数只看 rebalance 回调——同组第二消费者会让它为 0。"""
    agent = _agent()
    part = types.SimpleNamespace(topic=TOPIC, partition=0)
    agent._on_sensor_assign(None, [part])
    assert agent._assigned_partitions == 1
    agent._on_sensor_revoke(None, [part])
    assert agent._assigned_partitions == 0


def test_consumer_error_callback_is_visible(caplog) -> None:
    """error_cb 必须把 librdkafka 错误打进日志（ACL 拒绝只在这里可见）。"""
    agent = _agent()

    class _Err:
        def __str__(self):
            return "GroupAuthorizationFailed"

        def fatal(self):
            return True

    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        agent._on_consumer_error(_Err())
        agent._on_consumer_error(None)               # 空错误不得报
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text.count("SIL Kafka 客户端错误") == 1
    assert "GroupAuthorizationFailed" in text and "fatal=True" in text


def test_report_event_rejects_unlisted_types() -> None:
    agent = _agent()
    agent.event_producer = FakeProducer()
    agent.report_event("sil_session_start", {"sim_id": SIM})
    agent.report_event("remote_ws_connected")
    assert agent.event_producer.produced == []       # 自造类型不得进平台（DLQ）


def test_report_event_level_and_suppression() -> None:
    agent = _agent()
    agent.event_producer = FakeProducer()
    agent.report_event("communication_loss", {"sim_id": SIM})
    assert len(agent.event_producer.produced) == 1
    produced = agent.event_producer.produced[0]
    assert produced["topic"] == "hunter.%s.event" % agent.vehicle_id
    payload = json.loads(produced["value"].decode("utf-8"))
    assert payload["event_type"] == "communication_loss"
    assert payload["event_level"] == "critical"      # 契约等级，写错即非法事件
    assert payload["vehicle_id"] == agent.vehicle_id
    assert payload["data"]["sim_id"] == SIM
    # 抑制期内不得重复上报（防事件风暴）
    agent.report_event("communication_loss", {"sim_id": SIM})
    assert len(agent.event_producer.produced) == 1
    agent._last_event_ts["communication_loss"] = time.time() - mod.EVENT_MIN_INTERVAL_S - 1
    agent.report_event("communication_loss", {"sim_id": SIM})
    assert len(agent.event_producer.produced) == 2


def test_report_health_disabled_by_default() -> None:
    agent = _agent()
    agent.report_health(now=100.0)
    assert agent.health_producer is None


def test_report_health_payload_when_enabled() -> None:
    agent = _agent(enable_health_report=True)
    agent.health_producer = FakeProducer()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    agent.report_health(now=time.time())
    produced = agent.health_producer.produced[0]
    assert produced["topic"] == "hunter.%s.health" % agent.vehicle_id
    payload = json.loads(produced["value"].decode("utf-8"))
    assert payload["status"] == "auto_driving"
    link = payload["system"]["sil_link"]
    assert link["active"] is True and link["sim_id"] == SIM
    assert link["sensor_frames"]["ego_state"] == 1


# ---------------------------------------------------------------------------
# boot 按地图装载航点（V0.2.0：map_id → sil_waypoints_<map>.yaml → 活动文件）
# ---------------------------------------------------------------------------
def _boot_map(agent, map_id):
    agent.on_message(_env("session", b"", {"phase": "boot", "sim_id": SIM,
                                           "scene_id": "SCN-2056",
                                           "map_id": map_id}), TOPIC)


def _wp_agent(tmpdir, map_dir="", active=""):
    target = os.path.join(tmpdir, active) if active else ""
    return _agent(waypoints_map_dir=map_dir, waypoints_active_file=target), target


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_boot_waypoints_auto_load_disabled_by_default() -> None:
    """dir/active 置空 = 关闭机制，不得碰任何文件（V0.1.39 行为）。"""
    with tempfile.TemporaryDirectory() as td:
        target = os.path.join(td, "active.yaml")
        agent = _agent(waypoints_map_dir="", waypoints_active_file=target)
        _boot_map(agent, "Town03")
        assert not os.path.exists(target)
        assert agent.session.active is True            # 关闭机制不影响会话本身


def test_boot_copies_matching_map_waypoints() -> None:
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town03.yaml"), "T3\n")
        agent, target = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        _write(target, "old\n")
        _boot(agent)                                   # 预置 boot 帧 map_id=Town03
        assert _read(target) == "T3\n"


def test_boot_missing_map_file_keeps_active_file() -> None:
    """该地图没生成过航点：只 WARN，沿用现有活动文件，链路不受影响。"""
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town05.yaml"), "T5\n")
        agent, target = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        _write(target, "old\n")
        _boot_map(agent, "Town03")
        assert _read(target) == "old\n"
        assert agent.session.active is True


def test_boot_without_map_id_keeps_active_file() -> None:
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town03.yaml"), "T3\n")
        agent, target = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        _write(target, "old\n")
        _boot_map(agent, "")
        assert _read(target) == "old\n"


def test_boot_waypoints_copy_failure_does_not_break_link() -> None:
    """文件级异常（目标不可写等）不得炸会话：后续数据流照常处理。"""
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town03.yaml"), "T3\n")
        blocker = os.path.join(td, "blocked")          # 目标是目录 → copyfile 必炸
        os.makedirs(blocker)
        agent = _agent(waypoints_map_dir=wp_dir,
                       waypoints_active_file=blocker)
        _boot(agent)
        assert agent.session.active is True


# ---------------------------------------------------------------------------
# V0.5.4：boot 帧 waypoints 写入活动航点文件（含校验/回退）
# ---------------------------------------------------------------------------
def _boot_with_waypoints(agent, waypoints, *, map_id="Town06", initial_pose=None):
    meta = {"phase": "boot", "sim_id": SIM, "scene_id": "SCN-2056",
            "map_id": map_id, "waypoints": waypoints}
    if initial_pose is not None:
        meta["initial_pose"] = {"pose": initial_pose}
    agent.on_message(_env("session", b"", meta), TOPIC)


def test_boot_waypoints_written_in_ros_frame() -> None:
    """boot 帧航点翻系后写入活动文件（CARLA→ROS：y 取反、yaw 取反）。"""
    with tempfile.TemporaryDirectory() as td:
        agent, target = _wp_agent(td, map_dir="", active="active.yaml")
        _boot_with_waypoints(
            agent,
            [
                {"x": 523.56, "y": 41.73, "z": 0.3, "yaw": -0.7854},
                {"x": 543.56, "y": 41.73, "z": 0.3, "yaw": 0.0},
            ],
            initial_pose={"x": 503.56, "y": 41.73, "z": 0.3,
                          "yaw": 0.0, "pitch": 0.0, "roll": 0.0},
        )
        body = _read(target)
        assert "auto_mission_node:" in body
        # V0.5.5：默认巡航速度保守化为 1.0（原 1.2 易在窄道/偏道时摆头）
        assert "cruise_max_speed: 1.0" in body
        assert '"523.56,-41.73,0.7854,检查点1"' in body
        assert '"543.56,-41.73,0.0000,检查点2"' in body


def test_boot_bad_waypoints_falls_back_to_static_map_file(caplog) -> None:
    """校验不通过（相邻 1m < 2m）→ 回退静态航点文件，不写坏活动文件。"""
    with tempfile.TemporaryDirectory() as td:
        wp_dir = os.path.join(td, "sil_waypoints.d")
        os.makedirs(wp_dir)
        _write(os.path.join(wp_dir, "sil_waypoints_Town06.yaml"), "STATIC\n")
        agent, target = _wp_agent(td, map_dir=wp_dir, active="active.yaml")
        with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
            _boot_with_waypoints(agent, [
                {"x": 523.56, "y": 41.73, "z": 0.3, "yaw": 0.0},
                {"x": 524.56, "y": 41.73, "z": 0.3, "yaw": 0.0},
            ])
        assert _read(target) == "STATIC\n"
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "boot 航点校验未通过" in text


# ---------------------------------------------------------------------------
# 子进程隔离探针（V0.2.11）
# ---------------------------------------------------------------------------
# 2026-12-03 现场（第四轮，py-spy 坐实）：进程内 list_topics C 调用一旦挂起永不
# 返回，V0.2.8 硬截止每轮泄漏一条永久阻塞 daemon 线程（30 分钟约 230 条），V0.2.9
# 同进程重建句柄与 V0.2.10 借消费者句柄均结构性无效——毒化限定在本进程（同配置
# 新进程一次性探针 0.2s 成功）。V0.2.11 改短命子进程探针：每轮全新状态、超时直接
# kill、父进程零线程零句柄零泄漏。下面几条锁住恢复收敛与失败语义。
def test_meta_conf_tightens_socket_and_metadata_timeout() -> None:
    """探针 conf 必须收紧自身超时：默认 60s socket 超时会在 mTLS 挂起时拖满。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    conf = agent._meta_conf or {}
    assert conf.get("socket.timeout.ms") == "3000"
    assert conf.get("metadata.request.timeout.ms") == "3000"
    assert "group.id" not in conf          # 消费者专属键仍须剔除


def test_probe_recovery_restores_round_convergence(caplog) -> None:
    """连续探针失败后一旦成功：收敛必须恢复（实名订阅换轮次，不重启进程）。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    _set_probe_error(agent, TimeoutError("子进程探针超过 6.0s 未返回（已 kill）"))
    agent._sensor_topic = OLD_ROUND
    for _ in range(3):
        assert agent._metadata_topics() is None
    _set_view(agent, OLD_ROUND, NEW_ROUND)
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent._discover_sensor_topic() == NEW_ROUND
    assert agent.sensor_consumer.subscribed == [NEW_ROUND]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 元数据探针已恢复" in text


def test_metadata_success_resets_failure_streak() -> None:
    """偶发单次失败不得累积成误报「已恢复」（成功即清零）。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    _set_probe_error(agent, TimeoutError("一次"))
    assert agent._metadata_topics() is None
    _set_view(agent, TOPIC)
    assert agent._metadata_topics() == [TOPIC]     # 成功清零
    assert agent._meta_fail_streak == 0
    _set_probe_error(agent, TimeoutError("又一次"))
    assert agent._metadata_topics() is None
    assert agent._meta_fail_streak == 1            # 1+1 不连续，不误报恢复


def test_probe_never_borrows_consumer_handle() -> None:
    """探针不得借消费者句柄（V0.2.10 已退役）：poll 不得被元数据查询排队。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False

    class _NoBorrow(FakeConsumer):
        def list_topics(self, timeout=None):
            raise AssertionError("元数据探针不得借消费者句柄")

    agent.sensor_consumer = _NoBorrow()
    _set_view(agent, OLD_ROUND)
    assert agent._metadata_topics() == [OLD_ROUND]


def test_probe_failure_while_session_active_keeps_subscription() -> None:
    """会话期探针失败：保持订阅与会话（子进程等待不碰消费者 poll）。"""
    agent = _agent()
    assert agent.init_kafka() is True
    agent.running = False
    _boot(agent)
    agent._subscribe_topic(TOPIC)
    agent._visible_sensor_topics = [TOPIC]
    _set_probe_error(agent, TimeoutError("挂起"))
    assert agent._discover_sensor_topic() == TOPIC
    assert agent._visible_sensor_topics == [TOPIC]
    assert agent.session.active is True


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------
def test_shutdown_flushes_zero_and_closes_idempotently() -> None:
    agent = _agent()
    _boot(agent)
    agent.on_cmd_vel(_twist(2.0, 0.0))
    agent.sensor_consumer = FakeConsumer()
    agent.event_producer = FakeProducer()
    agent.shutdown()
    frames = _frames(agent.control_producer)
    assert frames[-1]["linear_x"] == 0.0             # 退出前补零速，防自车滑行
    assert agent.control_producer.flushed == 1
    assert agent.event_producer.flushed == 1
    assert agent.sensor_consumer is None
    assert agent.ros_node.destroyed is True
    assert agent.running is False
    agent.shutdown()                                 # 幂等：不得重复补帧
    assert len(agent.control_producer.produced) == len(frames)


def test_shutdown_without_session_is_safe() -> None:
    agent = _agent()
    agent.shutdown()
    assert agent.control_producer.produced == []
    assert agent.ros_node.destroyed is True


# ---------------------------------------------------------------------------
# 常驻待命 / 自动巡航（V0.3.9）
# ---------------------------------------------------------------------------
class FakeTriggerFuture:
    def __init__(self, resp):
        self._resp = resp

    def done(self):
        return True

    def result(self):
        return self._resp


class FakeTriggerClient:
    """假 std_srvs/Trigger 客户端：按序吐出预置应答，记录调用次数。"""

    def __init__(self, *responses, ready=True):
        self.responses = list(responses)
        self.calls = 0
        self.ready = ready

    def service_is_ready(self):
        return self.ready

    def call_async(self, request):
        self.calls += 1
        if not self.responses:
            return None                      # 未就绪 / 无应答
        return FakeTriggerFuture(self.responses.pop(0))


def _attach_trigger_client(agent, *responses, ready=True):
    client = FakeTriggerClient(*responses, ready=ready)
    agent._cruise_srv_type = types.SimpleNamespace(Request=lambda: object())
    agent._cruise_client = client
    return client


def test_init_kafka_standby_skips_stale_round_without_regex(monkeypatch, caplog):
    """可见轮次全部超龄：不绑定也不退回正则（回放历史），保持零订阅待命。"""
    monkeypatch.setattr(mod, "run_meta_probe", _preset_probe(OLD_ROUND))
    agent = _agent(round_max_age_s=900.0)
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        assert agent.init_kafka() is True
    try:
        assert agent.sensor_consumer.subscribed == []
        assert agent._sensor_topic == ""
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "SIL 待命：可见 1 轮但最新轮已超龄" in text
        assert "不订阅任何历史轮次" in text
    finally:
        agent.running = False


def test_discovery_skips_stale_then_binds_fresh_round() -> None:
    """运行期巡检：超龄旧轮跳过不动订阅；新场景出现自动实名接入。"""
    agent = _agent(round_max_age_s=900.0)
    assert agent.init_kafka() is True
    agent.running = False
    consumer = agent.sensor_consumer
    initial = list(consumer.subscribed)
    _set_view(agent, OLD_ROUND)
    assert agent._discover_sensor_topic() == ""
    assert consumer.subscribed == initial and agent._sensor_topic == ""
    fresh = "carla.sim-%s-cccccccc.edge_sensor" % time.strftime("%Y%m%d%H%M%S")
    _set_view(agent, OLD_ROUND, fresh)
    assert agent._discover_sensor_topic() == fresh
    assert consumer.subscribed == [fresh]
    assert agent._sensor_topic == fresh


def test_boot_schedules_auto_cruise_and_tick_succeeds(caplog) -> None:
    """会话 boot → 自动排队 → 到期调用 start_mapping_cruise 成功置完成。"""
    agent = _agent(auto_start_cruise=True, auto_start_delay_s=0.0,
                   auto_start_retries=3, auto_start_retry_interval_s=0.5)
    client = _attach_trigger_client(
        agent, types.SimpleNamespace(success=True, message="cruise started"))
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        _boot(agent)
        assert agent._arm_target_sim == SIM
        assert agent._tick_auto_start(time.time() + 1.0) is True
    assert client.calls == 1
    assert agent._arm_done_sim == SIM and agent._arm_target_sim == ""
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 自动巡航已排队：会话 sim_id=%s 建立" % SIM in text
    assert "SIL 自动巡航：调用 /auto_mission/start_mapping_cruise 成功" in text
    assert "sim_id=%s，第 1 次尝试" % SIM in text


def test_auto_cruise_retries_until_success_then_stop_cancels(caplog) -> None:
    agent = _agent(auto_start_cruise=True, auto_start_delay_s=0.0,
                   auto_start_retries=3, auto_start_retry_interval_s=0.5)
    client = _attach_trigger_client(
        agent,
        types.SimpleNamespace(success=False, message="no odom yet"),
        types.SimpleNamespace(success=True, message="ok"))
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        _boot(agent)
        t0 = time.time()
        assert agent._tick_auto_start(t0 + 1.0) is False
        assert client.calls == 1 and agent._arm_attempts == 1
        # 未到重试间隔：同一时刻再推不重复调用
        assert agent._tick_auto_start(t0 + 1.0) is False and client.calls == 1
        assert agent._tick_auto_start(t0 + 10.0) is True and client.calls == 2
    assert agent._arm_done_sim == SIM
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SIL 自动巡航调用未成功（第 1/3 次，sim_id=%s）" % SIM in text
    assert "服务返回失败：no odom yet" in text
    # 会话 stop：已完成的标记清掉，同一实例重连后重新 arm
    agent.on_message(_env("session", b"", {"phase": "stop", "sim_id": SIM}), TOPIC)
    assert agent._arm_done_sim == "" and agent._arm_target_sim == ""


def test_auto_cruise_exhausted_retries_clears_target(caplog) -> None:
    agent = _agent(auto_start_cruise=True, auto_start_delay_s=0.0,
                   auto_start_retries=2, auto_start_retry_interval_s=0.2)
    _attach_trigger_client(agent, None, None, ready=False)
    with caplog.at_level(logging.WARNING, logger="sil_bridge_agent"):
        _boot(agent)
        t0 = time.time()
        assert agent._tick_auto_start(t0 + 1.0) is False
        assert agent._arm_attempts == 1 and agent._arm_target_sim == SIM
        assert agent._tick_auto_start(t0 + 10.0) is False
    assert agent._arm_target_sim == "" and agent._arm_done_sim == ""
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "服务未就绪/应答超时" in text
    assert "连续 2 次未能调用 /auto_mission/start_mapping_cruise" in text
    assert "车端链路仍在线" in text


def test_cruise_client_uses_reentrant_callback_group() -> None:
    """V0.4.1：巡航 client 必须挂独立 ReentrantCallbackGroup，与 /cmd_vel 默认组隔离。

    2026-12-16 现场：长驻进程 call_async 连续 120 次 5s 无应答（服务端均已执行），
    同写法短命 probe 0.05s 成功——隔离回调组避免同组竞争吞掉应答回程。
    """
    agent = _agent(auto_start_cruise=True)
    assert agent._cruise_client is not None
    assert agent.ros_node.clients[-1] is agent._cruise_client
    client = agent._cruise_client
    assert client.service_name == "/auto_mission/start_mapping_cruise"
    assert isinstance(client.kwargs.get("callback_group"), FakeReentrantCallbackGroup)


def test_auto_cruise_retry_due_counts_blocking_call_elapsed() -> None:
    """V0.4.1：重试间隔从阻塞调用返回之后起算，一次超时不得把 due 甩在过去。"""
    agent = _agent(auto_start_cruise=True, auto_start_delay_s=0.0,
                   auto_start_retries=2, auto_start_retry_interval_s=1.0,
                   auto_start_service_timeout_s=0.5)

    class _PendingFuture:
        def done(self):
            return False

        def result(self):
            return None

    class _SlowClient:
        def __init__(self):
            self.calls = 0

        def service_is_ready(self):
            return True

        def call_async(self, request):
            self.calls += 1
            time.sleep(0.3)          # 模拟阻塞：等待应答
            return _PendingFuture()  # 永不完成 → 走 timeout

    client = _SlowClient()
    agent._cruise_srv_type = types.SimpleNamespace(Request=lambda: object())
    agent._cruise_client = client
    _boot(agent)
    t0 = time.time()
    assert agent._tick_auto_start(t0 + 1.0) is False
    assert client.calls == 1
    # 超时 0.5s + 重试间隔 1.0s 都从返回后起算：due 至少 = 入参 now + 0.5 + 1.0
    due = agent._arm_due_ts
    assert due >= t0 + 1.0 + 0.5 + 1.0
    # 旧实现（now + interval）会在 t0 + 2.0 之前就再次开打；新实现必须压住
    assert agent._tick_auto_start(t0 + 2.0) is False
    assert client.calls == 1
    # 到达 due 才重试（第 2/2 次耗尽重试）
    assert agent._tick_auto_start(due + 0.01) is False
    assert client.calls == 2
    assert agent._arm_target_sim == ""


def test_standby_heartbeat_and_health_fields(caplog) -> None:
    agent = _agent(enable_health_report=True, auto_start_cruise=True,
                   standby_log_interval_s=1.0, round_max_age_s=900.0,
                   auto_start_delay_s=0.0)
    agent.health_producer = FakeProducer()
    agent._visible_sensor_topics = [OLD_ROUND]
    now = time.time()
    with caplog.at_level(logging.INFO, logger="sil_bridge_agent"):
        agent._log_standby(now)
        # 心跳节流：同窗口内不重复
        agent._log_standby(now + 0.1)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text.count("SIL 待命：车端已就绪") == 1
    assert "不设超时等待" in text and "未订阅（等待新场景）" in text

    agent.report_health(now=now)
    payload = json.loads(agent.health_producer.produced[-1]["value"].decode("utf-8"))
    link = payload["system"]["sil_link"]
    assert link["standby"] is True
    assert link["visible_rounds"] == 1
    assert link["auto_start_cruise"] is True
    assert link["arm_target_sim"] == "" and link["cruise_started_sim"] == ""

    _boot(agent)
    agent.report_health(now=time.time())
    payload = json.loads(agent.health_producer.produced[-1]["value"].decode("utf-8"))
    link = payload["system"]["sil_link"]
    assert link["standby"] is False and link["active"] is True
    assert link["arm_target_sim"] == SIM


# ---------------------------------------------------------------------------
# V0.5.0 E-A：sil_clock_source=sim 中继 /clock
# ---------------------------------------------------------------------------
def test_sim_clock_source_publishes_slash_clock_from_envelope() -> None:
    """sim 档：建 /clock 发布器（best-effort depth1），从信封 sim_ts 中继且停滞停发。"""
    agent = _agent(sil_clock_source="sim")
    clock_pubs = [p for p in agent.ros_node.pubs if p.topic == "/clock"]
    assert len(clock_pubs) == 1
    assert clock_pubs[0].qos.reliability == "BEST_EFFORT"
    assert clock_pubs[0].qos.depth == 1
    pub = clock_pubs[0]
    # 会话活跃前不发
    assert agent._publish_sim_clock() is False
    _boot(agent)                                       # 信封 sim_ts=12.5
    assert agent._publish_sim_clock() is True
    assert len(pub.published) == 1
    stamp = pub.published[-1].clock
    assert (stamp.sec, stamp.nanosec) == (12, 500000000)
    # 新信封推进 sim_ts → /clock 前进
    agent.on_message(_env("ego_state", _ego_payload(), sim_ts=12.6), TOPIC)
    assert agent._publish_sim_clock() is True
    stamp = pub.published[-1].clock
    assert (stamp.sec, stamp.nanosec) == (12, 600000000)
    # 跨机抖动（更小 sim_ts）不得让 /clock 倒退
    agent.on_message(_env("ego_state", _ego_payload(), sim_ts=12.2), TOPIC)
    assert agent._publish_sim_clock() is True
    stamp = pub.published[-1].clock
    assert (stamp.sec, stamp.nanosec) == (12, 600000000)
    # 信封停滞超 watchdog_ms（默认 500ms）→ 停发
    assert agent._publish_sim_clock(now=time.time() + 5.0) is False
    assert len(pub.published) == 3


def test_wall_clock_source_creates_no_slash_clock_publisher() -> None:
    """默认 wall 档不得发布 /clock（避免与仿真端/多车双发布者）。"""
    agent = _agent()
    assert agent.clock_source == "wall"
    assert [p for p in agent.ros_node.pubs if p.topic == "/clock"] == []
    assert mod.DEFAULT_CONFIG["sil_clock_source"] == "wall"
    assert mod.DEFAULT_CONFIG["clock_topic"] == "/clock"


def test_sim_clock_source_uses_sim_ts_for_ros_stamp() -> None:
    """sim 档：即使 use_sim_time=False，ROS stamp 也走信封 sim_ts（与 /clock 同源）。"""
    agent = _agent(sil_clock_source="sim")
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload())
    stamp = agent.publishers["odom"].published[0].header.stamp
    assert (stamp.sec, stamp.nanosec) == (12, 500000000)


# ---------------------------------------------------------------------------
# V0.5.0 E-B：control 帧 quality + meta.step_id 回退
# ---------------------------------------------------------------------------
def test_sensor_step_id_falls_back_to_meta_and_control_carries_quality() -> None:
    """HunterSim 把 step_id 打在 meta.step_id；控制回传须带该 step_id 与 quality 快照。"""
    agent = _agent()
    _boot(agent)
    _feed(agent, "ego_state", _ego_payload(), meta={"step_id": 77})
    agent.on_cmd_vel(_twist(1.2, 0.3))
    frame = _frames(agent.control_producer)[0]
    assert frame["step_id"] == 77
    q = frame["quality"]
    assert set(q) == {"recv", "last_sim_ts", "clock_stalled_ms"}
    assert set(q["recv"]["ego_state"]) == {"recv", "drop", "seq_gaps"}
    assert q["recv"]["ego_state"]["recv"] == 1
    assert q["last_sim_ts"] == 12.5


def test_rate_limited_frame_counted_in_quality_drop() -> None:
    """限频丢弃计入 quality.recv.<stream>.drop，但 recv 仍计准入帧数。"""
    agent = _agent(lidar_fps=1.0)
    _boot(agent)
    payload = _lidar_payload([(1.0, 2.0, 3.0, 4.0)])
    _feed(agent, "lidar", payload, {"point_bytes": 16})
    _feed(agent, "lidar", payload, {"point_bytes": 16})
    snap = agent.session.quality_snapshot()
    assert snap["recv"]["lidar"]["recv"] == 2
    assert snap["recv"]["lidar"]["drop"] == 1


def test_decode_failure_counted_in_quality_drop() -> None:
    """解码失败（非 xyzI 整数倍点云）计入 quality.recv.lidar.drop。"""
    agent = _agent()
    _boot(agent)
    _feed(agent, "lidar", b"\x00\x00\x00", {"point_bytes": 16})
    snap = agent.session.quality_snapshot()
    assert snap["recv"]["lidar"]["recv"] == 1
    assert snap["recv"]["lidar"]["drop"] == 1


# ---------------------------------------------------------------------------
# V0.5.1 L4：时钟纪律启动自检（sim 档绕过 launch 时 WARN）
# ---------------------------------------------------------------------------
def test_clock_discipline_warns_when_sim_yaml_bypasses_launch(caplog, monkeypatch):
    """直接改 YAML 为 sil_clock_source=sim 且未经 launch 注入 → 启动自检打 WARNING。"""
    monkeypatch.delenv("HUNTER_SIL_CLOCK_SOURCE", raising=False)
    agent = _agent(sil_clock_source="sim")
    caplog.clear()
    agent._check_clock_discipline()
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("时钟自检" in m for m in warns)
    assert any("use_sim_time" in m and "hunter_sil.launch.py" in m for m in warns)


def test_clock_discipline_silent_when_launch_injected(caplog, monkeypatch):
    """hunter_sil.launch.py sil_clock_source:=sim 注入 env → 正常路径不告警。"""
    monkeypatch.setenv("HUNTER_SIL_CLOCK_SOURCE", "sim")
    agent = _agent(sil_clock_source="sim")
    caplog.clear()
    agent._check_clock_discipline()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_clock_discipline_silent_when_use_sim_time_enabled(caplog, monkeypatch):
    """use_sim_time=true 已开 → 上下游同源，不告警。"""
    monkeypatch.delenv("HUNTER_SIL_CLOCK_SOURCE", raising=False)
    agent = _agent(sil_clock_source="sim", use_sim_time=True)
    caplog.clear()
    agent._check_clock_discipline()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_clock_discipline_wall_never_warns(caplog, monkeypatch):
    """默认 wall 档不触发 sim 时钟纪律告警。"""
    monkeypatch.delenv("HUNTER_SIL_CLOCK_SOURCE", raising=False)
    agent = _agent()
    caplog.clear()
    agent._check_clock_discipline()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------
# V0.5.5：ego_state 时钟权威 + 混钟流门控
# ---------------------------------------------------------------------------
def test_mixed_clock_stream_does_not_advance_session_clock() -> None:
    """偏差 >5s 的混钟流不推进会话时钟/步进号，也不推进 /clock 中继。"""
    agent = _agent(sil_clock_source="sim")
    boot_meta = {"phase": "boot", "sim_id": SIM, "scene_id": "SCN-2056",
                 "map_id": "Town03", "sim_ts": 1.0}
    agent.on_message(_env("session", b"", boot_meta, sim_ts=1.0), TOPIC)
    agent.on_message(_env("ego_state", _ego_payload(), sim_ts=2.0), TOPIC)
    assert agent.session.sim_ts == 2.0
    assert agent.sim_clock.stamp == 2.0

    # 混钟流（如 CARLA 绝对时间）：被门控，权威时钟保持不变
    payload = _lidar_payload([(1.0, 2.0, 3.0, 4.0)])
    agent.on_message(_env("lidar", payload, {"point_bytes": 16}, sim_ts=1.0e6), TOPIC)
    assert agent.session.sim_ts == 2.0
    assert agent.sim_clock.stamp == 2.0

    # 同轮正常流（偏差在容差内）仍可推进
    agent.on_message(_env("lidar", payload, {"point_bytes": 16}, sim_ts=2.1), TOPIC)
    assert agent.session.sim_ts == 2.1
    assert agent.sim_clock.stamp == 2.1


# ---------------------------------------------------------------------------
# V0.5.5：无会话空闲时 Topic 发现巡检指数退避
# ---------------------------------------------------------------------------
class _RecordingWaitEvent:
    """记录 discovery_loop 每次 wait 的 timeout，并在第 N 次后关停循环。"""

    def __init__(self, agent, stop_after: int) -> None:
        self._agent = agent
        self._stop_after = stop_after
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self._stop_after:
            self._agent.running = False
        return False

    def clear(self) -> None:
        pass

    def set(self) -> None:
        pass


def _discovery_agent(**overrides):
    agent = _agent(**overrides)
    agent._discover_sensor_topic = lambda defer_subscribe=False: ""
    agent._diagnose_silence = lambda now: None
    agent.running = True
    return agent


def test_discovery_loop_backs_off_when_idle() -> None:
    """无会话时巡检间隔 5→10→20 指数退避并封顶 idle_discovery_interval_s。"""
    agent = _discovery_agent(topic_discovery_interval_s=5.0,
                             idle_discovery_interval_s=20.0)
    evt = _RecordingWaitEvent(agent, stop_after=5)
    agent._rediscover_evt = evt

    agent.discovery_loop()

    assert agent.session.active is False
    assert evt.waits == [5.0, 10.0, 20.0, 20.0, 20.0]


def test_discovery_loop_uses_base_interval_when_session_active() -> None:
    """会话活跃时不退避，恒按基础周期巡检。"""
    agent = _discovery_agent(topic_discovery_interval_s=5.0,
                             idle_discovery_interval_s=60.0)
    _boot(agent)
    assert agent.session.active is True
    evt = _RecordingWaitEvent(agent, stop_after=3)
    agent._rediscover_evt = evt

    agent.discovery_loop()

    assert evt.waits == [5.0, 5.0, 5.0]


def test_discovery_loop_idle_interval_never_below_base() -> None:
    """idle_discovery_interval_s 配得比基础周期还小时仍以基础周期为准。"""
    agent = _discovery_agent(topic_discovery_interval_s=5.0,
                             idle_discovery_interval_s=2.0)
    evt = _RecordingWaitEvent(agent, stop_after=4)
    agent._rediscover_evt = evt

    agent.discovery_loop()

    assert evt.waits == [5.0, 5.0, 5.0, 5.0]


def test_default_async_heavy_publish_disabled_and_yaml_enables() -> None:
    """V0.5.6：内置默认关（单测/裸默认不变），部署 YAML 开 true。"""
    assert mod.DEFAULT_CONFIG["async_heavy_publish"] is False
    yaml_path = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "config", "sil_bridge_params.yaml"))
    with open(yaml_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    assert "async_heavy_publish: true" in text


def test_async_heavy_publish_off_publishes_inline() -> None:
    """开关关：重流在消费线程内 decode+publish（旧行为不变）。"""
    agent = _agent()
    _boot(agent)
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    assert len(agent.publishers["lidar"].published) == 1
    assert agent._heavy_pending == {}


def test_async_heavy_publish_defers_and_worker_publishes() -> None:
    """开关开：消费线程只入槽，decode+publish 交独立 worker（不卡消费线程）。"""
    agent = _agent(async_heavy_publish=True)
    _boot(agent)
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    assert agent.publishers["lidar"].published == []
    assert "lidar" in agent._heavy_pending
    agent.running = True
    agent._start_heavy_worker()
    deadline = time.time() + 2.0
    while agent.publishers["lidar"].published == [] and time.time() < deadline:
        time.sleep(0.01)
    agent.running = False
    assert len(agent.publishers["lidar"].published) == 1
    row = next(r for r in agent.telemetry.report()["rows"] if r["stream"] == "lidar")
    assert row["recv_total"] == 1 and row["pub_total"] == 1


def test_async_heavy_overwrite_keeps_latest_and_counts_drop() -> None:
    """按流只保留最新一帧：旧帧被覆盖计入 drop，流水账「收=发+丢」对得上。"""
    agent = _agent(async_heavy_publish=True)
    _boot(agent)
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    _feed(agent, "lidar", _lidar_payload([(5.0, 6.0, 7.0, 8.0)]), {"point_bytes": 16})
    assert len(agent._heavy_pending) == 1
    assert agent.publishers["lidar"].published == []
    row = next(r for r in agent.telemetry.report()["rows"] if r["stream"] == "lidar")
    assert row["recv_total"] == 2
    assert row["drop_total"] == 1
    assert "异步发布覆盖" in row["reasons"]
    payload, _meta, _ts = agent._heavy_pending["lidar"]
    assert payload == _lidar_payload([(5.0, 6.0, 7.0, 8.0)])


def test_async_heavy_worker_drains_pending_on_stop() -> None:
    """停止信号后仍把槽内待发布帧排空，不丢最后一帧。"""
    agent = _agent(async_heavy_publish=True)
    _boot(agent)
    _feed(agent, "lidar", _lidar_payload([(1.0, 2.0, 3.0, 4.0)]), {"point_bytes": 16})
    agent.running = False
    agent.heavy_publish_loop()
    assert len(agent.publishers["lidar"].published) == 1


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("PASS %s" % name)
    print("NODE_OK: %d tests" % len(tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
