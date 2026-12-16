# -*- coding: utf-8 -*-
"""V0.2.11 子进程元数据探针入口（由 ``sil_bridge_agent.run_meta_probe`` spawn）。

父进程把探针 conf 以 JSON 走 **stdin** 传入（凭据不进 argv），本进程自建
AdminClient 查一次 ``list_topics``，把主题列表以 JSON 写回 stdout 后退出。

为什么必须独立进程（2026-12-03 16:50 现场 py-spy 坐实）：桥接进程内的
``list_topics`` C 调用一旦挂起就**永不返回**（连 librdkafka 自身 timeout 都
不生效），V0.2.8 的线程硬截止每轮泄漏一条永久阻塞的 daemon 线程（30 分钟
约 230 条），V0.2.9 同进程重建句柄 / V0.2.10 借消费者句柄均结构性无效——
毒化限定在本进程（同配置新进程一次性探针 0.2s 成功）。子进程每轮全新
librdkafka/OpenSSL 状态；即使再挂死也随进程被父进程 kill 而消失，父进程
零线程、零句柄、零泄漏。

stdout 契约：成功 ``{"topics": [...]}``；失败 ``{"error": "..."}`` 且退出码 1。
librdkafka 的 CONFWARN/ERROR 日志走 stderr，不污染 stdout。
"""
from __future__ import annotations

import json
import sys


def main() -> int:
    conf = json.loads(sys.stdin.read() or "{}")
    timeout = float(conf.pop("__timeout__", 5.0))
    from confluent_kafka.admin import AdminClient
    md = AdminClient(conf).list_topics(timeout=timeout)
    sys.stdout.write(json.dumps({"topics": list(md.topics)}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001  任何失败都以 JSON 回报父进程
        sys.stdout.write(json.dumps({"error": "%s: %s" % (type(exc).__name__, exc)}))
        raise SystemExit(1)
