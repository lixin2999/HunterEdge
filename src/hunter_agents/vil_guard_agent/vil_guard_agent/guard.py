#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIL 虚拟约束守卫状态机（V0.1.0，纯逻辑可单测）。

安全语义（与契约 consumer-groups.yaml carla-vil-guard 对齐）：

1. **会话绑定**：按 SIL session boot/stop 帧绑定唯一 sim_id；未绑定/异实例的
   约束一律拒绝（正则订阅会收到所有仿真实例的帧）。
2. **vehicle_id 过滤**：非本车约束丢弃（多车共用 broker 的隔离手段）。
3. **latest-wins**：同 sim_id 内 seq 单调递增去重，旧 seq/重复 seq 丢弃。
4. **ttl 过期自动失效（fail-open）**：墙钟距最近接受帧超过 ttl_ms → 约束失效，
   由节点发布一次空约束；safety_guard 侧另有 virtual_constraint_timeout 兜底。
5. **只产生约束，不产生指令**：本状态机不输出任何速度/转向指令。

全部用**注入时钟**（now 参数）驱动，不 sleep，CI 可精确验证 ttl 边界。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional


class GuardState:
    """单会话虚拟约束状态（线程安全：Kafka 消费线程写、ROS 定时器线程读）。

    Args:
        vehicle_id: 本车 ID（非本车约束丢弃）。
        sim_id_filter: 非空 = 只接受该 sim_id 的会话（与 sil_bridge 同口径）。
    """

    def __init__(self, vehicle_id: str, sim_id_filter: str = "") -> None:
        self._lock = threading.RLock()
        self._vehicle_id = str(vehicle_id or "")
        self._sim_id_filter = str(sim_id_filter or "")
        self._sim_id = ""
        self._active = False
        self._constraint: Optional[Dict[str, Any]] = None
        self._last_seq = -1
        self._received_at: Optional[float] = None
        self._expired_notified = False
        # 诊断计数
        self._accepted = 0
        self._rejected_vehicle = 0
        self._rejected_session = 0
        self._rejected_seq = 0
        self._expired = 0
        self._session_switches = 0

    # ── 只读视图 ────────────────────────────────────────────────────────────

    @property
    def sim_id(self) -> str:
        with self._lock:
            return self._sim_id

    @property
    def bound(self) -> bool:
        """会话是否存续（boot 置真、stop 置假）。"""
        with self._lock:
            return self._active

    def constraint_active(self, now: Optional[float] = None) -> bool:
        """当前是否有未过期的有效约束。"""
        now = time.time() if now is None else now
        with self._lock:
            return self._constraint is not None and not self._is_expired_locked(now)

    def view(self, now: Optional[float] = None) -> Dict[str, Any]:
        """发布视图：active + 约束字段透传（含 sim_ts/step_id/calib_version 溯源）。

        无有效约束时返回 ``{"active": False}``（fail-open 空约束）。
        """
        now = time.time() if now is None else now
        with self._lock:
            if self._constraint is None or self._is_expired_locked(now):
                return {"active": False}
            out = dict(self._constraint)
            out["active"] = True
            out["received_at"] = self._received_at
            return out

    # ── 会话信令 ────────────────────────────────────────────────────────────

    def handle_boot(self, sim_id: str, now: Optional[float] = None) -> bool:
        """会话 boot：绑定 sim_id；异实例切换重置全部约束状态。

        返回是否接受（sim_id_filter 不匹配时拒绝）。同 sim_id 重复 boot 幂等。
        """
        now = time.time() if now is None else now
        sim_id = str(sim_id or "")
        if not sim_id:
            return False
        with self._lock:
            if self._sim_id_filter and sim_id != self._sim_id_filter:
                return False
            if self._active and sim_id != self._sim_id:
                self._reset_locked()
                self._session_switches += 1
            self._sim_id = sim_id
            self._active = True
            return True

    def handle_stop(self, sim_id: str) -> bool:
        """会话 stop：只对已绑定实例生效；返回是否触发了收尾（需发空约束）。"""
        with self._lock:
            if not self._active:
                return False
            if sim_id and self._sim_id and sim_id != self._sim_id:
                return False
            had_constraint = self._constraint is not None
            self._active = False
            self._constraint = None
            self._last_seq = -1
            self._received_at = None
            self._expired_notified = False
            return had_constraint

    def _reset_locked(self) -> None:
        """会话切换清空（调用方持锁）：旧约束不得泄漏到新实例。"""
        self._constraint = None
        self._last_seq = -1
        self._received_at = None
        self._expired_notified = False

    # ── 约束摄入 ────────────────────────────────────────────────────────────

    def ingest(self, constraint: Dict[str, Any], now: Optional[float] = None) -> bool:
        """摄入一帧已通过 codec 校验的约束；返回是否接受（latest-wins）。"""
        now = time.time() if now is None else now
        with self._lock:
            if constraint.get("vehicle_id") != self._vehicle_id:
                self._rejected_vehicle += 1
                return False
            if not self._active or constraint.get("sim_id") != self._sim_id:
                self._rejected_session += 1
                return False
            seq = int(constraint["seq"])
            if seq <= self._last_seq:
                self._rejected_seq += 1
                return False
            self._last_seq = seq
            self._constraint = dict(constraint)
            self._received_at = now
            self._expired_notified = False
            self._accepted += 1
            return True

    # ── ttl 看门狗 ──────────────────────────────────────────────────────────

    def _is_expired_locked(self, now: float) -> bool:
        if self._constraint is None or self._received_at is None:
            return False
        ttl_s = float(self._constraint.get("ttl_ms", 0)) / 1000.0
        return (now - self._received_at) > ttl_s

    def tick(self, now: Optional[float] = None) -> str:
        """周期判定，返回一次性动作：``expire``=刚过期需发空约束；否则空串。

        过期只通知一次（之后保持空约束语义，由 safety_guard 超时参数兜底）；
        新约束到达会重新武装（ingest 清 _expired_notified）。
        """
        now = time.time() if now is None else now
        with self._lock:
            if self._constraint is None or self._expired_notified:
                return ""
            if self._is_expired_locked(now):
                self._expired_notified = True
                self._expired += 1
                return "expire"
            return ""

    # ── 诊断 ────────────────────────────────────────────────────────────────

    def stats(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            age_ms = (
                round((now - self._received_at) * 1000.0, 1)
                if self._received_at is not None else None
            )
            return {
                "vehicle_id": self._vehicle_id,
                "sim_id": self._sim_id,
                "bound": self._active,
                "constraint_active": self.constraint_active(now),
                "last_seq": self._last_seq,
                "constraint_age_ms": age_ms,
                "accepted": self._accepted,
                "rejected_vehicle": self._rejected_vehicle,
                "rejected_session": self._rejected_session,
                "rejected_seq": self._rejected_seq,
                "expired": self._expired,
                "session_switches": self._session_switches,
            }


__all__ = ["GuardState"]
