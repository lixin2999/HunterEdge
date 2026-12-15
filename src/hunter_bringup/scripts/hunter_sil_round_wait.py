#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hunter_sil_round_wait.py — 起栈前等「当轮」仿真主题出现（V0.2.13）。

背景
----
真 SIL 的 ``carla.{sim_id}.edge_sensor`` 是**每轮仿真新建的一次性主题**，broker 上会
长期堆积历史轮次。若车端栈比仿真先起，``sil_bridge`` 会在启动瞬间绑定「字典序最新」的
历史轮（2026-12-07 现场：绑到 2 分钟前已停写的旧轮 ``sim-…074044``，空等 100s 才被 5s
巡检换到当轮）。本脚本把这一步前移成一次**有界等待**：只查 broker 元数据，看到主题就
退出，由 ``hunter_sil_up.sh`` 接着起栈。

**只读元数据**：只调 ``list_topics``，不建会话、不读偏移、不消费——不会像宽正则 +
``earliest`` 那样把历史轮次回放一遍（那是 V0.2.7 之前的坑）。

出口
----
- ``0``：broker 上有匹配主题，且最新轮**未超龄**（或显式给了 ``--allow-stale``）。
  stdout 打印最新轮次与「sim_id 时间戳的年龄」。
- ``3``：超时仍没有可用当轮——一个主题都没有，或**只见到超龄旧轮**。
  V0.3.7 起，最新轮年龄超过 ``--max-age`` 默认**不算就绪、继续轮询**（2026-12-15 现场：
  仿真新轮还没创建时脚本已起，桥接绑到 7 天前的旧轮空转约 250s，⑥ 档 1 只能事后判「本轮白跑」
  ⇒ 改为起栈前就挡住）。确知旧轮还在写时才用 ``--allow-stale`` 放行（等价于脚本的
  ``--allow-stale-round``）。
- ``2``：环境不具备（缺 ``confluent_kafka`` / ``hunter_kafka`` / 凭据文件）。
  调用方应**降级跳过**本闸门——不能因为它把联调挡住。
"""
from __future__ import annotations

import argparse
import calendar
import re
import sys
import time

#: 与 sil_bridge_params.yaml 的 sensor_topic_regex 同口径
DEFAULT_REGEX = r"^carla\..+\.edge_sensor$"
#: sim_id 内嵌 14 位本地时间戳（字典序即时间序），例 sim-20261207081620-9c8f0e28
_SIM_TS_RE = re.compile(r"sim-(\d{14})")


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="等 broker 上出现 carla.{sim_id}.edge_sensor（只查元数据，不消费）")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="总等待时长（秒），超时退出码 3")
    parser.add_argument("--poll", type=float, default=5.0, help="巡检间隔（秒）")
    parser.add_argument("--max-age", type=float, default=900.0,
                        help="最新轮 sim_id 时间戳允许的最大年龄（秒），超出默认阻断（继续等到超时 rc=3）")
    parser.add_argument("--allow-stale", action="store_true",
                        help="超龄轮也放行（只告警返回 0）；缺省超龄不算就绪")
    parser.add_argument("--regex", default=DEFAULT_REGEX, help="主题名正则")
    parser.add_argument("--properties", default="",
                        help="kafka.properties（默认取 /etc/hunter/kafka/kafka.properties）")
    parser.add_argument("--bundle-dir", default="", help="证书目录（默认与 properties 同目录）")
    parser.add_argument("--meta-timeout", type=float, default=5.0,
                        help="单次 list_topics 超时（秒）")
    parser.add_argument("--quiet", action="store_true", help="只输出最终结论")
    return parser.parse_args(argv)


def _log(quiet: bool, msg: str) -> None:
    if not quiet:
        sys.stderr.write("[round] %s\n" % msg)
        sys.stderr.flush()


def _build_conf(args: argparse.Namespace):
    """复用 hunter_kafka 的凭据装配（单一可信源），产出 AdminClient 可用配置。"""
    from hunter_kafka.config import load_conf, strip_meta

    conf = load_conf(
        properties_path=args.properties or None,
        bundle_dir=args.bundle_dir or None,
        client_id="hunter-sil-round-wait",
        role="producer",          # 避开 consumer 专属键（group.id/auto.offset.reset 等）
    )
    conf = strip_meta(conf)
    # list_topics 是同步调用，socket.timeout 必须收在询问超时之内，否则 mTLS 挂起会拖满
    conf.setdefault("socket.timeout.ms", str(int(args.meta_timeout * 1000)))
    return conf


def _visible_topics(conf, timeout: float, pattern: re.Pattern):
    from confluent_kafka.admin import AdminClient

    md = AdminClient(conf).list_topics(timeout=timeout)
    return sorted(name for name in md.topics if pattern.match(name))


def _age_s(topic: str) -> float:
    """按主题名里的 sim_id 时间戳估算「这一轮创建于多久之前」（秒）；解析不出返回 -1。

    V0.3.8：sim_id 的 14 位时间戳是 **UTC**（实测 `sim-20261215024711-…` 对应车端本地
    10:47:11 / UTC+8；`sim-20261215021054-…` 对应本地 10:10:54），V0.3.7 按 ``time.mktime``
    当本机本地时解析 ⇒ 新轮被多算 8h（“创建于 28921s 前”），`--max-age 900` 把**当轮**也判成
    超龄旧轮、⓪ 永久阻断（2026-12-15 10:47 现场：仿真在跑新轮，车端却一直等）。
    这里两种解释各算一次、取更年轻者（clamp ≥ 0）：仿真端按 UTC 或按本机本地时生成都不误判。
    """
    match = _SIM_TS_RE.search(topic)
    if not match:
        return -1.0
    try:
        naive = time.strptime(match.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return -1.0
    now = time.time()
    ages = []
    try:
        ages.append(now - time.mktime(naive))     # 名字时间戳 = 本机本地时
    except (OverflowError, ValueError):
        pass
    try:
        ages.append(now - calendar.timegm(naive))  # 名字时间戳 = UTC（现场实际）
    except (OverflowError, ValueError):
        pass
    if not ages:
        return -1.0
    return max(0.0, min(ages))


def main(argv=None) -> int:
    args = _parse_args(argv)
    try:
        pattern = re.compile(args.regex)
    except re.error as exc:
        sys.stderr.write("[round] × --regex 非法：%s\n" % exc)
        return 2
    try:
        conf = _build_conf(args)
    except Exception as exc:            # noqa: BLE001  含 KafkaConfigError / ImportError
        sys.stderr.write("[round] ! 无法装配 Kafka 配置（%s: %s），跳过本轮次闸门\n"
                         % (type(exc).__name__, exc))
        return 2

    deadline = time.monotonic() + max(0.0, args.timeout)
    attempt = 0
    last_error = ""
    stale_warned = False
    seen_stale = ""                     # 最近一次只见到的超龄旧轮，超时文案要用
    while True:
        attempt += 1
        try:
            topics = _visible_topics(conf, args.meta_timeout, pattern)
        except Exception as exc:        # noqa: BLE001  查询失败不代表没有主题，继续等
            topics = []
            last_error = "%s: %s" % (type(exc).__name__, exc)
        if topics:
            newest = topics[-1]
            age = _age_s(newest)
            age_txt = "未知" if age < 0 else "%.0fs" % age
            stale = age >= 0 and args.max_age > 0 and age > args.max_age
            if not stale or args.allow_stale:
                sys.stdout.write("%s (创建于 %s 前，可见 %d 轮)\n" % (newest, age_txt, len(topics)))
                sys.stdout.flush()
                if stale:
                    sys.stderr.write(
                        "[round] ! 最新轮创建于 %.0fs 前，已超过 --max-age %.0fs："
                        "该轮可能已停写（仿真没在跑）。--allow-stale 放行：继续起栈会先绑到它，"
                        "等 5s 巡检自行换轮。\n" % (age, args.max_age))
                elif not args.quiet:
                    _log(args.quiet, "当轮主题已在 broker 上，可以起栈")
                return 0
            # V0.3.7：超龄旧轮默认不算就绪——继续轮询等新当轮出现，只提示一次
            seen_stale = "%s（创建于 %s 前，可见 %d 轮）" % (newest, age_txt, len(topics))
            if not stale_warned:
                stale_warned = True
                sys.stderr.write(
                    "[round] ! 最新轮 %s 创建于 %.0fs 前，已超过 --max-age %.0fs："
                    "该轮可能已停写（仿真没在跑），默认不当作当轮放行，继续等待新轮出现。\n"
                    "        确知旧轮还在写可用 --allow-stale（脚本：--allow-stale-round）放行。\n"
                    % (newest, age, args.max_age))

        if time.monotonic() >= deadline:
            detail = ("；最近一次查询失败：%s" % last_error) if last_error else ""
            if seen_stale:
                sys.stderr.write(
                    "[round] × 等 %.0fs 只见到超龄旧轮，未见当轮新主题%s\n"
                    "        最近可见：%s\n"
                    "        按序查：① 仿真端当轮实例是否已启动并在写（超龄旧轮=上一轮遗留，绑上它本轮白跑）；"
                    "② 车端主体对 carla.* 是否有 DESCRIBE/READ ACL；"
                    "③ kafka.properties 的 bootstrap.servers 是否指到同一个集群。\n"
                    "        应急（确知旧轮仍在写）：重跑本脚本加 --allow-stale-round。\n"
                    % (args.timeout, detail, seen_stale))
            else:
                sys.stderr.write(
                    "[round] × 等 %.0fs 仍无 carla.*.edge_sensor%s\n"
                    "        按序查：① 仿真端是否在做「真 SIL」且实例已启动；"
                    "② 车端主体对 carla.* 是否有 DESCRIBE/READ ACL（被拒时 metadata 不返回该主题）；"
                    "③ kafka.properties 的 bootstrap.servers 是否指到同一个集群。\n"
                    % (args.timeout, detail))
            return 3
        if seen_stale:
            _log(args.quiet, "第 %d 次巡检：只见超龄旧轮，继续等当轮，%.0fs 后再试（剩 %.0fs）"
                 % (attempt, args.poll, max(0.0, deadline - time.monotonic())))
        else:
            _log(args.quiet, "第 %d 次巡检：暂无主题，%.0fs 后再试（剩 %.0fs）"
                 % (attempt, args.poll, max(0.0, deadline - time.monotonic())))
        time.sleep(max(0.1, args.poll))


if __name__ == "__main__":
    raise SystemExit(main())
