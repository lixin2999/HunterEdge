# -*- coding: utf-8 -*-
"""hunter_sil_round_wait.py 单测（V0.3.8）：sim_id 时间戳时区解析。

2026-12-15 10:47 现场：仿真端新轮 `sim-20261215024711`（UTC 02:47:11 ↔ 车端本地 10:47:11）
被 V0.3.7 的 `_age_s`（`time.mktime` 按本地时解析）算成 8h 前，`--max-age 900` 当成轮为
超龄旧轮、⓪ 永久阻断。本测按「UTC 生成」与「本地时生成」两种仿真端写法各验一次，
两种都必须判为新鲜（不依赖测试机自身时区）。
"""
from __future__ import annotations

import importlib.util
import os
import time

_SCRIPT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "..", "scripts", "hunter_sil_round_wait.py"))
_spec = importlib.util.spec_from_file_location("hunter_sil_round_wait", _SCRIPT)
rw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rw)


def _topic_from_strftime(fmt: str, ts: float) -> str:
    return "carla.sim-%s-deadbeef.edge_sensor" % time.strftime("%Y%m%d%H%M%S", fmt(ts))


def test_age_utc_generated_round_is_fresh() -> None:
    """仿真端用 UTC 写 sim_id（现场实际）→ 必须判为刚创建。"""
    topic = _topic_from_strftime(time.gmtime, time.time())
    age = rw._age_s(topic)
    assert 0.0 <= age < 5.0, age


def test_age_local_generated_round_is_fresh() -> None:
    """仿真端若用本机本地时写 sim_id → 同样必须判为刚创建。"""
    topic = _topic_from_strftime(time.localtime, time.time())
    age = rw._age_s(topic)
    assert 0.0 <= age < 5.0, age


def test_age_week_old_round_is_stale() -> None:
    topic = _topic_from_strftime(time.gmtime, time.time() - 7 * 86400)
    age = rw._age_s(topic)
    assert age > 900.0, age


def test_age_unparseable_topic_is_unknown() -> None:
    assert rw._age_s("carla.sim-not-a-timestamp.edge_sensor") == -1.0
    assert rw._age_s("carla.sim-20261399999999-x.edge_sensor") == -1.0


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("PASS %s" % name)
    print("ROUND_WAIT_OK: %d tests" % len(tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
