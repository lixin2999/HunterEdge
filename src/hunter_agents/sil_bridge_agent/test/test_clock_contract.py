# -*- coding: utf-8 -*-
"""V0.2.0 统一时钟契约单测：codec 时钟字段解析 + session 时钟透传（纯逻辑）。

与 HunterSim edge_link 契约对齐：
* 上行信封/boot meta 的 ``sim_ts``/``step_id`` 安全解析（缺失/非法/非有限 → None）；
* 下行控制帧可选携带 ``sim_ts``/``step_id``（旧版仿真端无字段也能消费）；
* boot meta 的 ``run_id``/``calib_version``/``seed`` 会话溯源；
* 会话切换必须清空时钟与溯源字段（不得串实例数据）。
"""
from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sil_bridge_agent.codec import (                        # noqa: E402
    build_control_frame,
    envelope_sim_ts,
    envelope_step_id,
)
from sil_bridge_agent.session import SessionState           # noqa: E402

SIM = "SIM-001"
OTHER = "SIM-002"
SENSOR_TOPIC = "carla.%s.edge_sensor" % SIM


def _session(phase: str, sim_id: str = SIM, **meta) -> dict:
    payload = {"phase": phase, "sim_id": sim_id}
    payload.update(meta)
    return {"stream": "session", "meta": payload, "payload_b64": "",
            "_topic": SENSOR_TOPIC}


# ---------------------------------------------------------------------------
# codec：sim_ts / step_id 安全解析
# ---------------------------------------------------------------------------
def test_envelope_sim_ts_valid_values() -> None:
    assert envelope_sim_ts({"sim_ts": 12.5}) == 12.5
    assert envelope_sim_ts({"sim_ts": 0}) == 0.0
    assert envelope_sim_ts({"sim_ts": "3.25"}) == 3.25     # 字符串容错


def test_envelope_sim_ts_missing_or_invalid() -> None:
    assert envelope_sim_ts({}) is None                      # 旧版仿真端无字段
    assert envelope_sim_ts({"sim_ts": None}) is None
    assert envelope_sim_ts({"sim_ts": "abc"}) is None
    assert envelope_sim_ts({"sim_ts": [1.0]}) is None
    assert envelope_sim_ts({"sim_ts": float("nan")}) is None
    assert envelope_sim_ts({"sim_ts": float("inf")}) is None


def test_envelope_step_id_valid_and_invalid() -> None:
    assert envelope_step_id({"step_id": 42}) == 42
    assert envelope_step_id({"step_id": "7"}) == 7
    assert envelope_step_id({}) is None
    assert envelope_step_id({"step_id": None}) is None
    assert envelope_step_id({"step_id": "x"}) is None
    assert envelope_step_id({"step_id": 1.5}) == 1          # int 截断容错


def test_build_control_frame_carries_clock_fields() -> None:
    frame = build_control_frame(1.5, -0.2, 3, wall_ts_ns=100, sim_ts=12.5, step_id=250)
    assert frame["linear_x"] == 1.5 and frame["angular_z"] == -0.2
    assert frame["seq"] == 3 and frame["wall_ts_ns"] == 100
    assert frame["sim_ts"] == 12.5 and frame["step_id"] == 250


def test_build_control_frame_legacy_without_clock_fields() -> None:
    """不传时钟字段时帧结构与 V0.1.x 完全一致（旧仿真端按旧契约消费）。"""
    frame = build_control_frame(0.0, 0.0, 1, wall_ts_ns=100)
    assert set(frame) == {"linear_x", "angular_z", "wall_ts_ns", "seq"}


# ---------------------------------------------------------------------------
# session：boot 溯源与时钟缓存
# ---------------------------------------------------------------------------
def test_boot_parses_run_calib_seed_and_clock() -> None:
    s = SessionState()
    assert s.handle_session(
        _session("boot", run_id="RUN-9", calib_version="calib-v3", seed=1234,
                 sim_ts=1.0, step_id=20), now=100.0
    ) == "boot"
    assert s.run_id == "RUN-9" and s.calib_version == "calib-v3" and s.seed == 1234
    assert s.sim_ts == 1.0 and s.step_id == 20
    st = s.stats(now=100.0)
    assert st["run_id"] == "RUN-9" and st["calib_version"] == "calib-v3"
    assert st["seed"] == 1234 and st["sim_ts"] == 1.0 and st["step_id"] == 20


def test_boot_without_trace_fields_keeps_defaults() -> None:
    """旧版仿真端 boot 无新字段：溯源为空、时钟 None（控制帧不带时钟字段）。"""
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    assert s.run_id == "" and s.calib_version == "" and s.seed is None
    assert s.sim_ts is None and s.step_id is None
    frame = s.pop_control(1.0, 0.0, now=100.1)
    assert frame is not None and "sim_ts" not in frame and "step_id" not in frame


def test_boot_invalid_seed_is_none_not_error() -> None:
    s = SessionState()
    s.handle_session(_session("boot", seed="not-a-number"), now=100.0)
    assert s.seed is None


def test_note_sensor_refreshes_clock_cache() -> None:
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0, step_id=20), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=1.05, step_id=21)
    assert s.sim_ts == 1.05 and s.step_id == 21
    # 旧版帧（无时钟字段）不得清空已缓存时钟
    s.note_sensor("lidar", now=100.2)
    assert s.sim_ts == 1.05 and s.step_id == 21


def test_note_sensor_keeps_clock_and_step_monotonic() -> None:
    """V0.5.2：多流乱序到达时旧帧不得把缓存 sim_ts/step_id 回退。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0, step_id=20), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=1.5, step_id=30)
    s.note_sensor("lidar", now=100.2, sim_ts=1.2, step_id=24)  # 迟到旧帧
    assert s.sim_ts == 1.5 and s.step_id == 30
    frame = s.pop_control(1.0, 0.0, now=100.3)
    assert frame is not None and frame["sim_ts"] == 1.5 and frame["step_id"] == 30


def test_repeat_boot_does_not_regress_clock() -> None:
    """V0.5.2：重发 boot 携带较旧时钟/步序时不得回退已见最大值。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=5.0, step_id=100), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=5.5, step_id=110)
    s.handle_session(_session("boot", sim_ts=5.2, step_id=104), now=100.2)
    assert s.sim_ts == 5.5 and s.step_id == 110


def test_pop_control_passes_through_clock() -> None:
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=2.0, step_id=40), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=2.5, step_id=50)
    frame = s.pop_control(1.0, 0.1, now=100.2)
    assert frame is not None
    assert frame["sim_ts"] == 2.5 and frame["step_id"] == 50
    assert frame["seq"] == 1


def test_stop_zero_frame_still_carries_clock() -> None:
    """stop 补零速帧同样透传时钟：仿真端看门狗按 sim_ts 判新鲜。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=3.0, step_id=60), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=3.5, step_id=70)
    assert s.handle_session(_session("stop"), now=100.2) == "stop"
    frame = s.pop_control(9.9, 9.9, now=100.3)
    assert frame is not None
    assert frame["linear_x"] == 0.0 and frame["angular_z"] == 0.0
    assert frame["sim_ts"] == 3.5 and frame["step_id"] == 70
    assert s.pop_control(1.0, 0.0, now=100.4) is None


def test_session_switch_resets_clock_and_trace() -> None:
    s = SessionState()
    s.handle_session(_session("boot", run_id="RUN-1", calib_version="v1", seed=7,
                              sim_ts=5.0, step_id=100), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=5.5, step_id=110)
    first = s.pop_control(1.0, 0.0, now=100.2)
    assert first is not None
    # 切换到另一实例：旧时钟/溯源不得泄漏到新会话
    assert s.handle_session(
        _session("boot", sim_id=OTHER, sim_ts=0.5, step_id=1), now=101.0
    ) == "boot"
    assert s.sim_id == OTHER
    assert s.run_id == "" and s.calib_version == "" and s.seed is None
    assert s.sim_ts == 0.5 and s.step_id == 1
    frame = s.pop_control(1.0, 0.0, now=101.1)
    # seq 跨会话切换仍单调递增（重置会被仿真端按 seq<=last 去重丢弃）
    assert frame is not None and frame["seq"] == first["seq"] + 1
    assert frame["sim_ts"] == 0.5 and frame["step_id"] == 1


def test_repeat_boot_refreshes_trace_idempotently() -> None:
    """同 sim_id 重发 boot：溯源/时钟幂等刷新，计数不重置。"""
    s = SessionState()
    s.handle_session(_session("boot", run_id="RUN-1", sim_ts=1.0, step_id=2), now=100.0)
    s.note_sensor("lidar", now=100.1)
    s.handle_session(_session("boot", run_id="RUN-1", calib_version="v2",
                              sim_ts=1.5, step_id=3), now=100.2)
    assert s.calib_version == "v2" and s.sim_ts == 1.5 and s.step_id == 3
    assert s.stats(now=100.2)["sensor_frames"] == {"lidar": 1}


def test_note_sensor_ego_state_is_clock_authority() -> None:
    """V0.5.5：ego_state 写入权威时钟；偏差 >5s 的混钟流被拒但帧计数保留。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=1.0, step_id=20), now=100.0)
    assert s.note_sensor("ego_state", now=100.1, sim_ts=1.2, step_id=21) is True
    assert s.sim_ts == 1.2 and s.step_id == 21

    # 混钟流（如 CARLA 绝对时间）不推进时钟/步序，也不影响控制回传时钟
    assert s.note_sensor("lidar", now=100.2, sim_ts=1.0e6, step_id=999) is False
    assert s.sim_ts == 1.2 and s.step_id == 21
    frame = s.pop_control(1.0, 0.0, now=100.3)
    assert frame is not None and frame["sim_ts"] == 1.2 and frame["step_id"] == 21
    assert s.stats(now=100.3)["sensor_frames"]["lidar"] == 1

    # 同轮内偏差在容差内的流仍可推进会话时钟
    assert s.note_sensor("rgb", now=100.4, sim_ts=1.3, step_id=22) is True
    assert s.sim_ts == 1.3 and s.step_id == 22


def test_note_sensor_without_sim_ts_returns_true() -> None:
    """旧版帧无 sim_ts：不构成拒收，不得清空已缓存时钟。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=2.0, step_id=40), now=100.0)
    assert s.note_sensor("lidar", now=100.1) is True
    assert s.sim_ts == 2.0 and s.step_id == 40


def test_note_sensor_legacy_without_ego_authority_accepts_any_clock() -> None:
    """旧版 boot 无 sim_ts：尚无权威时钟时不启用混钟门控（向后兼容）。"""
    s = SessionState()
    s.handle_session(_session("boot"), now=100.0)
    assert s.note_sensor("lidar", now=100.1, sim_ts=1234.5, step_id=7) is True
    assert s.sim_ts == 1234.5 and s.step_id == 7


def test_session_switch_resets_ego_clock_authority() -> None:
    """切换实例必须清空旧会话的 ego 权威时钟（否则新会话首帧可能被误拒）。"""
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=100.0), now=100.0)
    s.note_sensor("ego_state", now=100.1, sim_ts=100.5)
    assert s.note_sensor("lidar", now=100.2, sim_ts=900.0) is False
    s.handle_session(_session("boot", sim_id=OTHER, sim_ts=0.5), now=101.0)
    assert s.note_sensor("lidar", now=101.1, sim_ts=1.0, step_id=3) is True
    assert s.sim_ts == 1.0 and s.step_id == 3


def test_clock_values_stay_finite() -> None:
    """非有限 sim_ts 不得进入会话缓存（codec 层已挡，双保险断言）。"""
    assert envelope_sim_ts({"sim_ts": math.inf}) is None
    s = SessionState()
    s.handle_session(_session("boot", sim_ts=float("nan")), now=100.0)
    assert s.sim_ts is None
