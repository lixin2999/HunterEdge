# -*- coding: utf-8 -*-
"""vil_guard codec 单测：契约校验逐条对齐 carla_vil_constraint.schema.json（纯逻辑）。"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from vil_guard_agent.codec import (                        # noqa: E402
    CONSTRAINT_TOPIC_REGEX,
    SESSION_TOPIC_REGEX,
    VIRTUAL_CONSTRAINT_TOPIC,
    constraint_payload,
    empty_constraint_payload,
    parse_constraint,
    sim_id_from_topic,
)

SIM = "sim-20261023-0001"
VID = "HUNTER-001"


def _frame(**over) -> bytes:
    body = {
        "schema_version": "1.0.0",
        "sim_id": SIM,
        "vehicle_id": VID,
        "seq": 42,
        "sim_ts": 15.52,
        "step_id": 776,
        "calib_version": "cal-20261023-0001",
        "constraint_type": "speed_limit",
        "speed_limit_ms": 0.3,
        "level": "warn",
        "reason": "sudden_cross pedestrian TTC < 3.0s",
        "issued_at": 1724035200.123,
        "ttl_ms": 1000,
    }
    body.update(over)
    return json.dumps(body).encode("utf-8")


def _zone_frame(**over) -> bytes:
    body = {
        "schema_version": "1.0.0",
        "sim_id": SIM,
        "vehicle_id": VID,
        "seq": 43,
        "sim_ts": 15.62,
        "step_id": 781,
        "constraint_type": "danger_zone",
        "zone": {"x": 125.3, "y": 67.9, "radius_m": 3.0, "frame": "carla"},
        "level": "stop",
        "issued_at": 1724035200.223,
        "ttl_ms": 1000,
    }
    body.update(over)
    return json.dumps(body).encode("utf-8")


# ---------------------------------------------------------------------------
# 合法帧
# ---------------------------------------------------------------------------
def test_speed_limit_frame_accepted() -> None:
    out, reason = parse_constraint(_frame())
    assert reason == "" and out is not None
    assert out["constraint_type"] == "speed_limit" and out["speed_limit_ms"] == 0.3
    assert out["sim_ts"] == 15.52 and out["step_id"] == 776
    assert out["calib_version"] == "cal-20261023-0001" and out["ttl_ms"] == 1000


def test_danger_zone_frame_accepted() -> None:
    out, reason = parse_constraint(_zone_frame())
    assert reason == "" and out is not None
    assert out["zone"] == {"x": 125.3, "y": 67.9, "radius_m": 3.0, "frame": "carla"}
    assert out["level"] == "stop"


def test_unknown_fields_dropped_not_forwarded() -> None:
    """additionalProperties=false 语义：未知字段（含指令类）不得透传给 safety_guard。"""
    out, reason = parse_constraint(_frame(linear_x=9.9, angular_z=9.9, cmd="stop"))
    assert reason == "" and out is not None
    assert "linear_x" not in out and "angular_z" not in out and "cmd" not in out


def test_optional_fields_absent_ok() -> None:
    body = json.loads(_frame())
    for key in ("calib_version", "reason"):
        body.pop(key, None)
    out, reason = parse_constraint(json.dumps(body).encode())
    assert reason == "" and out is not None
    assert "calib_version" not in out and "reason" not in out


# ---------------------------------------------------------------------------
# 非法帧（逐字段拒绝原因）
# ---------------------------------------------------------------------------
def test_bad_json_and_non_object() -> None:
    assert parse_constraint(b"not json")[1] == "bad_json"
    assert parse_constraint(b"[1,2]")[1] == "not_object"


def test_schema_version_mismatch() -> None:
    assert parse_constraint(_frame(schema_version="2.0.0"))[1] == "schema_version"


def test_invalid_ids() -> None:
    assert parse_constraint(_frame(sim_id=""))[1] == "sim_id"
    assert parse_constraint(_frame(sim_id="_bad"))[1] == "sim_id"
    assert parse_constraint(_frame(sim_id="a" * 65))[1] == "sim_id"
    assert parse_constraint(_frame(vehicle_id="bad id"))[1] == "vehicle_id"


def test_invalid_seq_and_clock() -> None:
    assert parse_constraint(_frame(seq=-1))[1] == "seq"
    assert parse_constraint(_frame(seq="x"))[1] == "seq"
    assert parse_constraint(_frame(sim_ts=-0.1))[1] == "sim_ts"
    assert parse_constraint(_frame(sim_ts=float("nan")))[1] == "sim_ts"
    assert parse_constraint(_frame(step_id=-1))[1] == "step_id"


def test_invalid_type_and_level() -> None:
    assert parse_constraint(_frame(constraint_type="brake"))[1] == "constraint_type"
    assert parse_constraint(_frame(level="critical"))[1] == "level"


def test_ttl_bounds() -> None:
    assert parse_constraint(_frame(ttl_ms=99))[1] == "ttl_ms"
    assert parse_constraint(_frame(ttl_ms=10001))[1] == "ttl_ms"
    assert parse_constraint(_frame(ttl_ms=100))[0] is not None
    assert parse_constraint(_frame(ttl_ms=10000))[0] is not None


def test_speed_limit_required_and_bounded() -> None:
    body = json.loads(_frame())
    body.pop("speed_limit_ms")
    assert parse_constraint(json.dumps(body).encode())[1] == "speed_limit_ms"
    assert parse_constraint(_frame(speed_limit_ms=-0.1))[1] == "speed_limit_ms"
    assert parse_constraint(_frame(speed_limit_ms=30.1))[1] == "speed_limit_ms"
    assert parse_constraint(_frame(speed_limit_ms=0.0))[0] is not None


def test_zone_required_and_validated() -> None:
    body = json.loads(_zone_frame())
    body.pop("zone")
    assert parse_constraint(json.dumps(body).encode())[1] == "zone"
    assert parse_constraint(_zone_frame(zone={"x": 1.0, "y": 2.0, "radius_m": -1.0}))[1] == "zone"
    assert parse_constraint(
        _zone_frame(zone={"x": 1.0, "y": 2.0, "radius_m": 1.0, "frame": "odom"}))[1] == "zone_frame"
    # frame 缺省按 carla（契约可选字段）
    out, reason = parse_constraint(_zone_frame(zone={"x": 1.0, "y": 2.0, "radius_m": 1.0}))
    assert reason == "" and out is not None and out["zone"]["frame"] == "carla"


def test_issued_at_required() -> None:
    body = json.loads(_frame())
    body.pop("issued_at")
    assert parse_constraint(json.dumps(body).encode())[1] == "issued_at"


# ---------------------------------------------------------------------------
# 输出与 Topic 契约
# ---------------------------------------------------------------------------
def test_topic_contract() -> None:
    assert CONSTRAINT_TOPIC_REGEX == r"^carla\..+\.vil_constraint$"
    assert SESSION_TOPIC_REGEX == r"^carla\..+\.edge_sensor$"
    assert VIRTUAL_CONSTRAINT_TOPIC == "/safety/virtual_constraint"


def test_sim_id_from_topic() -> None:
    assert sim_id_from_topic("carla.%s.vil_constraint" % SIM) == SIM
    assert sim_id_from_topic("carla.%s.edge_sensor" % SIM) == SIM
    assert sim_id_from_topic("hunter.%s.telemetry" % VID) == ""
    assert sim_id_from_topic("") == ""


def test_empty_and_active_payloads() -> None:
    assert json.loads(empty_constraint_payload()) == {"active": False}
    out, _ = parse_constraint(_frame())
    assert out is not None
    view = dict(out, active=True, received_at=100.0)
    decoded = json.loads(constraint_payload(view))
    assert decoded["active"] is True and decoded["speed_limit_ms"] == 0.3
