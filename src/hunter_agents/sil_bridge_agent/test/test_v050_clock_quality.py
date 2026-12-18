# -*- coding: utf-8 -*-
"""V0.5.0 时钟中继（E-A）与链路质量快照（E-B）纯逻辑单测。

覆盖：
* ``SimClockRelay``：sim_ts 驱动推进 / 跨机抖动不倒退 / 停滞超 watchdog_ms 停发 /
  reset 解除会话间单调钳位（方案 §4.1 E-A 单测要求）；
* ``envelope_seq`` 安全解析；
* ``build_control_frame`` 的 ``quality`` 可选键（缺省时旧键集逐字节不变）；
* ``SessionState.quality_snapshot``：recv/drop/seq_gaps/clock_stalled_ms 口径与
  HunterCore ``carla_edge_control.schema.json`` 结构对齐（additionalProperties=false）；
* ``pop_control`` 正常帧与 stop 零速帧均携带 ``quality``；
* V0.5.1 L2：``quality`` 按 1Hz 节流携带，首帧与 stop 零速帧必带、间隔内省略
  （仿真端 latest-wins 保留最近一次）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sil_bridge_agent.codec import (                        # noqa: E402
    build_control_frame,
    envelope_seq,
)
from sil_bridge_agent.session import (                      # noqa: E402
    QUALITY_STREAMS,
    SessionState,
    SimClockRelay,
)

SIM = "SIM-001"
OTHER = "SIM-002"
SENSOR_TOPIC = "carla.%s.edge_sensor" % SIM


def _session(phase: str, sim_id: str = SIM, **meta) -> dict:
    payload = {"phase": phase, "sim_id": sim_id}
    payload.update(meta)
    return {"stream": "session", "meta": payload, "payload_b64": "",
            "_topic": SENSOR_TOPIC}


# ---------------------------------------------------------------------------
# E-A：SimClockRelay
# ---------------------------------------------------------------------------
def test_relay_idle_before_first_sim_ts() -> None:
    relay = SimClockRelay(watchdog_ms=500)
    assert relay.poll(now=100.0) is None
    assert relay.stamp is None and relay.stalled is False
    # 非法/缺失 sim_ts 不得推进时钟
    assert relay.note_sim_ts(None, now=100.0) is False
    assert relay.note_sim_ts("abc", now=100.0) is False
    assert relay.note_sim_ts(float("nan"), now=100.0) is False
    assert relay.note_sim_ts(float("inf"), now=100.0) is False
    assert relay.poll(now=100.0) is None


def test_relay_advances_only_on_sim_ts_increase() -> None:
    relay = SimClockRelay(watchdog_ms=500)
    assert relay.note_sim_ts(12.5, now=100.0) is True
    assert relay.poll(now=100.0) == 12.5
    # 相邻信封 sim_ts 差值驱动（不按墙钟外推）
    assert relay.poll(now=100.3) == 12.5
    assert relay.note_sim_ts(12.6, now=100.4) is True
    assert relay.poll(now=100.4) == 12.6


def test_relay_jitter_never_regresses_stamp() -> None:
    relay = SimClockRelay(watchdog_ms=500)
    relay.note_sim_ts(12.6, now=100.0)
    # 乱序/回退的信封：不算推进、stamp 钳位不倒退
    assert relay.note_sim_ts(12.2, now=100.1) is False
    assert relay.poll(now=100.1) == 12.6
    assert relay.note_sim_ts(12.6, now=100.2) is False    # 相等也不算推进
    assert relay.poll(now=100.2) == 12.6


def test_relay_stops_after_watchdog_and_resumes_on_advance() -> None:
    relay = SimClockRelay(watchdog_ms=500)
    relay.note_sim_ts(1.0, now=100.0)
    assert relay.poll(now=100.5) == 1.0                   # 边界仍在窗内
    # 信封停滞超 watchdog_ms → 停发，不拿旧时钟续命
    assert relay.poll(now=100.501) is None
    assert relay.stalled is True
    # 停滞期间重复相同 sim_ts 不得续命
    assert relay.note_sim_ts(1.0, now=100.6) is False
    assert relay.poll(now=100.6) is None
    # sim_ts 重新推进 → 恢复发布
    assert relay.note_sim_ts(1.1, now=101.0) is True
    assert relay.poll(now=101.0) == 1.1
    assert relay.stalled is False


def test_relay_zero_watchdog_disables_stall_check() -> None:
    relay = SimClockRelay(watchdog_ms=0)
    relay.note_sim_ts(5.0, now=100.0)
    assert relay.poll(now=1000.0) == 5.0


def test_relay_reset_releases_monotonic_clamp() -> None:
    """会话切换：新场景 sim_ts 从 0 重计，reset 后不得卡在上一轮末尾。"""
    relay = SimClockRelay(watchdog_ms=500)
    relay.note_sim_ts(220.0, now=100.0)
    assert relay.poll(now=100.0) == 220.0
    relay.reset()
    assert relay.poll(now=100.1) is None
    assert relay.stamp is None
    assert relay.note_sim_ts(0.0, now=100.2) is True
    assert relay.poll(now=100.2) == 0.0


# ---------------------------------------------------------------------------
# codec：envelope_seq 与 build_control_frame(quality=...)
# ---------------------------------------------------------------------------
def test_envelope_seq_valid_and_invalid() -> None:
    assert envelope_seq({"seq": 5}) == 5
    assert envelope_seq({"seq": "7"}) == 7
    assert envelope_seq({"seq": 1.5}) == 1                 # int 截断容错
    assert envelope_seq({}) is None
    assert envelope_seq({"seq": None}) is None
    assert envelope_seq({"seq": "x"}) is None


def test_build_control_frame_without_quality_keeps_legacy_keys() -> None:
    frame = build_control_frame(0.5, 0.1, 2, wall_ts_ns=100)
    assert set(frame) == {"linear_x", "angular_z", "wall_ts_ns", "seq"}
    assert "quality" not in frame


def test_build_control_frame_with_quality_writes_field() -> None:
    quality = {
        "recv": {"lidar": {"recv": 3, "drop": 1, "seq_gaps": 2}},
        "last_sim_ts": 12.5,
        "clock_stalled_ms": 0.0,
    }
    frame = build_control_frame(1.0, 0.2, 4, wall_ts_ns=100,
                                sim_ts=12.5, step_id=250, quality=quality)
    assert frame["quality"] == quality
    assert frame["sim_ts"] == 12.5 and frame["step_id"] == 250


# ---------------------------------------------------------------------------
# E-B：SessionState.quality_snapshot
# ---------------------------------------------------------------------------
def test_quality_snapshot_default_matches_schema() -> None:
    s = SessionState()
    snap = s.quality_snapshot(now=100.0)
    # 契约 additionalProperties=false：顶层仅三键，每流仅三键
    assert set(snap) == {"recv", "last_sim_ts", "clock_stalled_ms"}
    assert set(snap["recv"]) == set(QUALITY_STREAMS)
    for name in QUALITY_STREAMS:
        assert set(snap["recv"][name]) == {"recv", "drop", "seq_gaps"}
        assert snap["recv"][name] == {"recv": 0, "drop": 0, "seq_gaps": 0}
    assert snap["last_sim_ts"] is None
    assert snap["clock_stalled_ms"] == 0.0


def test_quality_snapshot_counts_recv_and_drop() -> None:
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    s.note_sensor("lidar", now=100.1, seq=1, sim_ts=1.0)
    s.note_sensor("lidar", now=100.2, seq=2, sim_ts=1.1)
    s.note_sensor("imu", now=100.2, seq=1, sim_ts=1.1)
    s.note_drop("lidar")
    s.note_drop("lidar")
    s.note_drop("depth")
    snap = s.quality_snapshot(now=100.2)
    assert snap["recv"]["lidar"] == {"recv": 2, "drop": 2, "seq_gaps": 0}
    assert snap["recv"]["imu"] == {"recv": 1, "drop": 0, "seq_gaps": 0}
    assert snap["recv"]["depth"] == {"recv": 0, "drop": 1, "seq_gaps": 0}
    assert snap["recv"]["ego_state"] == {"recv": 0, "drop": 0, "seq_gaps": 0}


def test_quality_snapshot_seq_gaps_accumulates_missing_frames() -> None:
    """seq_gaps 口径与仿真端一致：只累加缺口帧数 seq-last-1，乱序不回写基线。"""
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    for seq in (1, 2, 5):
        s.note_sensor("lidar", now=100.1, seq=seq)
    assert s.quality_snapshot(now=100.1)["recv"]["lidar"]["seq_gaps"] == 2
    # 乱序旧帧（3 <= last 5）：不计缺口也不回退基线
    s.note_sensor("lidar", now=100.2, seq=3)
    assert s.quality_snapshot(now=100.2)["recv"]["lidar"]["seq_gaps"] == 2
    # 连续后继不再新增缺口
    s.note_sensor("lidar", now=100.3, seq=6)
    assert s.quality_snapshot(now=100.3)["recv"]["lidar"]["seq_gaps"] == 2


def test_quality_snapshot_clock_stalled_ms_tracks_max_and_current() -> None:
    s = SessionState()
    # boot 携带 sim_ts → 仿真时钟起点
    s.handle_session(_session("boot", sim_ts=1.0), now=100.0)
    # 400ms 后才推进 → 历史最大停滞 400ms
    s.note_sensor("lidar", now=100.4, sim_ts=1.1)
    snap = s.quality_snapshot(now=100.4)
    assert snap["last_sim_ts"] == 1.1
    assert snap["clock_stalled_ms"] == 400.0
    # 当前未推进 500ms 大于历史最大 → 取当前
    assert s.quality_snapshot(now=100.9)["clock_stalled_ms"] == 500.0
    # 500ms 后再次推进 → 历史最大刷新为 500ms；此后当前归零仍保留历史最大
    s.note_sensor("lidar", now=100.9, sim_ts=1.2)
    assert s.quality_snapshot(now=100.9)["clock_stalled_ms"] == 500.0
    assert s.quality_snapshot(now=101.0)["clock_stalled_ms"] == 500.0


def test_quality_counters_reset_on_session_switch() -> None:
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0), now=100.0)
    s.note_sensor("lidar", now=100.1, seq=1, sim_ts=1.1)
    s.note_sensor("lidar", now=100.2, seq=4, sim_ts=1.2)
    s.note_drop("lidar")
    assert s.quality_snapshot(now=100.2)["recv"]["lidar"]["recv"] == 2
    assert s.handle_session(_session("boot", sim_id=OTHER), now=101.0) == "boot"
    snap = s.quality_snapshot(now=101.0)
    assert snap["recv"]["lidar"] == {"recv": 0, "drop": 0, "seq_gaps": 0}
    assert snap["last_sim_ts"] is None
    assert snap["clock_stalled_ms"] == 0.0


# ---------------------------------------------------------------------------
# E-B：控制帧携带 quality
# ---------------------------------------------------------------------------
def test_pop_control_carries_quality_snapshot() -> None:
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0), now=100.0)
    s.note_sensor("lidar", now=100.2, seq=1, sim_ts=1.1)
    s.note_sensor("lidar", now=100.2, seq=3, sim_ts=1.1)
    s.note_drop("rgb")
    frame = s.pop_control(1.5, -0.3, now=100.5)
    assert frame is not None
    q = frame["quality"]
    assert q["recv"]["lidar"] == {"recv": 2, "drop": 0, "seq_gaps": 1}
    assert q["recv"]["rgb"] == {"recv": 0, "drop": 1, "seq_gaps": 0}
    assert q["last_sim_ts"] == 1.1
    assert q["clock_stalled_ms"] == 300.0                  # 100.2→100.5 未推进 300ms
    assert frame["sim_ts"] == 1.1 and "step_id" not in frame


def test_stop_zero_speed_frame_carries_quality() -> None:
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    s.handle_session(_session("stop"), now=100.1)
    assert s.control_pending() is True
    frame = s.pop_control(1.0, 0.0, now=100.2)
    assert frame is not None
    assert frame["linear_x"] == 0.0 and frame["angular_z"] == 0.0
    assert "quality" in frame
    assert set(frame["quality"]) == {"recv", "last_sim_ts", "clock_stalled_ms"}


# ---------------------------------------------------------------------------
# V0.5.1 L2：quality 1Hz 节流
# ---------------------------------------------------------------------------
def test_pop_control_quality_throttled_to_1hz() -> None:
    """首帧必带；1s 内后续帧不写 quality 键；满 1s 再带。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0), now=100.0)
    first = s.pop_control(1.0, 0.0, now=100.0)
    assert first is not None and "quality" in first
    mid = s.pop_control(1.0, 0.0, now=100.05)
    assert mid is not None and "quality" not in mid
    last = s.pop_control(1.0, 0.0, now=100.999)
    assert last is not None and "quality" not in last
    due = s.pop_control(1.0, 0.0, now=101.0)
    assert due is not None and "quality" in due
    assert due["quality"]["last_sim_ts"] == 1.0
    assert due["quality"]["recv"]["lidar"] == {"recv": 0, "drop": 0, "seq_gaps": 0}


def test_stop_zero_frame_always_carries_quality_despite_throttle() -> None:
    """stop 零速收尾帧不受 1Hz 节流限制（收尾快照必须带出）。"""
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    assert "quality" in s.pop_control(1.0, 0.0, now=100.0)
    s.handle_session(_session("stop"), now=100.05)
    frame = s.pop_control(1.0, 0.0, now=100.1)
    assert frame is not None
    assert frame["linear_x"] == 0.0 and frame["angular_z"] == 0.0
    assert "quality" in frame


def test_quality_throttle_resets_on_session_switch() -> None:
    """换会话（不同 sim_id boot → 重置状态）：新会话首帧必带 quality。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0), now=100.0)
    assert "quality" in s.pop_control(1.0, 0.0, now=100.0)
    assert s.handle_session(_session("boot", sim_id=OTHER), now=100.1) == "boot"
    frame = s.pop_control(1.0, 0.0, now=100.2)
    assert frame is not None and "quality" in frame


def test_quality_interval_zero_disables_throttle() -> None:
    """quality_interval_s<=0：关闭节流，逐帧携带（联调/兼容）。"""
    s = SessionState(quality_interval_s=0.0)
    s.handle_session(_session("boot"), now=100.0)
    assert "quality" in s.pop_control(1.0, 0.0, now=100.0)
    assert "quality" in s.pop_control(1.0, 0.0, now=100.01)
