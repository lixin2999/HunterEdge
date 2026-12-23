# -*- coding: utf-8 -*-
"""V0.5.4 boot 帧 SIL 航点解析/校验/YAML 渲染纯逻辑单测。

覆盖：
* ``parse_boot_waypoints``：非法/非有限项过滤、超上限（32）截断；
* ``validate_boot_waypoints``：相邻 ≥2m、首点距 ego >0.30m 的契约校验；
* ``boot_ego_ros_xy``：initial_pose CARLA→ROS 翻系；
* ``render_waypoint_yaml``：ROS 系坐标翻转、结构/参数与 gen_sil_waypoints 同源。
"""
from __future__ import annotations

import importlib.util
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sil_bridge_agent.sil_waypoints import (                # noqa: E402
    CRUISE_PARAMS,
    WAYPOINT_MAX_COUNT,
    boot_ego_ros_xy,
    parse_boot_waypoints,
    render_waypoint_yaml,
    validate_boot_waypoints,
)

_TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "tools", "gen_sil_waypoints.py")
_spec = importlib.util.spec_from_file_location("gen_sil_waypoints_v054", _TOOLS)
gwp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gwp)


def _meta(*points, initial_pose=None) -> dict:
    meta = {"waypoints": list(points)}
    if initial_pose is not None:
        meta["initial_pose"] = {"pose": initial_pose}
    return meta


def _pt(x, y, yaw=0.0, z=0.3) -> dict:
    return {"x": x, "y": y, "z": z, "yaw": yaw}


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def test_parse_filters_invalid_and_truncates() -> None:
    assert parse_boot_waypoints({}) == []
    assert parse_boot_waypoints({"waypoints": "bad"}) == []
    raw = _meta(
        _pt(1.0, 2.0),
        "not-a-dict",
        {"x": float("nan"), "y": 1.0, "yaw": 0.0},
        {"x": 1.0, "y": 2.0},                       # 缺 yaw
        {"x": 3.0, "y": 4.0, "yaw": 0.5},           # z 缺省补 0
    )
    points = parse_boot_waypoints(raw)
    assert points == [
        {"x": 1.0, "y": 2.0, "z": 0.3, "yaw": 0.0},
        {"x": 3.0, "y": 4.0, "z": 0.0, "yaw": 0.5},
    ]
    many = _meta(*[_pt(float(i * 10), 0.0) for i in range(WAYPOINT_MAX_COUNT + 8)])
    assert len(parse_boot_waypoints(many)) == WAYPOINT_MAX_COUNT


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def test_validate_rejects_close_neighbors() -> None:
    ok, reason = validate_boot_waypoints([_pt(0.0, 0.0), _pt(1.0, 0.0)])
    assert ok is False
    assert "间距" in reason


def test_validate_rejects_first_point_on_ego() -> None:
    # ego ROS=(503.56,-41.73)，首点距 ego 0.1m ≤ 0.30m
    ok, reason = validate_boot_waypoints(
        [_pt(503.66, 41.73), _pt(523.66, 41.73)],
        ego_ros_xy=(503.56, -41.73),
    )
    assert ok is False
    assert "首航点" in reason


def test_validate_accepts_lane_chain() -> None:
    points = [_pt(523.56, 41.73, -0.7854), _pt(543.56, 41.73, 0.0)]
    ok, _reason = validate_boot_waypoints(points, ego_ros_xy=(503.56, -41.73))
    assert ok is True
    assert validate_boot_waypoints([])[0] is False


# ---------------------------------------------------------------------------
# initial_pose 翻系
# ---------------------------------------------------------------------------
def test_boot_ego_ros_xy_flips_y() -> None:
    meta = _meta(initial_pose={"x": 503.56, "y": 41.73, "z": 0.3, "yaw": 0.0})
    assert boot_ego_ros_xy(meta) == (503.56, -41.73)
    assert boot_ego_ros_xy({}) is None
    assert boot_ego_ros_xy({"initial_pose": {"pose": {"x": float("inf")}}}) is None


# ---------------------------------------------------------------------------
# YAML 渲染
# ---------------------------------------------------------------------------
def test_render_yaml_structure_and_ros_flip() -> None:
    text = render_waypoint_yaml(
        [_pt(523.56, 41.73, -0.7854), _pt(543.56, 41.73, 0.0)],
        "Town06",
        stamp="2026-12-18 00:00:00",
    )
    assert "auto_mission_node:" in text and "ros__parameters:" in text
    assert "地图：Town06" in text
    assert '"523.56,-41.73,0.7854,检查点1"' in text
    assert '"543.56,-41.73,0.0000,检查点2"' in text
    for key, _ in CRUISE_PARAMS:
        assert "%s:" % key in text


def test_cruise_params_single_source_with_generator() -> None:
    """boot 下发渲染与 gen_sil_waypoints.py 产出的巡航参数逐项一致。"""
    assert gwp.CRUISE_PARAMS == CRUISE_PARAMS
