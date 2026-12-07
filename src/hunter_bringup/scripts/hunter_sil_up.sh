#!/usr/bin/env bash
# hunter_sil_up.sh — 真 SIL 联调编排（V0.2.13）
#
# 解决的现场问题（2026-12-07 三轮联调的收口）
# ---------------------------------------------------------------
# 仿真端 EdgeLink 的规则是：**会话建立后 EDGE_LINK_FIRST_CONTROL_TIMEOUT_S（默认 30s）
# 内必须收到车端至少一帧 /cmd_vel**，否则直接把实例判 failed 并停写 carla.*.edge_sensor，
# 车端随后整场丢会话（日志表现：SIL 会话结束 → 可见 N 轮但永远等不到新一轮 → 感知全线超时）。
#
# 而车端这条链路上有两个"人工时机"：
#   ① 桥接要等 5s 一轮的巡检收敛到**当轮** sim_id（先把仿真起起来，车端才可能一次命中）；
#   ② auto_mission 上电不自动巡航，必须有人调 /auto_mission/start_mapping_cruise。
# 两件事都要落在那个 30s 窗口里，手敲必然时常错过。本脚本把 ① 变成"等"，② 变成"自动"。
#
# 用法
# ----
#   bash hunter_sil_up.sh                 # 等当轮主题 → 起栈 → 会话建立后自动发起巡航 → 验证 /cmd_vel
#   bash hunter_sil_up.sh --no-arm        # 只起栈（想手动遥控建图时用）
#   bash hunter_sil_up.sh --no-verify     # 跳过 /cmd_vel 频率验证
#   bash hunter_sil_up.sh --no-wait-round # 跳过「等当轮主题」闸门（仿真侧确认已起时应急）
#   HUNTER_SIL_AUTO_ARM=0 bash hunter_sil_up.sh   # 等价 --no-arm
#
# 环境变量（缺省值可由 /etc/hunter/agent_env.sh 覆盖）
# ---------------------------------------------------------------
#   HUNTER_WS_PREFIX    colcon install 目录（默认 ~/HunterEdge/install）
#   HUNTER_ROS_SETUP    ROS2 setup.bash（默认 /opt/ros/humble/setup.bash）
#   HUNTER_SIL_LOG      launch 日志（默认 /tmp/hunter_sil_up.log）
#   HUNTER_SIL_BOOT_TIMEOUT  等「SIL 会话开始」的秒数（默认 300；仿真端还没起会一直等）
#   HUNTER_SIL_ROUND_TIMEOUT ⓪ 等当轮 carla.*.edge_sensor 出现的秒数（默认 300）
#   HUNTER_SIL_ROUND_MAX_AGE ⓪ 最新轮 sim_id 时间戳允许的最大年龄（默认 900s，超出只告警）
#   HUNTER_SIL_ARM_DELAY     会话建立后等多少秒再发起巡航（默认 2；留给 TF/odom 起来）
#   HUNTER_SIL_ARM_RETRIES   巡航服务重试次数（默认 15，每次间隔 2s）
#   HUNTER_SIL_AUTO_ARM      1=自动发起巡航（默认），0=不发起
#   HUNTER_SIL_EXTRA_ARGS    追加给 ros2 launch 的参数串（现场应急）
#
# ⚠ 纪律
#   · **先起仿真、确认当轮 carla.{sim_id}.edge_sensor 已创建，再跑本脚本**。
#     反过来会先绑定到 broker 上"字典序最新"的旧轮（V0.2.8 起会有「旧轮警示」WARN 点名）。
#   · 本脚本不新增任何 ROS 话题/服务/消息：只 tail 日志认锚点 + 调既有服务。
#   · 本文件必须 LF 行尾（Windows 新建需字节级确认，否则 Linux 报 exit 127）。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

LOG_FILE="${HUNTER_SIL_LOG:-/tmp/hunter_sil_up.log}"
BOOT_TIMEOUT="${HUNTER_SIL_BOOT_TIMEOUT:-300}"
ROUND_TIMEOUT="${HUNTER_SIL_ROUND_TIMEOUT:-300}"
ROUND_MAX_AGE="${HUNTER_SIL_ROUND_MAX_AGE:-900}"
ARM_DELAY="${HUNTER_SIL_ARM_DELAY:-2}"
ARM_RETRIES="${HUNTER_SIL_ARM_RETRIES:-15}"
do_arm="${HUNTER_SIL_AUTO_ARM:-1}"
do_verify=1
do_wait_round=1

while [ $# -gt 0 ]; do
  case "$1" in
    --no-arm)     do_arm=0; shift ;;
    --no-verify)  do_verify=0; shift ;;
    --no-wait-round) do_wait_round=0; shift ;;
    --log)        LOG_FILE="${2:?--log 需要路径}"; shift 2 ;;
    --boot-timeout) BOOT_TIMEOUT="${2:?--boot-timeout 需要秒数}"; shift 2 ;;
    --round-timeout) ROUND_TIMEOUT="${2:?--round-timeout 需要秒数}"; shift 2 ;;
    --arm-retries)  ARM_RETRIES="${2:?--arm-retries 需要次数}"; shift 2 ;;
    -h|--help)    sed -n '/^set -uo pipefail/q; p' "$0"; exit 0 ;;
    *) echo "[sil] 未知参数: $1（--help 看用法）" >&2; exit 1 ;;
  esac
done

log()  { echo "[sil] $*"; }
warn() { echo "[sil] ! $*" >&2; }
die()  { echo "[sil] × $1" >&2; exit "${2:-1}"; }

log "════════ HunterEdge 真 SIL 编排（先等当轮 → 起栈 → 自动巡航）════════"
[ "$do_arm" -eq 1 ] && log "  · 会话建立 ${ARM_DELAY}s 后自动调用 /auto_mission/start_mapping_cruise" \
                     || log "  · --no-arm：只起栈，不自动发起巡航"

# ---- 运行环境 ----
WS_PREFIX="${HUNTER_WS_PREFIX:-$HOME/HunterEdge/install}"
ROS_SETUP="${HUNTER_ROS_SETUP:-/opt/ros/humble/setup.bash}"
[ -f "$ROS_SETUP" ] || die "未找到 $ROS_SETUP（先装 ROS2 Humble，或用 HUNTER_ROS_SETUP 指定）"
[ -f "$WS_PREFIX/setup.bash" ] || die "未找到 $WS_PREFIX/setup.bash（先 colcon build，或用 HUNTER_WS_PREFIX 指定）"

# shellcheck disable=SC1090
set +u
source "$ROS_SETUP"
# shellcheck disable=SC1090
source "$WS_PREFIX/setup.bash"
set -u

if [ -n "${HUNTER_RMW_IMPLEMENTATION:-}" ]; then
  export RMW_IMPLEMENTATION="$HUNTER_RMW_IMPLEMENTATION"
  log "DDS：RMW_IMPLEMENTATION=$RMW_IMPLEMENTATION（来自 agent_env.sh）"
fi

: > "$LOG_FILE" || die "无法写日志 $LOG_FILE"
log "launch 日志：$LOG_FILE"

# ---- ⓪ 等当轮主题（先仿真、后车端）----
# 这一道闸门就是现场那次 100s 空等的根除：车端比仿真先起时，桥接只能先绑到 broker 上
# 字典序最新的**历史轮**，再等 5s 巡检自己换轮。先把「当轮主题已存在」等出来，起栈后
# 第一轮巡检就能命中。探针只查元数据（list_topics），不建会话、不读偏移、不消费。
if [ "$do_wait_round" -eq 1 ]; then
  PROBE="$SCRIPT_DIR/hunter_sil_round_wait.py"
  if [ ! -f "$PROBE" ]; then
    warn "⓪ 未找到 $PROBE，跳过当轮主题闸门（请确认 scripts 目录完整安装）"
  else
    log "⓪ 等当轮 carla.*.edge_sensor 出现（超时 ${ROUND_TIMEOUT}s；--no-wait-round 可跳过）"
    python3 "$PROBE" --timeout "$ROUND_TIMEOUT" --max-age "$ROUND_MAX_AGE"
    rc=$?
    case "$rc" in
      0) log "⓪ 当轮主题已就绪，继续起栈" ;;
      2) warn "⓪ 探针环境不具备（见上），跳过闸门直接起栈：此时可能先绑到旧轮" ;;
      3) die "⓪ 等不到当轮主题：仿真端还没起、或车端主体对 carla.* 无 DESCRIBE/READ ACL。先起仿真实例（确认它跑的是「真 SIL」），再重跑本脚本；应急可加 --no-wait-round" 3 ;;
      *) warn "⓪ 探针异常退出（rc=$rc），跳过闸门继续起栈" ;;
    esac
  fi
else
  log "⓪ --no-wait-round：跳过当轮主题闸门"
fi

# ---- ① 起栈（后台，日志进文件；本脚本负责编排与收尾）----
# shellcheck disable=SC2086
ros2 launch hunter_bringup hunter_sil.launch.py ${HUNTER_SIL_EXTRA_ARGS:-} \
  > "$LOG_FILE" 2>&1 &
LAUNCH_PID=$!

cleanup() {
  if kill -0 "$LAUNCH_PID" 2>/dev/null; then
    log "收尾：终止 ros2 launch（pid=$LAUNCH_PID）"
    kill -INT "$LAUNCH_PID" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 "$LAUNCH_PID" 2>/dev/null || break
      sleep 0.5
    done
    kill -0 "$LAUNCH_PID" 2>/dev/null && kill -TERM "$LAUNCH_PID" 2>/dev/null || true
  fi
}
trap 'cleanup; exit 130' INT TERM

sleep 3
kill -0 "$LAUNCH_PID" 2>/dev/null || { tail -n 40 "$LOG_FILE"; die "ros2 launch 启动即退出（上面是日志尾部）" ; }
log "① 栈已起（pid=$LAUNCH_PID），等待「SIL 会话开始」锚点（超时 ${BOOT_TIMEOUT}s）"
log "   提示：若一直等不到，说明仿真端还没建当轮主题；先起仿真再跑本脚本可一次命中"

# ---- ② 等会话锚点（桥接绑定当轮 sim_id 并收到 boot 帧）----
waited=0
old_round_warned=0
while [ "$waited" -lt "$BOOT_TIMEOUT" ]; do
  if grep -q "SIL 会话开始" "$LOG_FILE" 2>/dev/null; then
    break
  fi
  kill -0 "$LAUNCH_PID" 2>/dev/null || { tail -n 40 "$LOG_FILE"; die "等待会话期间 ros2 launch 退出"; }
  # 「旧轮警示」= 启动瞬间绑到了已停写的旧轮，点名给现场（V0.2.8）；只提醒一次
  if [ "$old_round_warned" -eq 0 ] && grep -q "SIL 旧轮警示" "$LOG_FILE" 2>/dev/null; then
    old_round_warned=1
    warn "桥接先绑到了旧轮（见日志「SIL 旧轮警示」）：巡检会自行收敛到当轮，继续等待"
  fi
  sleep 1
  waited=$((waited + 1))
done
if ! grep -q "SIL 会话开始" "$LOG_FILE" 2>/dev/null; then
  warn "已等 ${BOOT_TIMEOUT}s 仍无会话；日志尾部："
  tail -n 20 "$LOG_FILE"
  die "未建立 SIL 会话：确认仿真实例在做「真 SIL」且当轮 carla.{sim_id}.edge_sensor 已创建" 2
fi

SIM_LINE="$(grep -m1 "SIL 会话开始" "$LOG_FILE")"
log "② 会话已建立：${SIM_LINE#*SIL 会话开始：}"

# ---- ③ 自动发起巡航（把仿真端的 30s 首帧控制窗口从人工时机中解耦）----
if [ "$do_arm" -eq 1 ]; then
  log "   ${ARM_DELAY}s 后发起 mapping 巡航…"
  sleep "$ARM_DELAY"
  armed=0
  i=1
  while [ "$i" -le "$ARM_RETRIES" ]; do
    out="$(ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger 2>&1)"
    if printf '%s' "$out" | grep -q "success=True"; then
      armed=1
      log "③ 巡航已发起（第 ${i} 次尝试）"
      break
    fi
    warn "   巡航发起失败（第 ${i}/${ARM_RETRIES} 次）：$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)"
    sleep 2
    i=$((i + 1))
  done
  [ "$armed" -eq 1 ] || warn "巡航始终未发起：手动执行 ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger"
else
  log "③ --no-arm：跳过自动巡航"
fi

# ---- ④ 验收：/cmd_vel 是否真的有帧（仿真端首帧控制超时的直接判据）----
if [ "$do_verify" -eq 1 ]; then
  log "④ 验证 /cmd_vel 频率（4s 采样）…"
  hz_out="$(timeout 5 ros2 topic hz /cmd_vel 2>&1 || true)"
  if printf '%s' "$hz_out" | grep -q "average rate"; then
    log "   /cmd_vel 有帧：$(printf '%s' "$hz_out" | grep -m1 "average rate")"
  else
    warn "   /cmd_vel 4s 内没有帧 —— 仿真端会在 30s 后判 edge_control_unavailable，按下面三条查："
    warn "   a) ros2 topic echo /planning/behavior_state    # mode 是否为 AUTO"
    warn "   b) ros2 topic hz /chassis/state               # 是否新鲜（ESTOP 会卡住巡航）"
    warn "   c) ros2 topic hz /Odometry /perception/fused_objects  # 巡航门控第 3/4 条"
  fi
fi

log "════ 编排完成：栈由本脚本托管（日志见 $LOG_FILE，Ctrl+C 优雅退出）════"
log "后续手动命令："
log "  启动/重启巡航  ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger"
log "  停止巡航      ros2 service call /auto_mission/stop_mapping_cruise std_srvs/srv/Trigger"
log "  跟踪日志      tail -f $LOG_FILE"

wait "$LAUNCH_PID"
rc=$?
trap - INT TERM
log "ros2 launch 已退出（rc=$rc）"
exit "$rc"
