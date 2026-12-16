#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIL 下行虚拟约束编解码（V0.1.0，契约 carla_vil_constraint.schema.json 1.0.0）。

本模块**不依赖 rclpy / confluent_kafka**，纯逻辑可单测。只解析「约束」
（虚拟限速上限 / 虚拟危险区），**严禁解析出控制指令**——最终仲裁在
safety_guard（唯一仲裁点），本 Agent 只做校验/过滤/透传。

字段口径与 HunterCore contracts/kafka/schemas/carla_vil_constraint.schema.json
逐条对齐（additionalProperties=false 语义：未知字段丢弃不透传）。
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, Optional, Tuple

#: 契约版本（不兼容变更升主版本；与 schema const 一致）。
SCHEMA_VERSION = "1.0.0"

#: 下行约束正则订阅（librdkafka：以 ^ 开头即正则匹配 Topic）。
CONSTRAINT_TOPIC_REGEX = r"^carla\..+\.vil_constraint$"

#: 会话信令复用 SIL 上行通道（boot/stop 绑定；只读 session 帧，不碰传感器）。
SESSION_TOPIC_REGEX = r"^carla\..+\.edge_sensor$"

#: 车端输出话题（std_msgs/String JSON；**不新增自定义 msg**，.ai-rules 约束）。
VIRTUAL_CONSTRAINT_TOPIC = "/safety/virtual_constraint"

CONSTRAINT_TYPES = ("speed_limit", "danger_zone")
LEVELS = ("info", "warn", "stop")

#: ttl_ms 契约边界（schema minimum/maximum）。
TTL_MIN_MS = 100
TTL_MAX_MS = 10000

#: speed_limit_ms 契约上限（schema maximum）。
SPEED_LIMIT_MAX_MS = 30.0

_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _valid_id(value: Any) -> bool:
    """sim_id/vehicle_id 契约：^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$。"""
    if not isinstance(value, str) or not value or len(value) > 64:
        return False
    if value[0] not in _ID_CHARS - {"_", "-"}:
        return False
    return all(ch in _ID_CHARS for ch in value)


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def parse_constraint(raw: bytes) -> Tuple[Optional[Dict[str, Any]], str]:
    """解析一帧下行约束；返回 (约束 dict, 拒绝原因)。合法时原因为空串。

    拒绝原因供限频告警与计数（非法帧不得静默吞掉，也不得中断消费）。
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, "bad_json"
    if not isinstance(data, dict):
        return None, "not_object"
    if data.get("schema_version") != SCHEMA_VERSION:
        return None, "schema_version"
    if not _valid_id(data.get("sim_id")):
        return None, "sim_id"
    if not _valid_id(data.get("vehicle_id")):
        return None, "vehicle_id"
    seq = data.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        return None, "seq"
    sim_ts = _finite_number(data.get("sim_ts"))
    if sim_ts is None or sim_ts < 0.0:
        return None, "sim_ts"
    step_id = data.get("step_id")
    if isinstance(step_id, bool) or not isinstance(step_id, int) or step_id < 0:
        return None, "step_id"
    ctype = data.get("constraint_type")
    if ctype not in CONSTRAINT_TYPES:
        return None, "constraint_type"
    level = data.get("level")
    if level not in LEVELS:
        return None, "level"
    issued_at = _finite_number(data.get("issued_at"))
    if issued_at is None:
        return None, "issued_at"
    ttl = data.get("ttl_ms")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not (TTL_MIN_MS <= ttl <= TTL_MAX_MS):
        return None, "ttl_ms"

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "sim_id": data["sim_id"],
        "vehicle_id": data["vehicle_id"],
        "seq": seq,
        "sim_ts": sim_ts,
        "step_id": step_id,
        "constraint_type": ctype,
        "level": level,
        "issued_at": issued_at,
        "ttl_ms": ttl,
    }
    calib = data.get("calib_version")
    if isinstance(calib, str) and len(calib) <= 128:
        out["calib_version"] = calib
    run_id = data.get("run_id")
    if isinstance(run_id, str) and len(run_id) <= 128:
        out["run_id"] = run_id
    reason = data.get("reason")
    if isinstance(reason, str) and len(reason) <= 256:
        out["reason"] = reason

    if ctype == "speed_limit":
        limit = _finite_number(data.get("speed_limit_ms"))
        if limit is None or not (0.0 <= limit <= SPEED_LIMIT_MAX_MS):
            return None, "speed_limit_ms"
        out["speed_limit_ms"] = limit
    else:  # danger_zone
        zone = data.get("zone")
        if not isinstance(zone, dict):
            return None, "zone"
        zx, zy, zr = (_finite_number(zone.get(k)) for k in ("x", "y", "radius_m"))
        if zx is None or zy is None or zr is None or zr < 0.0:
            return None, "zone"
        frame = zone.get("frame", "carla")
        if frame != "carla":
            return None, "zone_frame"
        # 坐标帧固定 carla（左手系原始值）：换算到 odom 由 safety_guard 按会话标定负责
        out["zone"] = {"x": zx, "y": zy, "radius_m": zr, "frame": "carla"}
    return out, ""


def empty_constraint_payload() -> str:
    """空约束（fail-open）：safety_guard 收到即解除虚拟约束。"""
    return json.dumps({"active": False}, separators=(",", ":"))


def sim_id_from_topic(topic: str) -> str:
    """从 carla.{sim_id}.vil_constraint / edge_sensor 反解 sim_id（非法返回空串）。"""
    parts = str(topic or "").split(".")
    if len(parts) == 3 and parts[0] == "carla" and parts[2] in ("vil_constraint", "edge_sensor"):
        return parts[1]
    return ""


def constraint_payload(view: Dict[str, Any]) -> str:
    """把 GuardState.view() 序列化为 /safety/virtual_constraint 的 String JSON。"""
    return json.dumps(view, separators=(",", ":"), ensure_ascii=False)


__all__ = [
    "SCHEMA_VERSION", "CONSTRAINT_TOPIC_REGEX", "SESSION_TOPIC_REGEX",
    "VIRTUAL_CONSTRAINT_TOPIC", "CONSTRAINT_TYPES", "LEVELS",
    "TTL_MIN_MS", "TTL_MAX_MS", "SPEED_LIMIT_MAX_MS",
    "parse_constraint", "empty_constraint_payload", "constraint_payload",
    "sim_id_from_topic",
]
