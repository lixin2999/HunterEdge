#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""SIL 会话状态机：sim_id 绑定、传感器断流看门狗、控制回传序号（V0.2.0）。

与 :mod:`sil_bridge_agent.codec` 一样**不依赖 rclpy / confluent_kafka**，
纯逻辑可单测。ROS 节点只负责把这里的判定结果落到发布/生产动作上。

────────────────────────────────────────────────────────────────────────
三条安全语义（与 HunterSim B2 / 车端 safety_guard 对齐）
────────────────────────────────────────────────────────────────────────
1. **会话绑定**：正则订阅 ``^carla\..+\.edge_sensor$`` 会收到所有仿真实例的帧，
   必须按 ``session`` boot 帧绑定唯一 sim_id，之后只处理该实例的数据；
   ``sim_id_filter`` 非空时进一步限定（多车/多实例共用 broker 的隔离手段）。
2. **传感器断流停发**：上行断流 > ``watchdog_ms``（默认 500ms）时**停发 ROS 帧**，
   让车端 ``safety_guard`` 的 ``scan_timeout``/``cmd_timeout`` 超时停车语义自然生效
   （而不是由桥接层伪造一帧零速点云——伪造数据会让感知以为「前方空旷」）。
   控制回传**不停**：继续转发全栈产出的 /cmd_vel（此时 safety_guard 已输出零速），
   仿真端因此拿到新鲜控制帧，由它自己的看门狗决定刹停，两侧语义不互相掩盖。
3. **stop 补零速**：收到会话 stop 帧后停发，并**补恰好一帧零速**控制，
   确保仿真自车不会沿用最后一帧指令滑行（与 remote_agent 的交还驾驶权收尾同构）。
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Dict, List, Optional

from .codec import (
    build_control_frame,
    envelope_meta,
    envelope_sim_ts,
    envelope_step_id,
    session_phase,
    session_sim_id,
    sim_id_from_topic,
)

#: 默认看门狗（毫秒）：与仿真端 ``EdgeLinkSettings.watchdog_ms`` 和车端
#: ``safety_guard`` 的 ``scan_timeout``/``cmd_timeout``（0.5s）同口径。
DEFAULT_WATCHDOG_MS = 500

#: 断流告警限频间隔（秒）：避免 500ms 一次的看门狗判定刷屏日志。
STALE_LOG_INTERVAL_S = 5.0

#: 上行流中文名（日志可读性；未知流回落原名）。顺序即明细行的打印顺序。
STREAM_LABELS: Dict[str, str] = {
    "lidar": "点云",
    "rgb": "彩色图",
    "depth": "深度图",
    "imu": "IMU",
    "ego_state": "自车真值",
}

#: 明细行必须携带的稳定前缀（hunter_sil_up.sh 的 ⑦ 闸门按它切块）。
STREAM_LOG_PREFIX = "SIL 数据｜"

#: V0.5.0 E-B：质量快照默认覆盖的上行流（顺序与仿真端 data_quality 一致；
#: 未收到的流以 0 计，出现过的其它流也会并入 recv）。
QUALITY_STREAMS = ("lidar", "rgb", "depth", "imu", "ego_state")

#: V0.5.1（L2）：控制帧携带 `quality` 快照的间隔上限（秒）。
#: 20Hz 控制帧不逐帧带完整快照（5 流×3 int + 2 标量 → 带宽/序列化浪费）：
#: 首帧、stop 零速收尾帧与每满间隔一帧携带（快照为累计值，latest-wins 不丢计数）；
#: 规范 §5.3 已注明该上限。``<=0`` 关闭节流（逐帧携带，联调/兼容用）。
QUALITY_SEND_INTERVAL_S = 1.0

#: 仿真时钟“推进”的浮点容差（相邻 sim_ts 差值需大于此值才算前进）。
_CLOCK_ADVANCE_EPS_S = 1e-9

#: V0.5.5：非 ego_state 流与 ego_state 时钟的允许偏差（秒）。
#: 上行信封 sim_ts 以场景 tick 时钟为准、ego_state 为权威；若某流因版本不匹配
#: 仍携带 CARLA 绝对时间等另一套时钟，偏差远超此值，不得污染控制帧时钟与 /clock。
_CLOCK_MIX_GUARD_S = 5.0


class SimClockRelay:
    """仿真时钟中继状态机（V0.5.0 E-A；纯逻辑，不依赖 rclpy）。

    输入：上行信封的 ``sim_ts``（与 :class:`SessionState` 时钟缓存同源）；
    输出：应发布到 ``/clock`` 的单调 stamp（秒）；停滞超 ``watchdog_ms``
    时 :meth:`poll` 返回 None（停发）。

    语义：

    * **相邻 sim_ts 差值驱动**：只有 sim_ts 变大才算推进（不拿墙钟推算
      仿真时间）；相邻信封的 sim_ts 差就是下游看到的时间增量；
    * **跨机抖动不倒退**：``stamp = max(上一 stamp, sim_ts)``——乱序/回退
      的信封不会让 /clock 倒退；
    * **停滞停发**：sim_ts 超过 ``watchdog_ms`` 墙钟未推进 → 返回 None，
      下游 ``use_sim_time`` 节点随之超时，不拿旧时钟续命；
    * ``reset()`` 用于会话切换（新场景 sim_ts 从 0 重新计数，必须解除
      上一轮的单调钳位）。

    ``watchdog_ms<=0`` 关闭停滞判定（仅联调）。
    """

    def __init__(self, *, watchdog_ms: int = DEFAULT_WATCHDOG_MS) -> None:
        self._lock = threading.Lock()
        self._watchdog_s = max(0.0, float(watchdog_ms) / 1000.0)
        self._stamp: Optional[float] = None
        self._last_input: Optional[float] = None
        self._last_advance_wall: Optional[float] = None
        self._stalled = False

    def note_sim_ts(self, sim_ts: Optional[float], now: Optional[float] = None) -> bool:
        """记录一个上行信封的 ``sim_ts``；返回本次是否推进了时钟。"""
        if sim_ts is None:
            return False
        try:
            ts = float(sim_ts)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(ts):
            return False
        now = time.time() if now is None else now
        with self._lock:
            advanced = False
            if self._last_input is None:
                advanced = True
                self._last_advance_wall = now
            elif ts > self._last_input + _CLOCK_ADVANCE_EPS_S:
                advanced = True
                self._last_advance_wall = now
            if advanced:
                self._stalled = False
            # 基线只升不降：乱序旧信封不得把「下次推进」的标准拉低
            if self._last_input is None or ts > self._last_input:
                self._last_input = ts
            # 跨机抖动/乱序：单调钳位，不产生时间倒退
            if self._stamp is None or ts > self._stamp:
                self._stamp = ts
            return advanced

    def poll(self, now: Optional[float] = None) -> Optional[float]:
        """取当前应发布的 stamp（秒）；无时钟或停滞超 watchdog_ms 返回 None。"""
        now = time.time() if now is None else now
        with self._lock:
            if self._stamp is None or self._last_advance_wall is None:
                return None
            if (
                self._watchdog_s > 0.0
                and (now - self._last_advance_wall) > self._watchdog_s
            ):
                self._stalled = True
                return None
            return self._stamp

    def reset(self) -> None:
        """会话切换：清空单调钳位与推进时间戳（新场景 sim_ts 从头计）。"""
        with self._lock:
            self._stamp = None
            self._last_input = None
            self._last_advance_wall = None
            self._stalled = False

    @property
    def stamp(self) -> Optional[float]:
        """最近一次钳位后的 stamp（未收到 sim_ts 为 None）。"""
        with self._lock:
            return self._stamp

    @property
    def stalled(self) -> bool:
        """最近一次 :meth:`poll` 是否判为停滞停发。"""
        with self._lock:
            return self._stalled


class SessionState:
    """单会话状态机（线程安全：Kafka 消费线程写、ROS 定时器线程读）。

    Args:
        watchdog_ms: 传感器断流阈值（毫秒），<=0 表示关闭看门狗（仅联调用）。
        sim_id_filter: 只接受该 sim_id 的会话（空串=接受首个 boot 帧）。
        stale_log_interval_s: 断流告警限频间隔。
        quality_interval_s: 控制帧 `quality` 快照携带间隔（秒，V0.5.1 L2；<=0 逐帧携带）。
    """

    def __init__(
        self,
        *,
        watchdog_ms: int = DEFAULT_WATCHDOG_MS,
        sim_id_filter: str = "",
        stale_log_interval_s: float = STALE_LOG_INTERVAL_S,
        quality_interval_s: float = QUALITY_SEND_INTERVAL_S,
    ) -> None:
        self._lock = threading.RLock()
        self._watchdog_s = max(0.0, float(watchdog_ms) / 1000.0)
        self._sim_id_filter = str(sim_id_filter or "")
        self._stale_log_interval_s = max(0.0, float(stale_log_interval_s))
        self._quality_interval_s = max(0.0, float(quality_interval_s))

        self._sim_id = ""
        self._active = False
        self._scene_id = ""
        self._map_id = ""
        self._last_sensor_ts: Optional[float] = None
        self._stop_zero_pending = False
        self._seq = 0
        # V0.2.0 统一时钟契约：最近一帧的仿真时钟/步号（控制回传透传），
        # 以及 boot 帧携带的 run/标定/种子（会话绑定与复现溯源）。
        self._last_sim_ts: Optional[float] = None
        self._last_step_id: Optional[int] = None
        # V0.5.5：ego_state（或 boot）写入的时钟权威，用于门控混钟流的 sim_ts
        self._ego_sim_ts: Optional[float] = None
        self._run_id = ""
        self._calib_version = ""
        self._seed: Optional[int] = None

        # 诊断计数（health/event 上报与本地日志用）
        self._sensor_frames: Dict[str, int] = {}
        self._control_frames = 0
        self._rejected_frames = 0
        self._stale_episodes = 0
        self._stale = False
        self._last_stale_log_ts = 0.0
        self._boot_ts: Optional[float] = None
        self._stop_ts: Optional[float] = None

        # V0.5.0 E-B：逐流质量统计（recv/drop/seq_gaps）与仿真时钟停滞观测
        self._stream_recv: Dict[str, int] = {}
        self._stream_drop: Dict[str, int] = {}
        self._stream_seq_gaps: Dict[str, int] = {}
        self._stream_last_seq: Dict[str, int] = {}
        self._sim_clock_advance_wall: Optional[float] = None
        self._sim_clock_stall_max_ms = 0.0
        # V0.5.1（L2）：上一次控制帧携带 quality 的墙钟时刻（节流基准）
        self._last_quality_send_ts: Optional[float] = None

    # ── 只读视图 ────────────────────────────────────────────────────────────

    @property
    def sim_id(self) -> str:
        """当前绑定的仿真实例 ID（未绑定为空串）。"""
        with self._lock:
            return self._sim_id

    @property
    def active(self) -> bool:
        """会话是否存续（boot 置真、stop 置假）。"""
        with self._lock:
            return self._active

    @property
    def sensor_topic(self) -> str:
        """绑定实例的上行 Topic（未绑定为空串）。"""
        with self._lock:
            return f"carla.{self._sim_id}.edge_sensor" if self._sim_id else ""

    @property
    def control_topic(self) -> str:
        """绑定实例的下行 Topic（未绑定为空串）。"""
        with self._lock:
            return f"carla.{self._sim_id}.edge_control" if self._sim_id else ""

    @property
    def sim_ts(self) -> Optional[float]:
        """最近一帧传感器携带的仿真时钟（旧版仿真端无字段为 None）。"""
        with self._lock:
            return self._last_sim_ts

    @property
    def step_id(self) -> Optional[int]:
        """最近一帧的同步步进序号。"""
        with self._lock:
            return self._last_step_id

    @property
    def run_id(self) -> str:
        """boot 帧携带的平台批量执行 run ID（单实例执行为空串）。"""
        with self._lock:
            return self._run_id

    @property
    def calib_version(self) -> str:
        """boot 帧携带的标定版本（缺失为空串）。"""
        with self._lock:
            return self._calib_version

    @property
    def seed(self) -> Optional[int]:
        """boot 帧携带的确定性随机种子（缺失为 None）。"""
        with self._lock:
            return self._seed

    # ── 会话信令 ────────────────────────────────────────────────────────────

    def handle_session(self, envelope: Dict[str, Any], now: Optional[float] = None) -> str:
        """处理 session 帧，返回相位（``boot``/``stop``/``""``=非会话或非法）。

        boot 幂等：同一 sim_id 重复 boot 不重置看门狗与计数（仿真端重连会重发）；
        不同 sim_id 的 boot 视为**会话切换**，重置全部状态（避免串实例数据）。
        """
        phase = session_phase(envelope)
        if phase is None:
            return ""
        now = time.time() if now is None else now
        meta = envelope_meta(envelope)
        incoming = session_sim_id(envelope) or sim_id_from_topic(envelope.get("_topic", ""))
        with self._lock:
            if self._sim_id_filter and incoming and incoming != self._sim_id_filter:
                self._rejected_frames += 1
                return ""
            if phase == "boot":
                if self._active and incoming and incoming != self._sim_id:
                    self._reset_locked()
                if incoming:
                    self._sim_id = incoming
                self._active = True
                self._stop_zero_pending = False
                self._scene_id = str(meta.get("scene_id") or "")
                self._map_id = str(meta.get("map_id") or "")
                # V0.2.0：boot meta 透传 run/标定/种子与时钟（重复 boot 幂等刷新）
                self._run_id = str(meta.get("run_id") or "")
                self._calib_version = str(meta.get("calib_version") or "")
                seed = meta.get("seed")
                try:
                    self._seed = int(seed) if seed is not None else None
                except (TypeError, ValueError):
                    self._seed = None
                boot_sim_ts = envelope_sim_ts(meta)
                if boot_sim_ts is not None:
                    self._track_sim_clock_locked(boot_sim_ts, now)
                    # V0.5.2：单调取大（重发 boot 不回退已见时钟/步序）
                    if self._last_sim_ts is None or boot_sim_ts > self._last_sim_ts:
                        self._last_sim_ts = boot_sim_ts
                    # V0.5.5：boot 时钟同样种子化 ego 权威时钟（首个 ego_state 到达前
                    # 仍需门控混钟流；ego_state 到达后以其为准覆盖）
                    if self._ego_sim_ts is None or boot_sim_ts > self._ego_sim_ts:
                        self._ego_sim_ts = boot_sim_ts
                boot_step_id = envelope_step_id(meta)
                if boot_step_id is not None:
                    if self._last_step_id is None or boot_step_id > self._last_step_id:
                        self._last_step_id = boot_step_id
                self._boot_ts = now
                self._stop_ts = None
                # boot 即视为链路新鲜：仿真端随后立刻馈送传感器，
                # 若这里不置位，首个 500ms 窗口内会被误判断流而停发。
                self._last_sensor_ts = now
                self._stale = False
                return "boot"
            # stop：只对已绑定实例生效（未 boot 就收到 stop 属噪声）
            if not self._active:
                return ""
            if incoming and self._sim_id and incoming != self._sim_id:
                self._rejected_frames += 1
                return ""
            self._active = False
            self._stop_zero_pending = True
            self._stop_ts = now
            return "stop"

    def _reset_locked(self) -> None:
        """会话切换时清空状态（调用方持锁）。"""
        self._sim_id = ""
        self._active = False
        self._scene_id = ""
        self._map_id = ""
        self._last_sensor_ts = None
        self._stop_zero_pending = False
        self._last_sim_ts = None
        self._last_step_id = None
        self._ego_sim_ts = None
        self._run_id = ""
        self._calib_version = ""
        self._seed = None
        self._sensor_frames.clear()
        self._control_frames = 0
        self._stale_episodes = 0
        self._stale = False
        self._boot_ts = None
        self._stop_ts = None
        self._stream_recv.clear()
        self._stream_drop.clear()
        self._stream_seq_gaps.clear()
        self._stream_last_seq.clear()
        self._sim_clock_advance_wall = None
        self._sim_clock_stall_max_ms = 0.0
        self._last_quality_send_ts = None

    # ── 帧准入 ──────────────────────────────────────────────────────────────

    def accepts(self, topic: str) -> bool:
        """该 Topic 的帧是否属于当前会话（正则订阅下的实例隔离）。"""
        with self._lock:
            if not self._active or not self._sim_id:
                return False
            incoming = sim_id_from_topic(topic)
            return bool(incoming) and incoming == self._sim_id

    def note_sensor(
        self,
        stream: str,
        now: Optional[float] = None,
        sim_ts: Optional[float] = None,
        step_id: Optional[int] = None,
        seq: Optional[int] = None,
    ) -> bool:
        """记录一帧已接受的传感器（刷新看门狗时间戳 + 分流计数）。

        V0.2.0：``sim_ts``/``step_id`` 非 None 时同步刷新会话时钟缓存
        （控制回传透传与 ROS sim-time stamp 的唯一来源）。

        V0.5.0 E-B：同时维护逐流质量统计——``recv`` 计数、上行信封 ``seq``
        → ``seq_gaps``（缺口帧数，与仿真端 data_quality 同口径）与仿真时钟
        停滞观测（相邻推进的最大墙钟间隔 + 当前未推进时长）。

        V0.5.5：以 ``ego_state`` 为时钟权威。ego_state 帧的 ``sim_ts`` 直接
        更新权威时钟；其它流仅当其 ``sim_ts`` 与权威时钟偏差 ≤
        :data:`_CLOCK_MIX_GUARD_S` 时才允许推进时钟缓存（防异构版本的
        CARLA 绝对时间等混钟流把控制帧 sim_ts 与 /clock 拖偏）。

        Returns:
            本帧 ``sim_ts`` 是否被接受为会话时钟（混钟被拒为 False；
            ``sim_ts`` 为 None 时返回 True，不构成拒收）。
        """
        now = time.time() if now is None else now
        with self._lock:
            self._last_sensor_ts = now
            self._sensor_frames[stream] = self._sensor_frames.get(stream, 0) + 1
            self._stream_recv[stream] = self._stream_recv.get(stream, 0) + 1
            if seq is not None:
                self._track_stream_seq_locked(stream, int(seq))
            clock_ok = True
            if sim_ts is not None:
                ts = float(sim_ts)
                is_ego = stream == "ego_state"
                if is_ego:
                    # 权威流：直接刷新权威时钟
                    if self._ego_sim_ts is None or ts > self._ego_sim_ts:
                        self._ego_sim_ts = ts
                elif self._ego_sim_ts is not None and abs(ts - self._ego_sim_ts) > _CLOCK_MIX_GUARD_S:
                    # 混钟流（如另一套绝对时间）：不推进会话时钟也不更新步序基线
                    clock_ok = False
                if clock_ok:
                    self._track_sim_clock_locked(ts, now)
                    # V0.5.2：多流并发乱序到达时旧帧不得把时钟/步序回退（否则控制回传
                    # 透传的 sim_ts/step_id 会倒退，仿真端帧屏障/时钟监测误判滞后）
                    if self._last_sim_ts is None or ts > self._last_sim_ts:
                        self._last_sim_ts = ts
            if step_id is not None and clock_ok:
                if self._last_step_id is None or int(step_id) > self._last_step_id:
                    self._last_step_id = int(step_id)
            if self._stale:
                self._stale = False
            return clock_ok

    def note_drop(self, stream: str) -> None:
        """记录一帧在车端被丢弃（限频或解码/装配失败），计入 ``quality.recv.<stream>.drop``。"""
        with self._lock:
            self._stream_drop[stream] = self._stream_drop.get(stream, 0) + 1

    def _track_stream_seq_locked(self, stream: str, seq: int) -> None:
        """累加该流的上行信封 seq 缺口（调用方持锁，V0.5.0 E-B）。

        与仿真端 ``_handle_control`` / 上行缺口口径一致：只计缺口帧数
        ``seq - last - 1``；重复/乱序（seq <= last）不回写基线，避免误报。
        """
        last = self._stream_last_seq.get(stream)
        if last is not None and seq > last + 1:
            self._stream_seq_gaps[stream] = (
                self._stream_seq_gaps.get(stream, 0) + (seq - last - 1)
            )
        if last is None or seq > last:
            self._stream_last_seq[stream] = seq

    def _track_sim_clock_locked(self, sim_ts: float, now: float) -> None:
        """跟踪仿真时钟推进/停滞（调用方持锁，V0.5.0 E-B）。

        必须在更新 ``_last_sim_ts`` 之前调用：相邻 sim_ts 增大才算推进，
        推进时把距上次推进的墙钟间隔计入最大停滞；当前未推进时长在
        :meth:`quality_snapshot` 里按 ``now`` 现算。
        """
        if self._sim_clock_advance_wall is None:
            self._sim_clock_advance_wall = now
            return
        prev = self._last_sim_ts
        if prev is not None and sim_ts > prev + _CLOCK_ADVANCE_EPS_S:
            stall_ms = max(0.0, (now - self._sim_clock_advance_wall) * 1000.0)
            if stall_ms > self._sim_clock_stall_max_ms:
                self._sim_clock_stall_max_ms = stall_ms
            self._sim_clock_advance_wall = now

    def reject(self) -> None:
        """记录一帧被拒（非本会话/未绑定），供诊断定位串实例问题。"""
        with self._lock:
            self._rejected_frames += 1

    def quality_snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        """车端链路质量快照（V0.5.0 E-B，契约 ``carla_edge_control.quality``）。

        结构对齐 HunterCore ``carla_edge_control.schema.json``::

            {recv: {stream: {recv, drop, seq_gaps}},
             last_sim_ts: float|null, clock_stalled_ms: number}

        ``recv`` 固定覆盖五个上行流（未收到的以 0 计）；``drop`` 由调用方
        经 :meth:`note_drop` 记入（限频/解码失败）；``clock_stalled_ms`` 取
        历史最大停滞与当前未推进时长的较大者。
        """
        now = time.time() if now is None else now
        with self._lock:
            streams: List[str] = list(QUALITY_STREAMS)
            for name in (*self._stream_recv, *self._stream_drop, *self._stream_seq_gaps):
                if name not in streams:
                    streams.append(name)
            recv: Dict[str, Dict[str, int]] = {}
            for name in streams:
                recv[name] = {
                    "recv": int(self._stream_recv.get(name, 0)),
                    "drop": int(self._stream_drop.get(name, 0)),
                    "seq_gaps": int(self._stream_seq_gaps.get(name, 0)),
                }
            current_ms = 0.0
            if self._sim_clock_advance_wall is not None:
                current_ms = max(0.0, (now - self._sim_clock_advance_wall) * 1000.0)
            return {
                "recv": recv,
                "last_sim_ts": self._last_sim_ts,
                "clock_stalled_ms": round(max(self._sim_clock_stall_max_ms, current_ms), 1),
            }

    # ── 看门狗 ──────────────────────────────────────────────────────────────

    def sensor_fresh(self, now: Optional[float] = None) -> bool:
        """传感器链路是否新鲜（决定能否发布 ROS 帧）。

        未 boot / 已 stop / 从未收到传感器 / 断流超阈值 → False。
        ``watchdog_ms<=0`` 时只要求会话活跃且收到过帧（关闭超时判定，仅联调）。
        """
        now = time.time() if now is None else now
        with self._lock:
            if not self._active or self._last_sensor_ts is None:
                return False
            if self._watchdog_s <= 0.0:
                return True
            return (now - self._last_sensor_ts) <= self._watchdog_s

    def poll_stale(self, now: Optional[float] = None) -> bool:
        """看门狗判定并返回「是否应打印一次断流告警」（限频，避免刷屏）。

        与 :meth:`sensor_fresh` 分开：前者是纯判定（热路径每帧调用），
        本方法额外维护 episode 计数与日志节流（低频定时器调用）。
        """
        now = time.time() if now is None else now
        with self._lock:
            fresh = self.sensor_fresh(now)
            if fresh:
                self._stale = False
                return False
            if not self._active:
                return False
            if not self._stale:
                self._stale = True
                self._stale_episodes += 1
                self._last_stale_log_ts = now
                return True
            if now - self._last_stale_log_ts >= self._stale_log_interval_s:
                self._last_stale_log_ts = now
                return True
            return False

    # ── 控制回传 ────────────────────────────────────────────────────────────

    def _control_quality_locked(
        self, now: float, *, force: bool = False
    ) -> Optional[Dict[str, Any]]:
        """控制帧 `quality` 快照（附带 1Hz 节流，V0.5.1 L2；调用方持锁）。

        首次控制帧、``force``（stop 零速收尾帧）或距上次携带已满
        ``quality_interval_s`` 时返回快照并刷新计时；其余帧返回 None（帧里不写键）。
        快照为累计值，仿真端 latest-wins 保留最近一次，降频不丢计数。
        """
        if not force and self._last_quality_send_ts is not None:
            if (now - self._last_quality_send_ts) < self._quality_interval_s:
                return None
        self._last_quality_send_ts = now
        return self.quality_snapshot(now)

    def pop_control(
        self,
        linear_x: float,
        angular_z: float,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """构造一帧下行控制；不该发时返回 None。

        * 会话活跃：按入参构造，seq 严格递增（仿真端按 seq 去重）。
        * stop 待收尾：**强制零速**并消耗掉该待办（恰好一帧），之后返回 None。
        * 未 boot / 已收尾：None。
        * V0.5.1（L2）：``quality`` 快照按 ``quality_interval_s``（默认 1s）节流携带，
          首帧与 stop 零速收尾帧必带；其余帧省略该键（仿真端保留最近一次快照）。
        """
        now = time.time() if now is None else now
        with self._lock:
            if self._stop_zero_pending:
                self._stop_zero_pending = False
                self._seq += 1
                self._control_frames += 1
                return build_control_frame(
                    0.0, 0.0, self._seq, int(now * 1e9),
                    sim_ts=self._last_sim_ts, step_id=self._last_step_id,
                    quality=self._control_quality_locked(now, force=True),
                )
            if not self._active or not self._sim_id:
                return None
            self._seq += 1
            self._control_frames += 1
            return build_control_frame(
                linear_x, angular_z, self._seq, int(now * 1e9),
                sim_ts=self._last_sim_ts, step_id=self._last_step_id,
                quality=self._control_quality_locked(now),
            )

    def control_pending(self) -> bool:
        """是否还欠一帧 stop 零速收尾（节点退出前据此补发）。"""
        with self._lock:
            return self._stop_zero_pending

    def close(self, now: Optional[float] = None) -> bool:
        """进程退出收尾：等价于收到 stop 帧（活跃则置停并欠一帧零速）。

        覆盖「没收到 stop 帧就退出」的路径（SIGINT / systemd 重启 / 崩溃恢复）：
        不补零速时仿真自车会沿用末帧指令滑行到看门狗超时
        （500ms × 3.5m/s ≈ 1.75m）。与 stop 帧共用同一待办，故**幂等**：
        第二次调用不再补帧；未 boot 时返回 False（不得凭空产生控制帧）。
        """
        now = time.time() if now is None else now
        with self._lock:
            if not self._active:
                return False
            self._active = False
            self._stop_zero_pending = True
            self._stop_ts = now
            return True

    # ── 诊断 ────────────────────────────────────────────────────────────────

    def stats(self, now: Optional[float] = None) -> Dict[str, Any]:
        """链路诊断快照（脱敏；供 health 上报与本地日志）。"""
        now = time.time() if now is None else now
        with self._lock:
            age_ms = (
                round((now - self._last_sensor_ts) * 1000.0, 1)
                if self._last_sensor_ts is not None
                else None
            )
            return {
                "active": self._active,
                "sim_id": self._sim_id,
                "scene_id": self._scene_id,
                "map_id": self._map_id,
                "sensor_topic": self.sensor_topic,
                "control_topic": self.control_topic,
                "watchdog_ms": int(self._watchdog_s * 1000),
                "sensor_age_ms": age_ms,
                "sensor_fresh": self.sensor_fresh(now),
                "stale": self._stale,
                "stale_episodes": self._stale_episodes,
                "sensor_frames": dict(self._sensor_frames),
                "control_frames": self._control_frames,
                "rejected_frames": self._rejected_frames,
                "stop_zero_pending": self._stop_zero_pending,
                "uptime_s": round(now - self._boot_ts, 3) if self._boot_ts else None,
                # V0.2.0 统一时钟契约与会话溯源（墙钟诊断仍由 sensor_age_ms 承载）
                "sim_ts": self._last_sim_ts,
                "step_id": self._last_step_id,
                "run_id": self._run_id,
                "calib_version": self._calib_version,
                "seed": self._seed,
            }


class StreamTelemetry:
    """各流「Kafka 到达 → 解码 → ROS 发布」的窗口计数（V0.3.6）。

    现场盲区（2026-12-08 那几轮取证的真实卡点）：桥接此前只打
    ``传感器={'lidar': 97, ...} 控制=N 限频丢弃={'lidar': 3}``，三条关键信息全都看不到：

    1. **某条流是「没到达」还是「到了但被丢」**——``_publish_*`` 遇到解码失败
       （深度尺寸不符 / JPEG 解不开 / JSON 非法 / 点云字节布局不符）是**静默 return**，
       与「仿真端根本没发」在日志里完全同形。面板只见 depth 0.0Hz，无法判断该查
       仿真端限流还是查车端解码。
    2. **解码通过但下游没人要**——ROS 发布器的订阅者数为 0 时，帧照样 publish 成功，
       日志一切正常，而感知拿不到（节点崩溃/未订阅/话题名写错）。
    3. **到达间隔**——平均 Hz 掩盖抖动：5Hz 里有 1.2s 空洞照样能撞穿 0.5s 超时。

    ``StreamRateLimiter`` 限的是「发不发」，本类记的是「收了多少、丢在哪一步、
    发出去几帧、下游几个订阅者」。二者互补：前者护 CPU，后者护可观测性。

    线程安全：Kafka 消费线程写、看门狗线程读并清零窗口。
    """

    def __init__(self, streams: Optional[Any] = None) -> None:
        self._lock = threading.Lock()
        self._known: list = []
        for stream in (streams or ()):
            self._remember(stream)
        self._total: Dict[str, Dict[str, int]] = {}     # 进程累计
        self._win: Dict[str, Dict[str, int]] = {}       # 当前窗口
        self._reasons: Dict[str, Dict[str, int]] = {}   # 丢弃原因（累计）
        self._last_ts: Dict[str, float] = {}
        self._win_gap_ms: Dict[str, float] = {}
        self._win_start = time.time()

    # ── 写入 ────────────────────────────────────────────────────────────────

    def note_recv(self, stream: str, now: Optional[float] = None) -> None:
        """一帧已通过会话准入与限频（即将解码）。"""
        now = time.time() if now is None else now
        with self._lock:
            self._remember(stream)
            self._slot(self._win, stream)["recv"] += 1
            self._slot(self._total, stream)["recv"] += 1
            last = self._last_ts.get(stream)
            if last is not None:
                gap_ms = (now - last) * 1000.0
                if gap_ms > self._win_gap_ms.get(stream, 0.0):
                    self._win_gap_ms[stream] = gap_ms
            self._last_ts[stream] = now

    def note_pub(self, stream: str) -> None:
        """一帧已成功 publish 到 ROS。"""
        with self._lock:
            self._remember(stream)
            self._slot(self._win, stream)["pub"] += 1
            self._slot(self._total, stream)["pub"] += 1

    def note_drop(self, stream: str, reason: str) -> None:
        """一帧解码/装配失败被丢（``reason`` 供明细行点名，按原因计数）。"""
        with self._lock:
            self._remember(stream)
            self._slot(self._win, stream)["drop"] += 1
            self._slot(self._total, stream)["drop"] += 1
            bucket = self._reasons.setdefault(stream, {})
            bucket[reason] = bucket.get(reason, 0) + 1

    # ── 读取 ────────────────────────────────────────────────────────────────

    def report(self, now: Optional[float] = None) -> Dict[str, Any]:
        """取当前窗口快照并**清零窗口**（累加值保留，供明细行同时给出两层口径）。"""
        now = time.time() if now is None else now
        with self._lock:
            elapsed = max(1e-6, now - self._win_start)
            rows = []
            for stream in self._known:
                win = self._win.get(stream) or {"recv": 0, "pub": 0, "drop": 0}
                total = self._total.get(stream) or {"recv": 0, "pub": 0, "drop": 0}
                last = self._last_ts.get(stream)
                rows.append({
                    "stream": stream,
                    "label": STREAM_LABELS.get(stream, stream),
                    "recv": win["recv"],
                    "pub": win["pub"],
                    "drop": win["drop"],
                    "hz_in": win["recv"] / elapsed,
                    "hz_out": win["pub"] / elapsed,
                    "gap_max_ms": self._win_gap_ms.get(stream, 0.0),
                    "age_ms": None if last is None else (now - last) * 1000.0,
                    "recv_total": total["recv"],
                    "pub_total": total["pub"],
                    "drop_total": total["drop"],
                    "reasons": dict(self._reasons.get(stream) or {}),
                })
            out = {"elapsed_s": elapsed, "rows": rows}
            self._win = {}
            self._win_gap_ms = {}
            self._win_start = now
            return out

    # ── 内部 ────────────────────────────────────────────────────────────────

    def _remember(self, stream: str) -> None:
        stream = str(stream or "")
        if stream and stream not in self._known:
            self._known.append(stream)

    @staticmethod
    def _slot(table: Dict[str, Dict[str, int]], stream: str) -> Dict[str, int]:
        return table.setdefault(stream, {"recv": 0, "pub": 0, "drop": 0})


class StreamRateLimiter:
    """各流 ROS 发布限频（保护 Jetson CPU：上行 10Hz 不代表下游必须 10Hz）。

    ``fps<=0`` 表示不限频。与仿真端 ``EdgeLinkRuntime`` 的限频相互独立：
    仿真端限的是**上行带宽**，这里限的是**车端发布/感知负载**。
    """

    def __init__(self, fps_by_stream: Optional[Dict[str, float]] = None) -> None:
        self._fps = {str(k): float(v) for k, v in (fps_by_stream or {}).items()}
        self._last: Dict[str, float] = {}
        self._dropped: Dict[str, int] = {}
        self._lock = threading.Lock()

    def allow(self, stream: str, now: Optional[float] = None) -> bool:
        """是否放行该帧（放行则刷新时间戳；限频丢弃计入诊断）。

        ``now``：判定用时间戳（秒）。生产路径传**帧自身时间戳**（Kafka 消息 timestamp，
        见 ``SilBridgeAgent.on_message``）；缺省/无时间戳时取当前处理时刻。
        """
        now = time.time() if now is None else now
        fps = self._fps.get(stream, 0.0)
        with self._lock:
            if fps <= 0.0:
                self._last[stream] = now
                return True
            last = self._last.get(stream)
            interval = 1.0 / fps
            # ⚠ 必须留时间戳量级容差：生产用 time.time()（≈1.7e9），float64 在该
            #   量级的表示误差可达 ~4e-7s。不留容差时**恰好按标称周期到达**的帧会
            #   被算成「早到」而丢弃——上行 10Hz 配限频 10Hz 会退化成约 5Hz，
            #   表现为感知输入莫名减半且无任何报错。
            tol = max(1e-9, abs(now) * 1e-15)
            # V0.3.7：``now`` 在生产路径是**帧自身时间戳**（Kafka msg timestamp），不是处理
            #   时刻——poll 批量出队时处理时刻挤在微秒级，会把低于上限的流砍半。
            #   帧时间戳来自仿真机墙钟（与车端未对齐）：绝对值不可比、相邻差可用；
            #   若出现回退（乱序/时钟回拨），重置基线并放行，避免整条流被永久丢。
            if last is not None and now < last:
                self._last[stream] = now
                return True
            if last is not None and (now - last) < interval - tol:
                self._dropped[stream] = self._dropped.get(stream, 0) + 1
                return False
            self._last[stream] = now
            return True

    @property
    def dropped(self) -> Dict[str, int]:
        """各流限频丢弃计数。"""
        with self._lock:
            return dict(self._dropped)


__all__ = [
    "DEFAULT_WATCHDOG_MS", "STALE_LOG_INTERVAL_S", "STREAM_LABELS", "STREAM_LOG_PREFIX",
    "QUALITY_STREAMS", "SimClockRelay",
    "SessionState", "StreamRateLimiter", "StreamTelemetry",
]
