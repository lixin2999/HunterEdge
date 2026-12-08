#!/usr/bin/env bash
# hunter_sil_up.sh — 真 SIL 联调编排（V0.3.0）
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
#   bash hunter_sil_up.sh --no-clean      # 不清上一轮残留的 sil_bridge（默认会清）
#   HUNTER_SIL_AUTO_ARM=0 bash hunter_sil_up.sh   # 等价 --no-arm
#
#   每轮末尾有两道「速度对账」闸门（V0.2.20）：③a 回显节点自报的直行速度上限，
#   ⑤ 把车端活动 yaml 的 cruise_max_speed 与仓库模板对照，不一致时直接打印可执行的
#   sudo sed 修复命令。目的：不再出现「改了生成器但车端仍是旧值」而白跑一整轮。
#   V0.2.21 再加一道 ⑤b：文件对了但节点还在用旧值时，自动重发一次 start_mapping_cruise
#   触发参数热重载（热重载现在会一并读回 cruise_*），追不上才判定为可执行体未更新。
#   V0.3.0 再加一道 ⑥：日志里出现「AUTO → ESTOP（/chassis/state 断流」就直接点名
#   SIL 链路 ego_state 断流（车端无责），不必等跑完 218s 才发现白跑。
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
#   HUNTER_SIL_ARM_RETRIES   巡航服务重试次数（默认 15，每次间隔 2s；检测到 auto_mission
#                            崩溃则立即停手并摘日志，不再白耗剩余轮次）
#   HUNTER_SIL_AUTO_ARM      1=自动发起巡航（默认），0=不发起
#   HUNTER_SIL_EXTRA_ARGS    追加给 ros2 launch 的参数串（现场应急）
#   HUNTER_SIL_WAYPOINTS     ⑤ 自检读取的活动 yaml（默认 /etc/hunter/sil_waypoints.yaml）
#
# ⚠ 纪律
#   · **先起仿真、确认当轮 carla.{sim_id}.edge_sensor 已创建，再跑本脚本**。
#     反过来会先绑定到 broker 上"字典序最新"的旧轮（V0.2.8 起会有「旧轮警示」WARN 点名）。
#   · **同一时刻只允许一个 sil_bridge**（V0.2.14）：carla.*.edge_sensor 只有 1 个分区，
#     同 group 的第二个消费者会把分区独吞、后者永久静默空转。本脚本起栈前会清上一轮残留，
#     并以 EXIT trap 收尾，失败退出也不再留孤儿进程。
#   · **③ 巡航服务调用带 10s 超时**（V0.2.15）：服务端不响应时 `ros2 service call` 会
#     永久阻塞，脚本既不打印 ③ 也不做 ④ 验收（现场看着像卡死），且往往与 /cmd_vel
#     断流同时出现（同一个阻塞的 auto_mission 主循环）。
#   · **退出时要连桥接子进程一起收**（V0.2.16）：`ros2 launch` 先退、sil_bridge 子进程
#     后活是常态（现场 18:1x 那轮：父 21120 已死、子 21125 仍在消费分区），下一轮 ⓪a
#     每次都得再清一个孤儿。cleanup 现在对桥接做兜底清扫（systemd 单元在跑时不碰）。
#   · **cruise_* 是「生成时烧进 yaml」的字面值**（V0.2.20）：改 gen_sil_waypoints.py /
#     sil_waypoints.example.yaml 只影响**下次生成**，车端 /etc/hunter/sil_waypoints.d/ 与
#     活动文件不会自动更新。③a 与 ⑤ 就是为这条纪律设的对账闸门（2026-12-08 现场：
#     生成器已改 1.2、车端仍 0.1，日志稳定刷 v=0.10，整轮位移 0.22m）。
#   · **参数生效点差一轮**（V0.2.21）：auto_mission 在 init 就从参数服务读 cruise_*，
#     而活动文件要到 sil_bridge 收到 boot 帧（带 map_id）后才被覆盖——init 永远早于覆盖，
#     所以节点初值必然是「上一轮的值」；旧版 reloadWaypointsFromFile() 又只解析 waypoints、
#     从不重读 cruise_*，于是改文件怎么重启都对不上。V0.2.21 让热重载一并读回 cruise_*，
#     「改文件 → 重发 start_mapping_cruise」即可生效；⑤b 对不上时会自动帮你重发一次。
#   · **车不动先看 ⑥、别先怀疑参数**（V0.3.0）：2026-12-08 现场车 78% 的时间被掐死，
#     根因是 /chassis/state（sil_bridge 从 Kafka ego_state 流发布）出现秒级空洞 →
#     decision_making 判 chassis_stale（age > chassis_timeout）→ ESTOP → auto_mission
#     的 mapping_paused_ 置位 → 巡航发零速。ESTOP 段 571s+1034s=1605s，与 532 次
#     「[巡航] 已暂停」×3s 节流完全吻合。⑥ 一旦命中就直接点名，车端无责。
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
# ⑤ 自检读的活动文件：sil_bridge boot 会按 map_id 从 sil_waypoints.d/ 覆盖到它
WAYPOINTS_ACTIVE="${HUNTER_SIL_WAYPOINTS:-/etc/hunter/sil_waypoints.yaml}"
do_arm="${HUNTER_SIL_AUTO_ARM:-1}"
do_verify=1
do_wait_round=1
do_clean=1

while [ $# -gt 0 ]; do
  case "$1" in
    --no-arm)     do_arm=0; shift ;;
    --no-verify)  do_verify=0; shift ;;
    --no-wait-round) do_wait_round=0; shift ;;
    --no-clean)   do_clean=0; shift ;;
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

# 从 yaml 取一个标量键的值（去行内注释与首尾空白；未找到则输出空）
yaml_num() {
  [ -f "$1" ] || return 0
  sed -n -E "s/^[[:space:]]*$2:[[:space:]]*([^#[:space:]]+).*/\1/p" "$1" | head -n 1 || true
}

# 数值相等（容差 1e-6）：1.2 与 1.20 视为一致，0.1 与 1.2 视为不一致
num_eq() {
  awk -v a="$1" -v b="$2" 'BEGIN{d=a-b; if(d<0)d=-d; exit !(d<1e-6)}'
}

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
# ---- ⓪a 单实例闸门（同组同分区只允许一个桥接）----
# 现场根因（2026-12-07 第四轮）：上一轮失败的栈没被收尾，残留 sil_bridge 与本脚本起的那个
# 同属 group「hunter-sil-bridge-<vehicle>」；carla.*.edge_sensor 只有 1 个分区 ⇒ 残留进程独占
# 分区，本次桥接永久静默空转 ⇒ ② 等满 300s 仍无「SIL 会话开始」（桥接自身也会打「SIL 自检」
# 点名「同 group 下的第二个消费者会把分区独吞」）。故起栈前先清残留，失败退出也由 trap 收尾。
# 进程名有两处：可执行文件是 sil_bridge_node（setup.py 装到 lib/），ROS 节点名是
# sil_bridge_agent（launch 追加 -r __node:=…），systemd 单元 sil-bridge.service 跑的是前者。
# 两个都匹配，避免只按一个名字漏杀（漏一个就等于没清）。
SIL_PAT='hunter_sil\.launch\.py|sil_bridge_node|sil_bridge_agent'
# 只认桥接、不含 ros2 launch：cleanup 兜底清扫用它，否则会把正在收尾的 launch 也算进来。
BRIDGE_PAT='sil_bridge_node|sil_bridge_agent'
sil_procs() { pgrep -af "$SIL_PAT" 2>/dev/null || true; }
bridge_procs() { pgrep -af "$BRIDGE_PAT" 2>/dev/null || true; }
if [ "$do_clean" -eq 1 ]; then
  # systemd 常驻与手工 launch 只能留一个：单元是 Restart=on-failure + RestartSec=5，
  # 被杀后 5s 自己回来接着抢分区，所以必须先让单元停下（需要 root），而不是靠 pkill 硬抗。
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet sil-bridge 2>/dev/null; then
    warn "⓪ systemd 单元 sil-bridge 在跑（会与手工 launch 抢同一分区；该单元被杀 5s 后自愈重启）"
    systemctl stop sil-bridge 2>/dev/null || true
    sleep 1
    if systemctl is-active --quiet sil-bridge 2>/dev/null; then
      die "⓪ sil-bridge.service 仍在运行且需要 root：sudo systemctl stop sil-bridge 后再跑（或加 --no-clean 自行处理）" 4
    fi
    log "⓪ sil-bridge.service 已停"
  fi
  stale="$(sil_procs)"
  if [ -n "$stale" ]; then
    warn "⓪ 检测到上一轮残留（同组同分区会互相抢占，必须只留一个）："
    printf '%s\n' "$stale" | sed 's/^/        /' >&2
    # 桥接优先 SIGINT：单元与节点的停止语义都是「SIGINT → 补零速帧 + flush」，
    # SIGTERM 会让 Python 直接死、零速补帧丢失（仿真自车保持末速继续滑）。
    log "⓪ 停止残留：ros2 launch → SIGINT，桥接 → SIGINT（补零速），未退再 SIGTERM/SIGKILL"
    pkill -INT -f 'hunter_sil\.launch\.py' 2>/dev/null || true
    pkill -INT -f 'sil_bridge_node|sil_bridge_agent' 2>/dev/null || true
    sleep 5
    pkill -TERM -f 'sil_bridge_node|sil_bridge_agent' 2>/dev/null || true
    for _ in $(seq 1 10); do
      [ -z "$(sil_procs)" ] && break
      sleep 0.5
    done
    if [ -n "$(sil_procs)" ]; then
      pkill -KILL -f 'sil_bridge_node|sil_bridge_agent' 2>/dev/null || true
      pkill -KILL -f 'hunter_sil\.launch\.py' 2>/dev/null || true
      sleep 1
    fi
    if [ -n "$(sil_procs)" ]; then
      printf '%s\n' "$(sil_procs)" | sed 's/^/        /' >&2
      die "⓪ 仍有 sil_bridge 残留（上面 PID）：root 起的进程需 sudo kill 后再跑" 4
    fi
    log "⓪ 残留已清理，继续"
  fi
elif [ -n "$(sil_procs)" ]; then
  warn "⓪ --no-clean：检测到既有 sil_bridge（同组同分区会互相抢占，本轮很可能等不到会话）"
fi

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
  # V0.2.16：`ros2 launch` 先退、sil_bridge 子进程后活是常态，于是下一轮 ⓪a 每次都得再清
  #   一个孤儿（残留 = 同组第二个消费者，会把单分区独吞）。这里兜底清扫；桥接仍按 SIGINT
  #   优先（补零速帧），systemd 单元在跑时不能碰（那可能是它的桥接）。
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet sil-bridge 2>/dev/null; then
    return 0
  fi
  if [ -z "$(bridge_procs)" ]; then
    return 0
  fi
  log "收尾：清理遗留 sil_bridge 子进程"
  pkill -INT -f "$BRIDGE_PAT" 2>/dev/null || true
  for _ in $(seq 1 10); do
    [ -z "$(bridge_procs)" ] && break
    sleep 0.5
  done
  if [ -n "$(bridge_procs)" ]; then
    pkill -KILL -f "$BRIDGE_PAT" 2>/dev/null || true
  fi
}
# V0.2.14：失败退出（die）也必须收尾——旧版 ② 超时直接 exit，把 ros2 launch 与其
# sil_bridge 留成孤儿，下一轮必然被它抢占分区（就是上面 ⓪a 那段根因）。
trap cleanup EXIT
trap 'exit 130' INT TERM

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
  if [ -n "$(sil_procs)" ]; then
    warn "当前 sil_bridge 进程（多于 1 个即同组抢分区，本次必然空转）："
    sil_procs | sed 's/^/        /' >&2
  fi
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet sil-bridge 2>/dev/null; then
    warn "另有 systemd 单元 sil-bridge 在跑：sudo systemctl stop sil-bridge 后重跑"
  fi
  die "未建立 SIL 会话：① 仿真实例在做「真 SIL」且当轮 carla.{sim_id}.edge_sensor 已创建；② pgrep -af sil_bridge 只应有一个" 2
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
    # ⚠ V0.2.15：服务调用必须带超时。2026-12-07 两次现场编排都停在
    #   「2s 后发起 mapping 巡航…」之后毫无输出——`ros2 service call` 在服务端不响应时
    #   **永久阻塞**，脚本既不打印 ③ 也不做 ④ 验收，现场看着就像卡死（与 /cmd_vel 断流
    #   同时出现，因为两者指向同一个阻塞的 auto_mission 主循环）。
    out="$(timeout 10 ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger 2>&1)"
    svc_rc=$?
    if [ "$svc_rc" -eq 124 ]; then
      # V0.2.17：先判节点死活，再谈“主循环卡住”。2026-12-08 现场：auto_mission_node 在
      #   start_mapping_cruise 的热重载里崩掉（std::out_of_range），服务随进程一起消失，
      #   之后每次 `ros2 service call` 都在 wait_for_service 里空等满 10s，15 次共耗 180s——
      #   远超仿真端 30s 判死窗口，等于把整轮仿真耗光才报“巡航始终未发起”。
      died_line="$(grep -E 'process has died' "$LOG_FILE" 2>/dev/null | tail -n 1 || true)"
      case "$died_line" in
        *auto_mission*)
          warn "   auto_mission_node 已崩溃，重试无意义（日志摘录）："
          grep -n -E 'auto_mission|terminate|what\(\)' "$LOG_FILE" 2>/dev/null |
            tail -n 12 | sed 's/^/        /' >&2 || true
          die "auto_mission_node 起栈后崩溃：先修上面 terminate/what() 指出的异常，再重跑本脚本" 4
          ;;
      esac
      warn "   巡航服务 10s 无响应（第 ${i}/${ARM_RETRIES} 次）：auto_mission 主循环可能已卡住"
      warn "   取证：pgrep -af auto_mission_node（空=节点已退出）；ros2 service list | grep auto_mission"
      sleep 2
      i=$((i + 1))
      continue
    fi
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

# ---- ③a 回显节点实际吃到的直行速度上限（日志锚点）----
# V0.2.20：cruise_* 是 gen_sil_waypoints.py 在**生成时**烧进 sil_waypoints_<Map>.yaml 的
#   字面值，改生成器/模板不会回写车端；且 cruise_max_speed_ 只在节点 init 读一次。
#   于是「改了仓里却没生效」只能靠对照发现（2026-12-08 现场：生成器已改 1.2、车端仍 0.1，
#   日志稳定刷 v=0.10，整轮位移 0.22m）。这里把节点自报值直接摆出来，与 ⑤ 的文件值对账。
if [ "$do_arm" -eq 1 ]; then
  started_line=""
  for _ in $(seq 1 10); do
    started_line="$(grep -m1 '自动巡航已启动' "$LOG_FILE" 2>/dev/null || true)"
    [ -n "$started_line" ] && break
    sleep 0.5
  done
  if [ -n "$started_line" ]; then
    log "③a 节点生效：$(printf '%s' "$started_line" | sed 's/.*自动巡航已启动/自动巡航已启动/')"
    node_speed="$(printf '%s' "$started_line" \
      | sed -n 's/.*直行速度上限 \([0-9.][0-9.]*\) m\/s.*/\1/p')"
  else
    warn "③a 日志里没有「自动巡航已启动」：巡航未真正进入 active（见 ④ 的四项排查）"
  fi
fi

# ---- ④ 验收：/cmd_vel 是否真的有帧（仿真端首帧控制超时的直接判据）----
if [ "$do_verify" -eq 1 ]; then
  log "④ 验证 /cmd_vel 频率（4s 采样）…"
  hz_out="$(timeout 5 ros2 topic hz /cmd_vel 2>&1 || true)"
  if printf '%s' "$hz_out" | grep -q "average rate"; then
    log "   /cmd_vel 有帧：$(printf '%s' "$hz_out" | grep -m1 "average rate")"
  else
    warn "   /cmd_vel 4s 内没有帧 —— 仿真端会在 30s 后判 edge_control_unavailable，按下面四条查："
    warn "   a) ros2 topic echo /planning/behavior_state --once   # mode 是否为 AUTO"
    warn "   b) ros2 topic hz /chassis/state               # 是否新鲜（ESTOP 会卡住巡航）"
    warn "   c) ros2 topic hz /Odometry /perception/fused_objects  # 巡航门控第 3/4 条"
    warn "   d) pgrep -af 'auto_mission_node|sil_bridge_node'   # 进程是否还在（数量只应有 1 个桥接）"
    bs="$(timeout 6 ros2 topic echo /planning/behavior_state --once 2>&1 | tr '\n' ' ' | cut -c1-200 || true)"
    [ -n "$bs" ] && warn "   behavior_state: $bs"
  fi
fi

# ---- ⑤ 巡航速度自检（活动 yaml vs 仓库模板 vs 节点自报）----
# V0.2.20：两道白跑的教训——cruise_* 不会随生成器/模板更新，而巡航“看得见的”只有日志里的
#   v=… 与面板上的控制量；等到发现车不动时一整轮已经跑完。本步把“文件里到底是多少”摆出来，
#   与 ③a 的节点值、仓库模板三方对照：
#     模板（期望） ≠ 车端 yaml（实际被 launch 读取） → 改生成器/模板但没重新生成部署；
#     车端 yaml    ≠ ③a 日志（节点真正吃到的）     → 交给 ⑤b：V0.2.21 前是“重启也没用”（见下）。
log "⑤ 巡航速度自检（活动 yaml vs 仓库模板 vs 节点）"
MAP_ID="$(printf '%s' "$SIM_LINE" | sed -n 's/.*[[:space:]]map=\([^[:space:]]*\).*/\1/p')"
TEMPLATE_YAML=""
for cand in "$SCRIPT_DIR/../config/sil_waypoints.example.yaml" \
            "$SCRIPT_DIR/../../share/hunter_bringup/config/sil_waypoints.example.yaml"; do
  [ -f "$cand" ] && { TEMPLATE_YAML="$cand"; break; }
done
if [ -z "$TEMPLATE_YAML" ] && command -v ros2 >/dev/null 2>&1; then
  pkg_prefix="$(ros2 pkg prefix hunter_bringup 2>/dev/null || true)"
  [ -n "$pkg_prefix" ] && [ -f "$pkg_prefix/share/hunter_bringup/config/sil_waypoints.example.yaml" ] \
    && TEMPLATE_YAML="$pkg_prefix/share/hunter_bringup/config/sil_waypoints.example.yaml"
fi

file_speed="$(yaml_num "$WAYPOINTS_ACTIVE" cruise_max_speed)"
want_speed=""
[ -n "$TEMPLATE_YAML" ] && want_speed="$(yaml_num "$TEMPLATE_YAML" cruise_max_speed)"
log "   车端活动文件 ${WAYPOINTS_ACTIVE}：cruise_max_speed = ${file_speed:-（未设置）}"
if [ -n "$TEMPLATE_YAML" ]; then
  log "   仓库模板 ${TEMPLATE_YAML#*/src/}：cruise_max_speed = ${want_speed:-（未设置）}"
else
  warn "   未找到仓库模板 sil_waypoints.example.yaml，无法比对期望值（活动文件仍需人工确认）"
fi

if [ ! -f "$WAYPOINTS_ACTIVE" ]; then
  warn "   × 活动文件不存在：launch 的 auto_params_file 会报错，或节点改走 C++ 默认值"
elif [ -n "$want_speed" ] && [ -n "$file_speed" ] && num_eq "$file_speed" "$want_speed"; then
  log "   ✓ 与仓库期望一致，无需处理"
elif [ -n "$want_speed" ]; then
  warn "   × 不一致：车端 ${file_speed:-（未设置）} ≠ 仓库期望 ${want_speed}"
  warn "     cruise_* 是生成时烧进 yaml 的字面值，改生成器/模板不会回写车端；节点自报值见 ③a。"
  warn "     以下命令可直接复制执行（改完重发 start_mapping_cruise 即生效，不需重启节点）："
  # d 目录是源头（boot 会按 map_id 用它覆盖活动文件），两边都要改才能长期一致
  fix_list="$WAYPOINTS_ACTIVE"
  if [ -n "$MAP_ID" ] && [ -f "/etc/hunter/sil_waypoints.d/sil_waypoints_${MAP_ID}.yaml" ]; then
    fix_list="/etc/hunter/sil_waypoints.d/sil_waypoints_${MAP_ID}.yaml
$WAYPOINTS_ACTIVE"
  fi
  echo
  printf '%s\n' "$fix_list" | while IFS= read -r f; do
    [ -n "$f" ] || continue
    expr="s/^( *cruise_max_speed:).*/\\1 ${want_speed}/"
    printf "  sudo sed -i -E '%s' %s\n" "$expr" "$f"
  done
  echo
  warn "     活动文件若本来没有该键，sed 不会新增行：改用 echo '    cruise_max_speed: ${want_speed}' | sudo tee -a <文件>"
  warn "     同批还有 cruise_min_speed / cruise_turn_speed（V0.2.19 定为 0.3 / 0.8）；车端缺行会落 C++ 默认 0.2 / 0.4"
fi

# ---- ⑤b 节点自报值 vs 文件值（V0.2.21：热重载到底生效没）----
# 2026-12-08 现场就卡在这一态：③a=0.1、⑤ 文件=1.2 同时出现。不是 sed 没生效，而是
#   ① auto_mission init 读参数早于 boot 按 map_id 覆盖活动文件（必然差一轮）；
#   ② 旧版 reloadWaypointsFromFile() 只解析 waypoints，从不重读 cruise_*。
# V0.2.21 让热重载一并读回 cruise_*，于是「重发一次 start」就能追上文件值——
# 本步就是这条自愈路径；重发后仍对不上，才判定为可执行体没编进去。
if [ "$do_arm" -eq 1 ] && [ -n "${node_speed:-}" ]; then
  if [ -z "$file_speed" ]; then
    warn "   · 活动文件没有 cruise_max_speed 键：节点用 launch/C++ 注入值 ${node_speed}，不算不一致"
  elif num_eq "$node_speed" "$file_speed"; then
    log "   ✓ 节点自报 ${node_speed} = 文件 ${file_speed}：三层贯通"
  else
    warn "   × 节点自报 ${node_speed} ≠ 文件 ${file_speed:-（未设置）}：节点吃的是上一轮的值"
    warn "     init 早于 boot 覆盖活动文件，且旧版热重载不重读 cruise_*（V0.2.20 只报不改）；"
    warn "     V0.2.21 起热重载会一并读回——这里自动重发一次 start_mapping_cruise 触发它："
    timeout 10 ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger \
      >/dev/null 2>&1 || warn "     重发失败（服务 10s 无响应，按 ④ 的 a)/d) 两项查）"
    for _ in $(seq 1 8); do
      sleep 0.5
      node_speed="$(grep '自动巡航已启动' "$LOG_FILE" 2>/dev/null | tail -n 1 \
        | sed -n 's/.*直行速度上限 \([0-9.][0-9.]*\) m\/s.*/\1/p')"
      [ -n "$node_speed" ] && [ -n "$file_speed" ] && num_eq "$node_speed" "$file_speed" && break
    done
    if [ -n "$node_speed" ] && [ -n "$file_speed" ] && num_eq "$node_speed" "$file_speed"; then
      log "   ✓ 重发后节点已切到 ${node_speed}（热重载生效，本轮速度是对的）"
    else
      warn "   × 重发后节点仍是 ${node_speed:-（无）}：可执行体还是旧版 auto_mission"
      warn "     colcon build --packages-select auto_mission 后重跑本脚本（脚本本身不需编译）"
    fi
  fi
fi

# ---- ⑥ SIL 链路 ego_state 断流闸门（V0.3.0）----
# 2026-12-08 现场定案：车不动 78% 的时间不是车端问题，而是
#   /chassis/state（sil_bridge 从 Kafka ego_state 流发布）出现秒级空洞 →
#   decision_making 判 chassis_stale（age > chassis_timeout）→ ESTOP →
#   auto_mission 的 mapping_paused_ 置位 → 巡航发零速。
#   ESTOP 段 571s + 1034s = 1605s，与 532 次「[巡航] 已暂停」×3s 完全吻合。
# 本步只要在日志里看到这一句就直接点名，不必等跑完一整轮才发现白跑。
# ⚠ 同一段断流两个订阅者看到的长度不同：`ros2 topic hz`（默认 RELIABLE）看到
#   max 2.686s，decision_making 原为 BEST_EFFORT（SensorDataQoS）看到 age 4.016s，
#   刚好撞穿 4.0s 阈值。V0.3.0 已把它的 chassis/estop 订阅改 RELIABLE，
#   理论上断流会向 2.686s 收敛、离 4.0s 阈值有余量；若仍命中就要查桥接消费停顿。
n_stall="$(grep -c 'ESTOP（/chassis/state 断流' "$LOG_FILE" 2>/dev/null || true)"
n_estop="$(grep -c 'ESTOP（/emergency_stop 收到急停信号' "$LOG_FILE" 2>/dev/null || true)"
n_fault="$(grep -c 'ESTOP（底盘故障' "$LOG_FILE" 2>/dev/null || true)"
n_paused="$(grep -c '\[巡航\] 已暂停' "$LOG_FILE" 2>/dev/null || true)"
: "${n_stall:=0}" "${n_estop:=0}" "${n_fault:=0}" "${n_paused:=0}"

log "⑥ SIL 链路断流自检（decision_making 三种 ESTOP 来源）"
if [ "$n_stall" -gt 0 ]; then
  warn "   × /chassis/state 断流 ${n_stall} 次 → ESTOP，巡航被掐死"
  warn "     sil_bridge 从 Kafka ego_state 流发 /chassis/state，秒级空洞会撞穿 chassis_timeout"
  warn "     （SIL 放宽到 4.0s）→ ESTOP → auto_mission mapping_paused_ → 巡航发零速。"
  warn "     车端无责：这是 SIL 链路/桥接消费问题，不是巡航参数或航点问题。"
  warn "     暂停累计 ${n_paused} 次 × 3s 节流 ≈ $((n_paused * 3))s 被掐死。"
  warn "     验证 QoS 丢包假设（V0.3.0 已把 decision_making 的 chassis/estop 订阅改 RELIABLE）："
  warn "       ros2 topic hz /chassis/state --qos-profile reliable --window 200 | tail -3"
  warn "       ros2 topic hz /chassis/state --qos-profile sensor_data --window 200 | tail -3"
  warn "     两者 max 差距大 ⇒ BEST_EFFORT 丢包；若改 RELIABLE 后仍命中，需查桥接消费停顿。"
  grep -n '模式切换' "$LOG_FILE" 2>/dev/null | tail -6 | sed 's/^/     | /'
elif [ "$n_estop" -gt 0 ]; then
  warn "   × /emergency_stop 急停信号 ${n_estop} 次 → ESTOP"
  warn "     发布者只可能是 command_agent（平台指令）或 auto_mission（障碍物自触发）："
  warn "       ros2 topic info -v /estop ; ros2 topic echo /estop --once"
  grep -n '模式切换' "$LOG_FILE" 2>/dev/null | tail -6 | sed 's/^/     | /'
elif [ "$n_fault" -gt 0 ]; then
  warn "   × 底盘故障 ${n_fault} 次 → ESTOP"
  warn "     ros2 topic echo /chassis/state --once   # 看 fault_code 与 vehicle_state"
  grep -n '模式切换' "$LOG_FILE" 2>/dev/null | tail -6 | sed 's/^/     | /'
else
  log "   ✓ 三种 ESTOP 来源均未出现：/chassis/state 未断流"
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
