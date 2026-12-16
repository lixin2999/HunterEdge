# -*- coding: utf-8 -*-
"""vil_guard 状态机单测：会话绑定、vehicle 过滤、latest-wins、ttl fail-open（注入时钟）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from vil_guard_agent.guard import GuardState              # noqa: E402

SIM = "SIM-001"
OTHER = "SIM-002"
VID = "HUNTER-001"


def _constraint(seq: int = 1, sim_id: str = SIM, vehicle_id: str = VID,
                ttl_ms: int = 1000) -> dict:
    return {
        "schema_version": "1.0.0", "sim_id": sim_id, "vehicle_id": vehicle_id,
        "seq": seq, "sim_ts": 10.0 + seq * 0.1, "step_id": seq * 5,
        "constraint_type": "speed_limit", "speed_limit_ms": 0.5,
        "level": "warn", "issued_at": 1724035200.0, "ttl_ms": ttl_ms,
    }


def _bound(ttl_ms: int = 1000) -> GuardState:
    g = GuardState(VID)
    assert g.handle_boot(SIM, now=100.0) is True
    assert g.ingest(_constraint(seq=1, ttl_ms=ttl_ms), now=100.0) is True
    return g


# ---------------------------------------------------------------------------
# 会话绑定
# ---------------------------------------------------------------------------
def test_unbound_rejects_constraints() -> None:
    g = GuardState(VID)
    assert g.bound is False
    assert g.ingest(_constraint(), now=100.0) is False
    assert g.view(now=100.0) == {"active": False}
    assert g.stats(now=100.0)["rejected_session"] == 1


def test_boot_binds_and_filter_isolates() -> None:
    g = GuardState(VID, sim_id_filter=SIM)
    assert g.handle_boot(OTHER, now=100.0) is False
    assert g.bound is False
    assert g.handle_boot(SIM, now=100.0) is True
    assert g.sim_id == SIM and g.bound is True
    # 重复 boot 幂等
    assert g.handle_boot(SIM, now=100.5) is True


def test_other_instance_constraint_rejected() -> None:
    g = _bound()
    assert g.ingest(_constraint(seq=2, sim_id=OTHER), now=100.1) is False
    assert g.stats(now=100.1)["rejected_session"] == 1
    assert g.view(now=100.1)["seq"] == 1                 # 原约束不受影响


def test_other_vehicle_constraint_rejected() -> None:
    g = _bound()
    assert g.ingest(_constraint(seq=2, vehicle_id="HUNTER-002"), now=100.1) is False
    assert g.stats(now=100.1)["rejected_vehicle"] == 1


# ---------------------------------------------------------------------------
# latest-wins
# ---------------------------------------------------------------------------
def test_seq_latest_wins_dedup() -> None:
    g = _bound()
    assert g.ingest(_constraint(seq=3), now=100.1) is True
    assert g.ingest(_constraint(seq=2), now=100.2) is False   # 旧 seq 丢弃
    assert g.ingest(_constraint(seq=3), now=100.3) is False   # 重复 seq 丢弃
    assert g.view(now=100.3)["seq"] == 3
    st = g.stats(now=100.3)
    assert st["accepted"] == 2 and st["rejected_seq"] == 2


def test_view_carries_trace_fields() -> None:
    g = GuardState(VID)
    g.handle_boot(SIM, now=100.0)
    c = _constraint(seq=1)
    c["calib_version"] = "cal-v3"
    c["run_id"] = "RUN-9"
    g.ingest(c, now=100.0)
    view = g.view(now=100.2)
    assert view["active"] is True
    assert view["sim_ts"] == c["sim_ts"] and view["step_id"] == c["step_id"]
    assert view["calib_version"] == "cal-v3" and view["run_id"] == "RUN-9"
    assert view["received_at"] == 100.0


# ---------------------------------------------------------------------------
# ttl fail-open
# ---------------------------------------------------------------------------
def test_ttl_expiry_boundary_and_one_shot() -> None:
    g = _bound(ttl_ms=1000)
    assert g.constraint_active(now=100.999) is True
    assert g.tick(now=100.999) == ""
    assert g.constraint_active(now=101.001) is False
    assert g.tick(now=101.001) == "expire"                # 一次性动作
    assert g.tick(now=101.5) == ""                        # 不重复通知
    assert g.view(now=101.5) == {"active": False}
    assert g.stats(now=101.5)["expired"] == 1


def test_new_constraint_rearms_after_expiry() -> None:
    g = _bound(ttl_ms=500)
    assert g.tick(now=100.6) == "expire"
    assert g.ingest(_constraint(seq=2, ttl_ms=500), now=100.7) is True
    assert g.constraint_active(now=101.0) is True
    assert g.tick(now=101.3) == "expire"                  # 重新武装后可再次过期
    assert g.stats(now=101.3)["expired"] == 2


def test_stop_clears_and_signals_empty() -> None:
    g = _bound()
    assert g.handle_stop(SIM) is True                     # 有活跃约束 → 需发空约束
    assert g.bound is False
    assert g.view(now=100.5) == {"active": False}
    assert g.handle_stop(SIM) is False                    # 幂等：不再重复收尾
    # 异实例 stop 不得终止本会话
    g2 = _bound()
    assert g2.handle_stop(OTHER) is False
    assert g2.bound is True


def test_stop_without_constraint_no_empty_signal() -> None:
    g = GuardState(VID)
    g.handle_boot(SIM, now=100.0)
    assert g.handle_stop(SIM) is False


def test_session_switch_resets_constraint() -> None:
    g = _bound()
    assert g.handle_boot(OTHER, now=101.0) is True
    assert g.sim_id == OTHER
    assert g.view(now=101.0) == {"active": False}         # 旧约束不得泄漏
    assert g.ingest(_constraint(seq=1, sim_id=OTHER), now=101.1) is True
    assert g.stats(now=101.1)["session_switches"] == 1
    # 旧实例约束在切换后被拒
    assert g.ingest(_constraint(seq=9, sim_id=SIM), now=101.2) is False


def test_stats_shape() -> None:
    g = _bound()
    st = g.stats(now=100.2)
    assert set(st) == {
        "vehicle_id", "sim_id", "bound", "constraint_active", "last_seq",
        "constraint_age_ms", "accepted", "rejected_vehicle", "rejected_session",
        "rejected_seq", "expired", "session_switches",
    }
    assert st["constraint_age_ms"] == 200.0
    assert not any("password" in k or "sasl" in k for k in st)
