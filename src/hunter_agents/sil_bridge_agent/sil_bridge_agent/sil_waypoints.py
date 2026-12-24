#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""boot 帧 SIL 航点解析 / 校验 / YAML 渲染（V0.5.4）。

V0.5.4 起仿真端在会话 boot 帧 ``meta.waypoints`` 下发**沿 ego 实际出生车道链**
生成的航点（CARLA 原始系 ``{x, y, z, yaw}``，yaw 弧度）。本模块负责：

1. 严格解析：缺字段/非有限值直接过滤，超上限截断；
2. 校验对齐 ``sil_waypoints.example.yaml`` 契约：相邻间距 ≥2m（auto_mission
   会判 FAULT）、首点距 ego 出生位姿 >0.30m；
3. 翻到 ROS 系（复用 :mod:`sil_bridge_agent.codec` 唯一事实源）渲染成
   auto_mission 可热重载的 YAML，结构与 ``tools/gen_sil_waypoints.py`` 同源。

本模块不依赖 rclpy，可在无 ROS 环境直接单测（Windows CI）。
"""
from __future__ import annotations

import datetime
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .codec import carla_euler_to_ros, carla_position_to_ros

#: 相邻航点间距下限（米，sil_waypoints.example.yaml 约束② / auto_mission 契约）。
WAYPOINT_MIN_GAP_M = 2.0
#: 首航点距 ego 出生位姿最小距离（米，约束①，避免起步即到达）。
WAYPOINT_FIRST_CLEARANCE_M = 0.30
#: 航点数量上限（与 HunterSim boot meta.waypoints maxItems 对齐）。
WAYPOINT_MAX_COUNT = 32

#: 巡航段参数：与 autonomous_nav_params.yaml / sil_waypoints.example.yaml /
#: tools/gen_sil_waypoints.py 同源，改动必须同步（auto_mission 启动巡航时热重载
#: 的是本文件产出的整段）。
CRUISE_PARAMS: List[Tuple[str, Any]] = [
    # V0.2.19：0.1 m/s 实测在仿真端「指令到达但不执行」——桥接日志稳定输出
    #   `[巡航] 目标… v=0.10 w=0.05`、仿真面板也显示 `控制 线性 0.10 m/s`，但
    #   `自车状态 速度 0.00 m/s`、218.6s 仅位移 0.22m（≈0.001 m/s）。该值同时
    #   低于验收口径，故回调到可执行区间。cruise_min_speed / cruise_turn_speed
    #   一并显式写入，否则落 C++ 默认（0.2 / 0.4），转弯段会被压到验收线以下。
    # V0.5.5：真 SIL「车辆不停左右转向、无法沿车道直行」全量修复——原
    #   max_speed=1.2 / turn_speed=0.8 / kp_yaw=1.2 / max_yaw_rate=0.5 /
    #   R_min=1.9 使 w 指令恒饱和到满舵（仿真物理极限横摆率仅 v·tan(0.7)/2.9
    #   ≈0.29·v，最小转弯半径≈3.44m），纯 P 在 20m 远航点下持续过调形成
    #   极限环蛇行。保守化并增航向 D 项阻尼，先保证能沿车道直行。
    ("cruise_max_speed", 1.0),      # m/s，SIL 直行速度上限（须可执行且达验收口径）
    ("cruise_min_speed", 0.3),      # m/s，接近航点减速下限（必须 < cruise_max_speed）
    ("cruise_turn_speed", 0.6),     # m/s，航向偏差 > cruise_yaw_slow_deg 时限速
    ("cruise_reach_dist", 0.6),     # m，到达判定距离（≥ 阿克曼停车精度）
    ("cruise_brake_dist", 2.0),     # m，开始线性减速的距离
    ("cruise_kp_yaw", 0.6),         # 航向 P 增益（原 1.2，远航点下过调）
    ("cruise_kd_yaw", 0.4),         # 航向 D 增益（V0.5.5：阻尼振荡，抑制蛇行）
    ("cruise_max_yaw_rate", 0.35),  # 最大角速度（rad/s，原 0.5）
    ("cruise_yaw_slow_deg", 25.0),  # 航向偏差超过此角度降速（度，原 45）
    ("cruise_min_turn_radius", 4.0),  # 最小转弯半径（m，须 ≥ 仿真物理极限 3.44m）
    ("cruise_standoff_m", 1.5),
    ("cruise_curb_margin_m", 1.0),
    ("waypoint_xytol", 0.5),
    ("waypoint_ytol", 0.5),
    ("waypoint_yaw_deg_tol", 15.0),
    ("waypoint_timeout_s", 180.0),
    ("cruise_pause_speed_eps", 0.05),
    ("cruise_pause_stall_s", 8.0),
    ("cruise_pause_reset_dist_m", 3.0),
    ("cruise_heartbeat_s", 2.0),
]


def _finite(value: Any) -> Optional[float]:
    """安全转有限 float（None/非法/NaN/Inf 返回 None）。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def parse_boot_waypoints(meta: Any) -> List[Dict[str, float]]:
    """从 boot 帧 ``meta`` 解析航点（CARLA 原始系）；非法项丢弃、超限截断。"""
    if not isinstance(meta, dict):
        return []
    raw = meta.get("waypoints")
    if not isinstance(raw, (list, tuple)):
        return []
    points: List[Dict[str, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        x = _finite(item.get("x"))
        y = _finite(item.get("y"))
        yaw = _finite(item.get("yaw"))
        z_raw = item.get("z", 0.0)
        z = 0.0 if z_raw is None else _finite(z_raw)
        if x is None or y is None or yaw is None or z is None:
            continue
        points.append({"x": x, "y": y, "z": z, "yaw": yaw})
        if len(points) >= WAYPOINT_MAX_COUNT:
            break
    return points


def boot_ego_ros_xy(meta: Any) -> Optional[Tuple[float, float]]:
    """从 boot ``meta.initial_pose`` 取 ego 初始位姿的 ROS 平面坐标（缺失 None）。"""
    if not isinstance(meta, dict):
        return None
    pose = meta.get("initial_pose")
    if not isinstance(pose, dict):
        return None
    inner = pose.get("pose")
    if not isinstance(inner, dict):
        return None
    x = _finite(inner.get("x"))
    y = _finite(inner.get("y"))
    if x is None or y is None:
        return None
    rx, ry, _ = carla_position_to_ros(x, y, 0.0)
    return (rx, ry)


def validate_boot_waypoints(
    waypoints: Sequence[Dict[str, float]],
    ego_ros_xy: Optional[Tuple[float, float]] = None,
) -> Tuple[bool, str]:
    """校验 boot 航点；Y 反射不改变水平距离，故间距可直接在 CARLA 系判定。"""
    if not waypoints:
        return False, "无航点"
    if len(waypoints) > WAYPOINT_MAX_COUNT:
        return False, "航点数 %d 超上限 %d" % (len(waypoints), WAYPOINT_MAX_COUNT)
    for index in range(1, len(waypoints)):
        prev = waypoints[index - 1]
        cur = waypoints[index]
        gap = math.hypot(cur["x"] - prev["x"], cur["y"] - prev["y"])
        if gap < WAYPOINT_MIN_GAP_M:
            return False, (
                "相邻航点 #%d→#%d 间距 %.2fm < %.2fm（auto_mission 会判 FAULT）"
                % (index, index + 1, gap, WAYPOINT_MIN_GAP_M)
            )
    if ego_ros_xy is not None:
        first = waypoints[0]
        fx, fy, _ = carla_position_to_ros(first["x"], first["y"], first["z"])
        clearance = math.hypot(fx - ego_ros_xy[0], fy - ego_ros_xy[1])
        if clearance <= WAYPOINT_FIRST_CLEARANCE_M:
            return False, "首航点距 ego 出生位姿 %.2fm ≤ %.2fm" % (
                clearance,
                WAYPOINT_FIRST_CLEARANCE_M,
            )
    return True, "ok"


def _no_neg_zero(value: float) -> float:
    """消除 -0.0（`-float(0.0)` 经 `%.4f` 会输出 "-0.0000"，auto_mission YAML 观感不净）。"""
    return 0.0 if value == 0.0 else value


def render_waypoint_yaml(
    waypoints: Sequence[Dict[str, float]],
    map_id: str,
    stamp: Optional[str] = None,
) -> str:
    """按 auto_mission ROS 参数契约渲染航点 YAML（boot 下发版，ROS 系坐标）。"""
    stamp = stamp or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    map_name = map_id or "unknown"
    lines = [
        "# sil_waypoints_%s.yaml — 由 sil_bridge boot 帧下发（V0.5.4，勿手改坐标）" % map_name,
        "# 生成时间：%s | 地图：%s | 航点数：%d | 来源：仿真端沿 ego 出生车道链"
        % (stamp, map_name, len(waypoints)),
        "# 坐标系：ROS 侧（CARLA Y 反射：x_ros=x, y_ros=-y, yaw_ros=-yaw_carla），",
        "#         与 sil_bridge 发布的 /Odometry 真值同源，auto_mission 直接消费。",
        "# 装载：sil_bridge boot 写入活动文件 → start_mapping_cruise 热重载。",
        "auto_mission_node:",
        "  ros__parameters:",
    ]
    for key, value in CRUISE_PARAMS:
        lines.append("    %s: %s" % (key, value))
    lines.append("    waypoints:")
    for idx, point in enumerate(waypoints, start=1):
        rx, ry, _ = carla_position_to_ros(point["x"], point["y"], point.get("z", 0.0))
        yaw_rad = carla_euler_to_ros(0.0, 0.0, point["yaw"])[2]
        rx = _no_neg_zero(rx)
        ry = _no_neg_zero(ry)
        yaw_rad = _no_neg_zero(yaw_rad)
        lines.append('      - "%.2f,%.2f,%.4f,检查点%d"' % (rx, ry, yaw_rad, idx))
    return "\n".join(lines) + "\n"
