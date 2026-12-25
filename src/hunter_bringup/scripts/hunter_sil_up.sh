#!/usr/bin/env bash
# hunter_sil_up.sh — 真 SIL 联调编排（V0.4.1）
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
#   bash hunter_sil_up.sh                 # 常驻待命：起栈 → 随时接收下发场景 → 自动巡航 → 验证
#   bash hunter_sil_up.sh --no-arm        # 只起栈（想手动遥控建图时用）
#   bash hunter_sil_up.sh --no-verify     # 跳过 /cmd_vel 频率验证
#   bash hunter_sil_up.sh --wait-round    # 显式等当轮主题（默认不等：车端不设超时等待）
#   bash hunter_sil_up.sh --no-clean      # 不清上一轮残留的 sil_bridge（默认会清）
#   bash hunter_sil_up.sh --allow-stale-round  # ⓪ 显式等轮模式放行超龄旧轮（应急）
#   HUNTER_SIL_AUTO_ARM=0 bash hunter_sil_up.sh   # 等价 --no-arm
#
#   每轮末尾有两道「速度对账」闸门（V0.2.20）：③a 回显节点自报的直行速度上限，
#   ⑤ 把车端活动 yaml 的 cruise_max_speed 与仓库模板对照，不一致时直接打印可执行的
#   sudo sed 修复命令。目的：不再出现「改了生成器但车端仍是旧值」而白跑一整轮。
#   V0.2.21 再加一道 ⑤b：文件对了但节点还在用旧值时，自动重发一次 start_mapping_cruise
#   触发参数热重载（热重载现在会一并读回 cruise_*），追不上才判定为可执行体未更新。
#   V0.3.0 再加一道 ⑥：日志里出现「AUTO → ESTOP（/chassis/state 断流」就直接点名
#   SIL 链路 ego_state 断流（车端无责），不必等跑完 218s 才发现白跑。
#   V0.3.1 把 ⑥ 抽成函数，并在「起栈后首判」之外增加「整轮结束终判」与「中断收尾」两次：
#   原版只在起栈后 ~15s 判一次，而断流多发生在起栈 3~4 分钟后（实测 219s），必然假阴性。
#   V0.3.2 再给 ⑥ 加一档「收尾断流」：断流起点落在整轮最后几秒、且此后无 ESTOP → AUTO
#   恢复时判为仿真端收尾停写 ego_state（打 △、不算「巡航被掐死」）——2026-12-08 实测
#   那一轮的断流窗口正是整轮最后 4.1s。同时更正 V0.3.1 写错的时间窗取证命令（$2 → $6）。
#   V0.3.3 按时间窗取证结果把「收尾断流」升级为**仿真端整体停写（四流同停，已定性）**，
#   并新增「绑到已停写旧轮 / 会话已断」分档；同时**撤回 V0.3.1 第五节与 V0.3.2 第三节**
#   （那两条判读建立在未转义方括号的 grep 上，恒不命中，见纪律段）。
#   V0.3.4 补 ⑥ 的观测盲区：V0.3.3 的所有分档都以 `/chassis/state 断流`（n_stall>0）为前提，
#   而 2026-12-08 16:34 那轮 n_stall=0（ego_state 恰好是唯一零丢弃的流）却同时出现
#   「彩色图像超时 14 次 / 点云超时 2 次 / depth 实测 0.0Hz」，⑥ 照样打 ✓ —— 感知塌了一半却全绿。
#   本版新增**不依赖 n_stall** 的「感知流大面积超时」档（△），以及「无会话计数高但取不到
#   传感器 age」兜底档（V0.3.3 档 1 依赖 age 字段，取不到时 dead_round 恒 0，等于静默失效）。
#   V0.3.5 修 V0.3.4 档 8 的**误报**：V0.3.4 判据里「深度图未就绪 > 0」单独一条就能命中，
#   而 vision_perception 起栈头几秒**必打 1 条**「深度图未就绪」⇒ 每轮首判必然打 △。
#   2026-12-08 17:07 那轮就是：首判 点云 1 / 图像 8（< 阈值 10）/ 深度未就绪 1，唯一命中的是
#   深度那条启动噪声，而同一轮面板 depth 实测 16.5Hz、rgb 15.8Hz、lidar 30.8Hz（运行期健康）。
#   本版把深度判据改为 ≥ GATE6_DEPTH_NA_MIN（默认 5），且档 8 命中时按**实际命中的条件**
#   分支输出证据，不再一律搬 16:34 那轮的 98% 丢弃数据；首判另加噪声提示。
#   V0.3.7 修三处判据缺陷（2026-12-15 现场）：
#   ① ⑥ 原统计整份日志 ⇒ 把上一轮绑旧轮空转的 25 条「SIL 无会话」算进当轮，档 1/兜底误报；
#      改为只统计「最近一次 SIL 会话开始 / 订阅收敛」之后的日志（切临时文件扫描）；
#   ② ⑦ 原绿灯只看 4 个标记，明细行已带 `⚠ 距上次到达超看门狗` 仍打 ✓；改为把 `⚠` 也计入，
#      并对 depth 实测 < 1Hz（0.0/0.1Hz 稀疏）单独打 △ 指向仿真端 EDGE_LINK_DEPTH_FPS；
#   ③ ⓪ 对「只见到超龄旧轮」原只告警不阻断（现场空转 ~250s 才被 ⑥ 判白跑）；
#      V0.3.7 起默认阻断（探针继续轮询到超时 rc=3），应急用 --allow-stale-round 放行。
#   V0.3.8 修 V0.3.7 ⓪ 的**时区误判**（2026-12-15 10:47 现场）：探针把 sim_id 14 位时间戳
#   当**本机本地时**解析，而仿真端写的是 **UTC**（`sim-20261215024711` ↔ 本地 10:47:11）
#   ⇒ 当轮新主题被算成 8h 前（“创建于 28921s 前”）而遭 --max-age 900 阻断，仿真在跑新轮、
#   车端却一直卡在⓪。本版双解释（本地/UTC）取更年轻者，两边任意时区都不误判。
#   V0.3.9 车端常驻待命（2026-12-15 现场）：原版 ⓪ 等当轮 300s + ② 等会话 300s，超时即 die，
#   与「车端常驻、仿真随时下发场景」相反（现场前 13 次只见超龄旧轮白耗 60s 才放行）。
#   本版默认**不做超时等待**：起栈即待命（轮次超龄由桥接 round_max_age_s 跳过不绑定，
#   新场景出现后自动实名接入）；主循环监听新「SIL 会话开始：」锚点自动执行巡航+校验；
#   会话 boot 后桥接 auto_start_cruise 自行调 start_mapping_cruise（脚本兜底不双发）。
#   无会话每 30s 打印待命心跳；`--wait-round` 保留显式等当轮兼容，`--no-wait-round` 保留兼容。
#   V0.4.1 修 ③/③a 的**全日志 grep 假阳性**（2026-12-16 现场）：V0.3.9 的两处判据
#   从首轮起恒真——`grep -q "自动巡航已启动"`（全日志）命中 auto_mission 旧行 ⇒
#   bridge_armed=1，兜底 `ros2 service call` 从未执行；`grep -m1`（全日志）让 ③a
#   永远回显首轮旧行。本版把 ③/③a/⑤b 的判据限定在**当轮日志切片**（自最后一个
#   `SIL 会话开始：sim_id=<当轮>` 锚点起）；bridge_armed 只认当轮 `sim_id=` 成功行。
#   V0.5.0 修 V0.4.1 切片**只快照一次**的缺陷（2026-12-17 sim 档首轮实测）：`round_log`
#   在 arm_and_verify 开头 tail 一次后不再刷新，此后桥接/节点写进日志的「SIL 自动巡航：调用
#   … 成功」「[巡航] 自动巡航已启动」永远进不了切片 ⇒ bridge_armed 恒 0（总走脚本兜底）、
#   ③a 恒假阴性「日志里没有『自动巡航已启动』」、⑤b 因 node_speed 空而跳过。本版抽出
#   round_slice()，每次判据前按同一锚点重新 tail 刷新。
#   V0.5.1 修两处遗留（审查 L4）：① round_log / gate6 / detail 临时文件原只在正常路径 rm，
#   die 与 Ctrl-C（INT/TERM trap → exit 130 → EXIT trap）会遗留 /tmp/hunter_sil_*；`cleanup`
#   开头统一兜底删除。② 启动时若有人绕过 launch 直接改 sil_bridge_params.yaml 为
#   `sil_clock_source: sim`，下游仍是墙钟 → sil_bridge_agent 启动自检打 WARN（V0.5.1）。
#   V0.5.3 修三处判读失准（2026-12-18 真 SIL 现场）：① 主循环旧轮警示只在待命态（首次会话
#   前）报一次，不再在 ② 会话已建立/⑦ 之后把启动期「SIL 旧轮警示」拖出来喊「继续待命」；
#   ② 30s 心跳按会话态分支：运行态打「⏳ SIL 运行中：已接入 sim_id=…」并只回贴当轮锚点
#   之后的 `SIL 链路：sim_id=` 行，待命态只回贴当轮锚点/近期窗口的 `SIL 待命：|SIL 链路：无会话`
#   行（旧版一律打「待命」且 tail -n 300 会贴到旧轮「无会话 巡检 #N」乱序旧行）；③ ⑦ 深度
#   <1Hz 不再一律判稀疏：只有明细带 ⚠（超看门狗/本窗口无帧）或整场未收到帧才告警并阻断绿灯，
#   收=发、无 ⚠ 的低频档只做温和提示（V0.5.2 自适应阈值后 depth 0.5Hz 明细已无 ⚠）。
#
# 环境变量（缺省值可由 /etc/hunter/agent_env.sh 覆盖）
# ---------------------------------------------------------------
#   HUNTER_WS_PREFIX    colcon install 目录（默认 ~/HunterEdge/install）
#   HUNTER_ROS_SETUP    ROS2 setup.bash（默认 /opt/ros/humble/setup.bash）
#   HUNTER_SIL_LOG      launch 日志（默认 /tmp/hunter_sil_up.log）
#   HUNTER_SIL_BOOT_TIMEOUT  仅 --wait-round 显式等会话模式有效（默认 300）；
#                            常驻待命模式不设超时等待
#   HUNTER_SIL_ROUND_TIMEOUT 仅 --wait-round 显式等当轮有效（默认 300）
#   HUNTER_SIL_ROUND_MAX_AGE ⓪ 最新轮 sim_id 时间戳允许的最大年龄（默认 900s，超出默认阻断；
#                           确知旧轮仍在写时用 --allow-stale-round 放行）
#   HUNTER_SIL_ARM_DELAY     会话建立后等多少秒再发起巡航（默认 2；留给 TF/odom 起来）
#   HUNTER_SIL_ARM_RETRIES   巡航服务重试次数（默认 15，每次间隔 2s；检测到 auto_mission
#                            崩溃则立即停手并摘日志，不再白耗剩余轮次）
#   HUNTER_SIL_AUTO_ARM      1=自动发起巡航（默认），0=不发起
#   HUNTER_SIL_EXTRA_ARGS    追加给 ros2 launch 的参数串（现场应急）
#   HUNTER_SIL_WAYPOINTS     ⑤ 自检读取的活动 yaml（默认 /etc/hunter/sil_waypoints.yaml）
#   GATE6_TAIL_GRACE_S       ⑥ 判「收尾断流」的窗口（默认 6s）：末次断流起点距此刻 ≤ 该值
#                            且此后无 ESTOP → AUTO 恢复 ⇒ 打 △ 不打 ×（V0.3.2）
#   GATE6_NOSESSION_AGE_S    ⑥ 判「绑到已停写旧轮」的传感器 age 阈值（默认 60s）：
#                            日志有 `SIL 链路：无会话` 且末条 `传感器 age=…ms` 折算 > 该值
#                            ⇒ 打 ×「本轮白跑」，优先于一切断流分档（V0.3.3）
#   GATE6_PERCEPTION_TO_MIN  ⑥ 判「感知流大面积超时」的超时次数阈值（默认 10）：
#                            n_stall=0 但 彩色图像超时 / 点云数据超时 达该值 ⇒ 打 △（V0.3.4）
#   GATE6_DEPTH_NA_MIN       ⑥ 判「深度链路未就绪」的条数阈值（默认 5）：`深度图未就绪|深度图失效`
#                            达该值 ⇒ 也打 △。V0.3.4 原用「> 0」，但起栈头几秒必打 1 条启动噪声
#                            ⇒ 每轮首判必然误报；2026-12-08 17:07 那轮即此坑（V0.3.5）
#   GATE6_NOSESSION_COUNT_MIN ⑥ 兜底：SIL 无会话计数达该值（默认 20）却取不到 `传感器 age`
#                            ⇒ 打 △「档 1 判据失效，请人工确认」（V0.3.4）
#   HUNTER_SIL_DETAIL_LINES  ⑦ 明细块最多回显几行（默认 14，即一组完整窗口）
#
# ⚠ 纪律
#   · **车端常驻待命（V0.3.9）**：起栈后不设超时等待，随时接收仿真端下发的新场景；
#     不需要「先起仿真再跑脚本」（旧版踩坑）。若确实要先等到当轮主题再起栈，用 `--wait-round`。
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
#   · **⑥ 打 ✓ 不等于整轮没断流**（V0.3.1）：V0.3.0 的 ⑥ 紧跟 ⑤ 执行，从 ② 会话建立到
#     ⑥ 只有 ARM_DELAY 2s + 服务调用 + ③a ≤5s + ④ 4s + ⑤ ≈ 15s 的采样窗口；而断流
#     实测发生在起栈后 **219s**（整轮 218.6s 收尾那一刻）。2026-12-08 现场就打了
#     「✓ 三种 ESTOP 来源均未出现」，随后整轮结束才断流 —— 假阴性。本版 ⑥ 全程判三次。
#   · **QoS 不是断流根因**（V0.3.1 更正）：V0.3.0 假设「BEST_EFFORT reader 不请求重传，
#     改 RELIABLE 后空洞向 2.686s 收敛」。实测 V0.2.21（BEST_EFFORT）age=4.016s/4.012s
#     → V0.3.0（RELIABLE）age=**4.085s**，改完没有变小 ⇒ **不是 BEST_EFFORT 丢包**，
#     V0.3.0 release.md 第三节「QoS 放大器」结论据此作废。
#     ⚠ `ros2 topic hz` 不支持 `--qos-profile`（实测 unrecognized arguments），
#     V0.3.0 写进 ⑥ 的那两条验证命令是废命令，本版已换成 age 对比口径。
#   · **断流先分「运行期」与「收尾」**（V0.3.2；V0.3.3 已定性）：2026-12-08 那轮断流
#     age=4.085s，起点 = 621.686 − 4.085 = 617.601，AUTO 段总长 219.0s（面板整轮 218.6s）
#     ⇒ 断流窗口**就是整轮最后 4.1s**，此后日志再无 `ESTOP → AUTO`。V0.3.3 时间窗取证
#     已坐实：同一窗口内 `点云数据超时` / `彩色图像超时` / `FAST-LIO2 /Odometry 超时` 与
#     `/chassis/state 断流` **同时**出现，四条流最后到达时刻集中在 617.60~618.03（0.4s 内）
#     ⇒ **仿真端整体停写**（CARLA 停 tick / edge link 关闭），V0.3.1 第二节「空洞来自桥接
#     消费停顿」据此**彻底否定**（不再是待取证）。
#   · ⚠ **取证 grep 必须转义方括号**（V0.3.3；V0.3.1/V0.3.2 的判读就栽在这）：
#     `grep -c '[巡航] 已暂停'` 在 BRE 下 `[巡航]` 是 bracket expression（匹配「巡」**或**
#     「航」单字符），而日志文本是 `[巡航] 已暂停`（「巡」后是「航」、「航」后是 `]`）
#     ⇒ **恒不命中**。V0.3.1 据此得出「`[巡航] 目标` 0 条 ⇒ 巡航 219s 全卡早退分支」、
#     V0.3.2 据此得出「`[巡航] 已暂停` 0 条 ⇒ 病根不是 ESTOP」——**两条都是假结论，已撤回**。
#     正确写法：`grep -cF '[巡航] 已暂停'` 或 `grep -cE '\[巡航\] 已暂停'`；
#     本脚本内部一律用 `grep -c '\[巡航\] 已暂停'`（已转义）。
#   · **「车不动」先分「仿真端还活着吗」**（V0.3.3）：① ⑥ 打 ×「绑到已停写旧轮」
#     （`SIL 链路：无会话` + `传感器 age` 巨大且零增长）⇒ 本轮白跑，先重起仿真；
#     ② ⑥ 打 △「仿真端整体停写」（四流同停）⇒ 仿真端收尾/断流，车端无责；
#     ③ ⑥ 打 ×「运行期断流」⇒ 才去查桥接消费。
#     **不要再用「`[巡航] 已暂停` 0 条」当判据**（见上一条，那条 grep 恒为 0）。
#   · **感知塌方先查仿真端限流与录制带宽，别查车端**（V0.3.4）：2026-12-08 16:34 那轮 SIL 链路
#     本身健康（会话已建立、4288 帧回传、0 上行错误、控制延迟 10ms、控制频率 20.0Hz），但仿真端
#     流表 depth 已发 22 / **限流丢弃 1220（98%）⇒ 实测 0.0Hz**、lidar 丢 68%、rgb 丢 79%、
#     imu 丢 44%，而 **ego_state 丢 0**（所以 /chassis/state 不断流、⑥ 打 ✓）；同轮录制
#     **4293 MB** 并持续 `PUT .../hunter-rosbag/...` 上传平台。depth 0Hz 会让 vision_perception
#     深度不可用、/perception/fused_objects 可能只剩 lidar 目标。降载用 EDGE_LINK_DEPTH_FPS /
#     EDGE_LINK_MAX_RECORD_BYTES，改 .env 后必须重启 huntersim up。
#   · **车端发了指令 ≠ 仿真端执行**（V0.3.4）：同一轮面板「最新指令 v 1.20 m/s · ω −0.09 / 0.30」
#     （ω 有变化 ⇒ 非静止帧）、控制源 EdgeLink、`autopilot=False`、`tm_managed=0`，但 CARLA 侧
#     实际 `throttle=0.00 brake=0.30`、自车 0.00 m/s；场景 `ego_brake` 自称
#     `semantics=expectation_only（评估场景非指令）` 却真的压了 brake。属**跨仓只读**，车端无责。
#     车端自证只需一条：`ros2 topic echo /cmd_vel --once`（linear.x 非 0 即车端无责）。
#   · ⚠ **评估口径可能与 cruise_max_speed 不匹配**（V0.3.4，待现场确认）：同一轮场景
#     `desired=3.0 m/s`、车端 `cruise_max_speed=1.2`（③a/⑤/⑤b 三层贯通已生效），评估判
#     「速度偏差 2.90 m/s ✗ 上限 1.15」= desired − actual ⇒ **即使车端跑满 1.2 m/s，偏差仍有
#     3.0−1.2=1.8 > 1.15，仍然不通过**；要过线需 cruise_max_speed ≥ 1.85。**改速前必须先确认
#     评估分母是「场景 desired」还是「车端设定值」**，否则白改。
#   · **「深度图未就绪」1~2 条是起栈噪声，不是感知塌方**（V0.3.5）：vision_perception 启动时
#     深度图还没到，必打 1 条「深度图未就绪」，此后 depth 正常就不再打。判塌方要看三样：
#     ① ⑥「同停取证」里深度未就绪是否 ≥ 5（GATE6_DEPTH_NA_MIN）或图像/点云是否达阈值；
#     ② 面板流表 depth 的**实测 Hz**（不是「已发布」列）；③ 录制切片上传时段（见下条）。
#   · **depth/lidar 塌方发生在 rosbag 切片上传期间**（V0.3.5）：2026-12-08 17:07 那轮录制只有
#     213 KB、运行期 depth 16.5Hz（对比 16:34 那轮 4293 MB / 0.0Hz）⇒ 上一版的降载建议有效；
#     但该轮**终态** depth 又掉到 0.0Hz（已发 22 / 限流丢 3978）、lidar 7.3Hz（丢 5755），
#     日志同段全是 slice uploaded / cloud upload ⇒ **上传挤占**才是后半程塌方源。
#     取证：面板流表「已发送」vs「限流丢弃」的时间分布，与 uploader 日志时段对齐。
#   · ⚠ **面板「最新指令」可能远小于 ③a 的 1.2**（V0.3.5）：17:07 那轮 ③a/⑤/⑤b 三层贯通 1.2，
#     但面板最新指令是 v 0.20 m/s（低于 cruise_min_speed 0.3）⇒ 巡航当时在某个降速分支
#     （到点 / 避障 / yaw_slow）。不要因此改 cruise_*；取证 grep -nE '\[巡航\] 目标' $LOG_FILE
#     | tail -5 看 v= 与「障碍=」「航向偏差=」再判断。车端自证仍是 ros2 topic echo /cmd_vel --once。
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
do_wait_round=0   # V0.3.9：默认常驻待命不等轮（--wait-round 显式开启）
do_clean=1
round_allow_stale=0

while [ $# -gt 0 ]; do
  case "$1" in
    --no-arm)     do_arm=0; shift ;;
    --no-verify)  do_verify=0; shift ;;
    --wait-round) do_wait_round=1; shift ;;
    --no-wait-round) do_wait_round=0; shift ;;
    --no-clean)   do_clean=0; shift ;;
    --allow-stale-round) round_allow_stale=1; shift ;;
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

log "════════ HunterEdge 真 SIL 编排（常驻待命 → 起栈 → 自动接入/自动巡航）════════"
log "  · 车端不设超时等待：栈起即待命，随时接收仿真端下发的新场景"
[ "$do_arm" -eq 1 ] && log "  · 会话建立后自动调用 /auto_mission/start_mapping_cruise（桥接 auto_start_cruise + 脚本兜底）" \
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
    log "⓪ 等当轮 carla.*.edge_sensor 出现（显式 --wait-round，超时 ${ROUND_TIMEOUT}s）"
    probe_args=(--timeout "$ROUND_TIMEOUT" --max-age "$ROUND_MAX_AGE")
    if [ "$round_allow_stale" -eq 1 ]; then
      probe_args+=(--allow-stale)
      log "   已加 --allow-stale-round：超龄旧轮也放行（仅应急）"
    fi
    python3 "$PROBE" "${probe_args[@]}"
    rc=$?
    case "$rc" in
      0) log "⓪ 当轮主题已就绪，继续起栈" ;;
      2) warn "⓪ 探针环境不具备（见上），跳过闸门直接起栈：此时可能先绑到旧轮" ;;
      3) die "⓪ 等不到可用的当轮主题：仿真端还没起（或只见到上一轮遗留的超龄旧主题，绑上它本轮白跑）、或车端主体对 carla.* 无 DESCRIBE/READ ACL。先起仿真实例（确认它在跑「真 SIL」且当轮 carla.{sim_id}.edge_sensor 已创建），再重跑本脚本；确知旧轮仍在写可加 --allow-stale-round 放行，或 --no-wait-round 跳过闸门" 3 ;;
      *) warn "⓪ 探针异常退出（rc=$rc），跳过闸门继续起栈" ;;
    esac
  fi
else
  log "⓪ 常驻待命：不等轮主题，起栈后随时接收仿真端下发的新场景（桥接 round_max_age_s 跳过超龄旧轮自动接入）"
fi

# ---- ⑥ SIL 链路断流闸门（V0.3.0 引入；V0.3.1 抽成函数 + 全程判三次；V0.3.2 加「收尾断流」分档）----
# 2026-12-08 现场定案：车不动 78% 的时间不是车端问题，而是
#   /chassis/state（sil_bridge 从 Kafka ego_state 流发布）出现秒级空洞 →
#   decision_making 判 chassis_stale（age > chassis_timeout）→ ESTOP →
#   auto_mission 的 mapping_paused_ 置位 → 巡航发零速。
#   ESTOP 段 571s + 1034s = 1605s，与 532 次「[巡航] 已暂停」×3s 完全吻合。
# ⚠ V0.3.1 更正两处（2026-12-08 现场复核）：
#   (1) **原版只在起栈后 ~15s 判一次，必然假阴性**。实测断流发生在起栈后 219s，
#       而脚本从 ② 会话建立到 ⑥ 只有 ARM_DELAY 2s + 服务调用 + ③a ≤5s + ④ 4s + ⑤ ≈ 15s，
#       于是 ⑥ 永远打「✓ 三种 ESTOP 来源均未出现」——那一轮确实打了 ✓，整轮结束才断流。
#       本版把 ⑥ 抽成函数：起栈后首判 + 整轮正常结束终判 + Ctrl+C 中断收尾，共三次。
#   (2) **V0.3.0 写进 warn 的两条 `ros2 topic hz --qos-profile reliable|sensor_data`
#       是废命令**：`ros2 topic hz` 不支持 `--qos-profile`（实测报 unrecognized arguments）。
#       正确口径是直接比对本节点自己打的 `age=…s`：它就是 RELIABLE 视角的最大空洞。
#       V0.2.21（BEST_EFFORT）4.016s/4.012s → V0.3.0（RELIABLE）**4.085s**，
#       **改 QoS 后 age 没有变小** ⇒ V0.3.0 release.md 第三节「QoS 放大器」结论据此作废。
# ⚠ V0.3.2 再更正两处（同一轮数据复算）：
#   (3) **那一轮的断流起点落在整轮最后 4.1s，且之后再无恢复**：621.686 − 4.085 = 617.601，
#       AUTO 段总长 219.0s（面板整轮 218.6s）⇒ 断流窗口就是整轮最后那 4 秒，此后日志
#       再无 `ESTOP → AUTO`。运行期随机停顿恰好落在收尾且不恢复，形态更像**仿真端收尾
#       停写 ego_state**（CARLA 停 tick / edge link 关闭），而不是桥接消费卡死（后者会
#       恢复、会打 SIL 链路异常心跳）。⇒ V0.3.1 第二节「空洞来自桥接消费停顿」降级为
#       **待取证**，本函数新增「收尾断流」分档（△），不再把它报成「巡航被掐死」。
#       判据：末次断流起点（时间戳 − age）距「此刻」≤ GATE6_TAIL_GRACE_S（默认 6s）
#             **且** 该断流行之后没有任何 `模式切换：ESTOP → AUTO` 恢复行。
#   (4) **V0.3.1 写进 warn 的 `awk -F'[][]' '$2>T-5 && $2<T+5'` 取错了字段**：ROS2 日志形如
#       `[node-pid] [WARN] [1796704621.685507449] [node]: …`，按 `[`/`]` 切分后时间戳在
#       **$6**（$2 是节点名、$4 是级别），原命令恒不命中。本版改用
#       `grep -oE '\[[0-9]{10}\.[0-9]+\]'` 提时间戳，稳于前缀变化。
# ⚠ V0.3.3 再更正三处（时间窗取证回来后）：
#   (5) **「收尾断流」升级为「仿真端整体停写」（四流同停，已定性）**：`awk T±5s` 实测同一窗口内
#       `点云数据超时` / `彩色图像超时` / `FAST-LIO2 /Odometry 超时` 与 `/chassis/state 断流`
#       **同时**出现，四条流最后到达时刻集中在 617.60~618.03（0.4s 内）⇒ 同源同停。
#       ⇒ (3) 里「V0.3.1 第二节降级为待取证」改为**彻底否定**。
#   (6) **新增「绑到已停写旧轮 / 会话已断」分档（×，最高优先）**：日志有 `SIL 链路：无会话`
#       且末条 `传感器 age=…ms` 折算 > GATE6_NOSESSION_AGE_S（默认 60s）⇒ 一帧新传感器都没有，
#       仿真端本轮早已结束、桥接锁在已停写的历史轮上，**本轮白跑**。
#       2026-12-08 15:27–15:32 实测：`可见 33 轮` 冻结、订阅锁在 sim-20261208043315、
#       传感器 age 10210s→10510s 线性增长、`/Odometry` 与 `/perception/fused_objects` 双零帧。
#   (7) **撤回 V0.3.1 第五节与 V0.3.2 第三节**（「`[巡航] 目标` 0 条 ⇒ 卡早退分支」「`[巡航]
#       已暂停` 0 条 ⇒ 病根不是 ESTOP」）：那两条用的 `grep -c '[巡航] …'` 未转义方括号，
#       在 BRE 下 `[巡航]` 是 bracket expression，**恒不命中**。实测日志里两条都有
#       （`[巡航] 目标[1/8] 距离=83.84m v=1.20`、`[巡航] 已暂停` 3s 节流成对刷）。
#   (8) **V0.3.3 的分档全部以 `n_stall>0` 为前提，存在观测盲区**（V0.3.4）：2026-12-08 16:34 那轮
#       `ego_state` 恰好是唯一零丢弃的流（已发 3033 / 丢弃 0）⇒ `n_stall=0`、⑥ 打 ✓，但同一屏
#       已打出「图像超时 14｜点云超时 2」，仿真端 depth 实测 **0.0Hz**（限流丢弃 98%）。感知塌了
#       一半却全绿。本版新增**不依赖 n_stall** 的「感知流大面积超时」档（△），判据 = 彩色图像超时
#       或点云超时 ≥ GATE6_PERCEPTION_TO_MIN（默认 10），或深度图未就绪 ≥ GATE6_DEPTH_NA_MIN（V0.3.5）。
#   (9) **档 1 的 age 判据会静默失效**（V0.3.4）：`传感器 age=…ms` 只在特定时机打，取不到时
#       `dead_round` 恒 0。16:34 正常轮是 `SIL 无会话 4` 条（起栈头几秒）+ age 空；15:27 白跑轮是
#       40 条 + age=10210s。本版加兜底：无会话计数 ≥ GATE6_NOSESSION_COUNT_MIN（默认 20）且 age
#       取不到 ⇒ 打 △ 点名「档 1 判据失效，请人工确认」，不再静默滑到别的档。
#   (10) **档 8 的深度判据「> 0」过宽，每轮首判必误报**（V0.3.5）：vision_perception 启动时
#       深度图还没到，必打 1 条「深度图未就绪」⇒ n_depth_na 至少 1 ⇒ 档 8 无条件命中。
#       2026-12-08 17:07 那轮首判 = 点云 1 / 图像 8（< 10）/ 深度未就绪 1，唯一命中项是启动噪声，
#       而同一轮面板 depth 实测 16.5Hz、运行期健康 ⇒ 误报。本版改为 ≥ GATE6_DEPTH_NA_MIN（默认 5），
#       且档 8 文案按**实际命中的条件**分支（图像/点云达阈值 vs 仅深度达阈值），首判另加噪声提示。
#   本函数必须在 INT/TERM trap 之前定义（trap 里要调它）。
gate6_link_check() {
  local tag="${1:-未定时刻}"
  local tail_grace="${GATE6_TAIL_GRACE_S:-6}"
  local nosess_thr="${GATE6_NOSESSION_AGE_S:-60}"
  local n_stall n_estop n_fault n_paused
  local last_stall_ln last_stall_line last_stall_ts last_stall_age n_recover
  local now_ts tail_gap is_tail
  local n_lidar_to n_vision_to n_odom_to n_nosession all_stop dead_round
  local sensor_age_ms sensor_age_s
  local n_depth_na perc_to_min nosess_cnt_min depth_na_min
  local anchor_ln cut_tmp scan_file
  perc_to_min="${GATE6_PERCEPTION_TO_MIN:-10}"
  nosess_cnt_min="${GATE6_NOSESSION_COUNT_MIN:-20}"
  depth_na_min="${GATE6_DEPTH_NA_MIN:-5}"
  # V0.3.7：只统计**最近一轮**——从日志里最后一个「SIL 会话开始：」或「SIL 订阅收敛：」
  #   起切分（2026-12-15 现场：仿真新轮未创建时起栈，桥接绑 7 天前旧轮空转 ~250s，
  #   旧轮期间打的 25 条「SIL 链路：无会话」被整份日志统计进当轮，⑥ 档 1/兜底误报）。
  anchor_ln="$(grep -nE 'SIL 会话开始：|SIL 订阅收敛：' "$LOG_FILE" 2>/dev/null \
    | tail -n 1 | cut -d: -f1)"
  cut_tmp=""; scan_file="$LOG_FILE"
  if [ -n "${anchor_ln:-}" ]; then
    cut_tmp="${TMPDIR:-/tmp}/hunter_sil_gate6.$$"
    if tail -n +"$anchor_ln" "$LOG_FILE" >"$cut_tmp" 2>/dev/null; then
      scan_file="$cut_tmp"
    else
      rm -f "$cut_tmp" 2>/dev/null || true
      cut_tmp=""
    fi
  fi
  n_stall="$(grep -c 'ESTOP（/chassis/state 断流' "$scan_file" 2>/dev/null || true)"
  n_estop="$(grep -c 'ESTOP（/emergency_stop 收到急停信号' "$scan_file" 2>/dev/null || true)"
  n_fault="$(grep -c 'ESTOP（底盘故障' "$scan_file" 2>/dev/null || true)"
  n_paused="$(grep -c '\[巡航\] 已暂停' "$scan_file" 2>/dev/null || true)"
  : "${n_stall:=0}" "${n_estop:=0}" "${n_fault:=0}" "${n_paused:=0}"

  # V0.3.3：四流同停判据（仿真端整体停写）+ 无会话 / 传感器 age（绑到已停写旧轮）
  # ⚠ 方括号必须转义：grep -c '[巡航] 已暂停' 在 BRE 下 [巡航] 是字符类，恒不命中。
  n_lidar_to="$(grep -c '点云数据超时' "$scan_file" 2>/dev/null || true)"
  n_vision_to="$(grep -c '彩色图像超时' "$scan_file" 2>/dev/null || true)"
  n_odom_to="$(grep -c 'FAST-LIO2 /Odometry 超时' "$scan_file" 2>/dev/null || true)"
  n_nosession="$(grep -c 'SIL 链路：无会话' "$scan_file" 2>/dev/null || true)"
  : "${n_lidar_to:=0}" "${n_vision_to:=0}" "${n_odom_to:=0}" "${n_nosession:=0}"
  n_depth_na="$(grep -cE '深度图未就绪|深度图失效' "$scan_file" 2>/dev/null || true)"
  : "${n_depth_na:=0}"
  all_stop=0; dead_round=0; sensor_age_ms=""; sensor_age_s=""
  if [ "$n_stall" -gt 0 ] && [ "$n_lidar_to" -gt 0 ] \
     && [ "$n_vision_to" -gt 0 ] && [ "$n_odom_to" -gt 0 ]; then
    all_stop=1
  fi
  sensor_age_ms="$(grep -oE '传感器 age=[0-9.]+ms' "$scan_file" 2>/dev/null \
    | tail -n 1 | grep -oE '[0-9.]+' | head -n 1)"
  if [ -n "${sensor_age_ms:-}" ]; then
    sensor_age_s="$(awk -v ms="$sensor_age_ms" 'BEGIN{ printf "%.1f", ms/1000 }')"
    if [ "$n_nosession" -gt 0 ] \
       && awk -v s="$sensor_age_s" -v t="$nosess_thr" 'BEGIN{ exit !(s > t) }'; then
      dead_round=1
    fi
  fi

  # V0.3.2：末次断流的时刻 / age / 之后是否恢复 —— 用于区分「运行期断流」与「收尾断流」
  last_stall_ln=""; last_stall_line=""; last_stall_ts=""; last_stall_age=""
  n_recover=0; is_tail=0; tail_gap=""
  last_stall_ln="$(grep -n 'ESTOP（/chassis/state 断流' "$scan_file" 2>/dev/null \
    | tail -n 1 | cut -d: -f1)"
  if [ -n "${last_stall_ln:-}" ]; then
    last_stall_line="$(sed -n "${last_stall_ln}p" "$scan_file" 2>/dev/null || true)"
    last_stall_ts="$(printf '%s\n' "$last_stall_line" \
      | grep -oE '\[[0-9]{10}\.[0-9]+\]' | head -n 1 | tr -d '[]')"
    last_stall_age="$(printf '%s\n' "$last_stall_line" \
      | grep -oE 'age=[0-9.]+' | head -n 1 | cut -d= -f2)"
    n_recover="$(awk -v ln="$last_stall_ln" \
      'NR>ln && /模式切换：ESTOP → AUTO/{c++} END{print c+0}' "$scan_file" 2>/dev/null || true)"
    : "${n_recover:=0}"
  fi
  now_ts="$(date +%s.%N 2>/dev/null || true)"
  if [ -n "${last_stall_ts:-}" ] && [ -n "${last_stall_age:-}" ] && [ -n "${now_ts:-}" ]; then
    is_tail="$(awk -v now="$now_ts" -v t="$last_stall_ts" -v a="$last_stall_age" \
      -v g="$tail_grace" 'BEGIN{ s=t-a; if ((now-s) <= g) print 1; else print 0 }')"
    tail_gap="$(awk -v now="$now_ts" -v t="$last_stall_ts" -v a="$last_stall_age" \
      'BEGIN{ printf "%.1f", (now-(t-a)) }')"
  fi

  log "⑥ SIL 链路断流自检（decision_making 三种 ESTOP 来源）［${tag}］"
  if [ "$scan_file" != "$LOG_FILE" ]; then
    log "   · 统计范围：仅最近一轮（自日志第 ${anchor_ln} 行「SIL 会话开始/订阅收敛」起；不把旧轮空转算进来）"
  fi
  log "   ESTOP 计数：/chassis/state 断流 ${n_stall}｜急停 ${n_estop}｜底盘故障 ${n_fault}｜[巡航] 已暂停 ${n_paused}"
  log "   同停取证：点云超时 ${n_lidar_to}｜图像超时 ${n_vision_to}｜深度未就绪 ${n_depth_na}｜/Odometry 超时 ${n_odom_to}｜SIL 无会话 ${n_nosession}｜传感器 age ${sensor_age_s:-（无）}s"
  if [ "$dead_round" = "1" ]; then
    warn "   × **绑到已停写的旧轮 / 仿真端早已停写** —— 本轮白跑，车端无责"
    warn "     桥接 ${n_nosession} 次打「SIL 链路：无会话」，末条传感器 age=${sensor_age_s}s（阈值 ${nosess_thr}s），"
    warn "     age 随墙钟线性增长 ⇒ **一帧新传感器都没有**（/Odometry 与 /perception/fused_objects 实测零帧）。"
    warn "     形态：仿真端本轮早已结束（或压根没起），桥接锁在已停写的历史轮上等 boot 帧；"
    warn "     车端 auto_mission 因 /chassis/state 与 /Odometry 双断进 ESTOP，每 3s 刷「[巡航] 已暂停」空转。"
    warn "     ⚠ 这不是 ESTOP 掐死、不是巡航早退分支、不是 QoS 丢包、更不是 chassis_timeout 太紧。"
    warn "     处置：先在仿真侧重起当轮实例（确认 carla.<当轮 sim_id>.edge_sensor 已创建且在写），"
    warn "     再重跑本脚本；⓪ 闸门对「只有超龄旧轮可见」默认阻断（--max-age ${ROUND_MAX_AGE}s；应急 --allow-stale-round）。"
    warn "     取证："
    warn "       grep -nE 'SIL 链路|SIL 发现心跳|SIL 元数据|轮次待换' $LOG_FILE | tail -30"
    warn "       grep -oE '可见 [0-9]+ 轮' $LOG_FILE | tail -3      # 可见轮次冻结 = 没新轮"
    warn "       grep -oE '订阅=carla\.[^,]*' $LOG_FILE | tail -1    # 订阅锁在哪个 sim_id"
    warn "       ros2 topic hz /Odometry --window 50 | tail -2"
    warn "       ros2 topic hz /perception/fused_objects --window 50 | tail -2"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_stall" -gt 0 ] && [ "$all_stop" = "1" ]; then
    warn "   △ /chassis/state **仿真端整体停写** ${n_stall} 次（四流同停，已定性）—— 不算桥接故障"
    warn "     末次断流：T=${last_stall_ts:-（取不到）} age=${last_stall_age:-（取不到）}s"
    warn "     同一时间窗内四条流**同时**报超时：点云 ${n_lidar_to} 次 / 图像 ${n_vision_to} 次 /"
    warn "     /Odometry ${n_odom_to} 次 / /chassis/state ${n_stall} 次 ⇒ 最后到达时刻相差 <1s，**同源同停**。"
    warn "     定性：**仿真端停写**（CARLA 停 tick / edge link 关闭 / 本轮仿真已结束），"
    warn "     不是桥接单条流消费停顿、不是 QoS 丢包。⇒ V0.3.1 第二节「空洞来自桥接消费停顿」"
    warn "     据此**彻底否定**（V0.3.2 曾降级为「待取证」，V0.3.3 已定性）。"
    warn "     巡航是否真被掐死看另一条：暂停累计 ${n_paused} 次 × 3s 节流 ≈ $((n_paused * 3))s。"
    warn "     ⚠ 别再用未转义的 grep -c '[巡航] 已暂停' 数这条（BRE 字符类，恒不命中）。"
    warn "     时间窗复核（把 T=${last_stall_ts:-1796704621.686} 代入）："
    warn "       awk -F'[][]' -v T=\"\${T}\" '\$6>T-5 && \$6<T+5' $LOG_FILE | head -40"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_stall" -gt 0 ] && [ "$is_tail" = "1" ] && [ "$n_recover" -eq 0 ]; then
    warn "   △ /chassis/state **收尾断流** ${n_stall} 次 —— 不算「巡航被掐死」"
    warn "     末次断流：T=${last_stall_ts:-（取不到）} age=${last_stall_age:-（取不到）}s；"
    warn "     断流起点距此刻仅 ${tail_gap:-?}s（≤ ${tail_grace}s 收尾窗），且此后无 ESTOP → AUTO 恢复。"
    warn "     形态：断流窗口落在整轮最后几秒、之后整轮直接结束 ⇒ 更像**仿真端收尾停写 ego_state**"
    warn "     （CARLA 停 tick / edge link 关闭），而不是桥接消费随机停顿（后者会恢复、会打 SIL 链路异常心跳）。"
    warn "     ⚠ 本档未命中「四流同停」（点云 ${n_lidar_to} / 图像 ${n_vision_to} / /Odometry ${n_odom_to}），"
    warn "     形态**尚未定性**：跑下面时间窗日志确认是否也四流同停（同停即升为「仿真端整体停写」）。"
    warn "     巡航是否真被掐死看另一条：暂停累计 ${n_paused} 次 × 3s 节流 ≈ $((n_paused * 3))s。"
    warn "     取证收尾形态（把 T=${last_stall_ts:-1796704621.686} 代入）："
    warn "       awk -F'[][]' -v T=\"\${T}\" '\$6>T-5 && \$6<T+5' $LOG_FILE | head -40"
    warn "       grep -oE '\\[[0-9]{10}\\.[0-9]+\\]' $LOG_FILE | tr -d '[]' | tail -1   # 日志最后时刻"
    warn "       grep -nE 'SIL 链路|SIL 发现心跳|SIL 元数据|轮次待换|会话结束|断流|watchdog' $LOG_FILE | tail -40"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_stall" -gt 0 ]; then
    warn "   × /chassis/state 运行期断流 ${n_stall} 次 → ESTOP，巡航被掐死"
    warn "     sil_bridge 从 Kafka ego_state 流发 /chassis/state，秒级空洞会撞穿 chassis_timeout"
    warn "     （SIL 放宽到 4.0s）→ ESTOP → auto_mission mapping_paused_ → 巡航发零速。"
    warn "     车端无责：这是 SIL 链路/桥接消费问题，不是巡航参数或航点问题。"
    warn "     暂停累计 ${n_paused} 次 × 3s 节流 ≈ $((n_paused * 3))s 被掐死。"
    warn "     空洞口径（V0.3.1 更正：ros2 topic hz 不支持 --qos-profile，原两条命令跑不通）："
    warn "       本节点打的 age=…s 就是 RELIABLE 视角的最大空洞，直接与上一轮 BEST_EFFORT 的 age 比。"
    warn "       V0.2.21（BEST_EFFORT）4.016s/4.012s → V0.3.0（RELIABLE）4.085s：改 QoS 无改善，"
    warn "       ⇒ 不是 BEST_EFFORT 丢包。V0.3.3 已用时间窗日志把 2026-12-08 那轮定性为"
    warn "         **仿真端整体停写**（四流同停）；若本档出现且未见同停（点云 ${n_lidar_to} /"
    warn "         图像 ${n_vision_to} / /Odometry ${n_odom_to}），才继续按「桥接消费停顿」方向查。"
    warn "     取证桥接停顿（把断流那行的时间戳记为 T=${last_stall_ts:-?}）："
    warn "       grep -nE 'SIL 链路|SIL 发现心跳|SIL 元数据|watchdog|巡检' $LOG_FILE | tail -30"
    warn "       # 时间窗（V0.3.2 更正：awk -F'[][]' 下时间戳是 \$6，不是 \$2）："
    warn "       awk -F'[][]' -v T=\"\${T}\" '\$6>T-5 && \$6<T+5' $LOG_FILE | head -40"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_estop" -gt 0 ]; then
    warn "   × /emergency_stop 急停信号 ${n_estop} 次 → ESTOP"
    warn "     发布者只可能是 command_agent（平台指令）或 auto_mission（障碍物自触发）："
    warn "       ros2 topic info -v /estop ; ros2 topic echo /estop --once"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_fault" -gt 0 ]; then
    warn "   × 底盘故障 ${n_fault} 次 → ESTOP"
    warn "     ros2 topic echo /chassis/state --once   # 看 fault_code 与 vehicle_state"
    grep -n '模式切换' "$scan_file" 2>/dev/null | tail -6 | sed 's/^/     | /'
  elif [ "$n_nosession" -ge "$nosess_cnt_min" ] && [ -z "${sensor_age_s:-}" ]; then
    warn "   △ **SIL 无会话 ${n_nosession} 次（≥${nosess_cnt_min}）但取不到传感器 age** —— V0.3.3 档 1 判据失效"
    warn "     档 1 靠日志里的 传感器 age=…ms 折算 > ${nosess_thr}s 判「绑到已停写旧轮」；age 取不到时"
    warn "     dead_round 恒 0，本该报「本轮白跑」的一轮会静默滑到别的档。请人工确认："
    warn "       grep -nE 'SIL 链路|SIL 发现心跳' $LOG_FILE | tail -20"
    warn "       grep -oE '可见 [0-9]+ 轮' $LOG_FILE | tail -3        # 冻结 = 没新轮"
    warn "       grep -oE '订阅=carla\.[^,]*' $LOG_FILE | tail -1      # 订阅锁在哪个 sim_id"
    warn "       grep -nE '传感器 age' $LOG_FILE | tail -3             # 确认 age 字段是否真的没打"
    warn "     参考：15:27 白跑轮 = 40 条无会话 + age=10210s；16:34 正常轮 = 4 条（起栈头几秒）+ age 空。"
  elif [ "$n_vision_to" -ge "$perc_to_min" ] || [ "$n_lidar_to" -ge "$perc_to_min" ] \
       || [ "$n_depth_na" -ge "$depth_na_min" ]; then
    # V0.3.5：按**实际命中的条件**分支出证据，不再一律搬 16:34 那轮（本轮可能只是启动噪声）
    if [ "$n_vision_to" -ge "$perc_to_min" ] || [ "$n_lidar_to" -ge "$perc_to_min" ]; then
      warn "   △ **感知流大面积超时**（点云 ${n_lidar_to} / 彩色图像 ${n_vision_to} / 深度未就绪 ${n_depth_na}；阈值 ${perc_to_min}/${depth_na_min}）—— 车端无责"
      warn "     /chassis/state 未断流（${n_stall} 次）但感知已塌：2026-12-08 16:34 那轮仿真端 depth 已发 22 /"
      warn "     限流丢弃 1220（98%）⇒ 实测 0.0Hz、lidar 丢 68%、rgb 丢 79%，而 ego_state 丢 0（所以 ⑥ 打 ✓）。"
      warn "     先查仿真端：流表「限流丢弃」列 + 录制体积（那轮 4293 MB 并持续 PUT hunter-rosbag 上传平台）。"
      warn "     降载口径：EDGE_LINK_DEPTH_FPS / EDGE_LINK_MAX_RECORD_BYTES，改 .env 后必须重启 huntersim up。"
    else
      warn "   △ **深度链路未就绪**（深度未就绪 ${n_depth_na} 次 ≥ ${depth_na_min}；点云 ${n_lidar_to} / 图像 ${n_vision_to} 未达阈值 ${perc_to_min}）—— 车端无责"
      warn "     2026-12-08 17:07 那轮：运行期 depth 16.5Hz / rgb 15.8Hz / lidar 30.8Hz、录制仅 213 KB ⇒"
      warn "     上一版的降载建议有效；但**终态** depth 又掉到 0.0Hz（已发 22 / 限流丢 3978）、lidar 7.3Hz（丢 5755），"
      warn "     日志同段全是 slice uploaded / cloud upload ⇒ **rosbag 切片上传挤占**才是后半程塌方源。"
      warn "     取证：面板流表「已发送」vs「限流丢弃」的时间分布，与 uploader 日志时段对齐。"
    fi
    warn "     车端侧印证："
    warn "       ros2 topic hz /camera/color/image_raw --window 50 | tail -2"
    warn "       ros2 topic hz /camera/depth/image_rect_raw --window 50 | tail -2"
    warn "       ros2 topic hz /lidar_points --window 50 | tail -2"
    warn "       ros2 topic hz /perception/fused_objects --window 50 | tail -2"
    warn "     ⚠ depth 0Hz 会让 vision_perception 深度不可用 ⇒ /perception/fused_objects 可能只剩 lidar 目标。"
    warn "     ⚠ 别改 chassis_timeout / QoS / 航点参数：那条链（ego_state）本轮是健康的。"
    if [ "$tag" = "起栈后首判" ]; then
      warn "     ⚠ 这是「起栈后首判」，样本只有起栈后十几秒：起栈头几秒的 1~2 条「深度图未就绪」属启动噪声。"
      warn "       以「整轮结束终判」为准（V0.3.5 起深度判据已改为 ≥ ${depth_na_min} 条，单条噪声不再命中）。"
    fi
    warn "     ⚠ 车不动时先分清两条：ros2 topic echo /cmd_vel --once 看 linear.x ——"
    warn "       非 0 而车不动 ⇒ 仿真端（CARLA throttle/brake、场景 ego_brake 动作）；"
    warn "       明显小于 ③a 的巡航上限（如 0.20）⇒ 巡航在降速分支，取证："
    warn "       grep -nE '\[巡航\] 目标' $LOG_FILE | tail -5"
  else
    log "   ✓ 三种 ESTOP 来源均未出现：/chassis/state 未断流（**仅截至「${tag}」时刻**）"
    if [ "$n_vision_to" -gt 0 ] || [ "$n_lidar_to" -gt 0 ] || [ "$n_depth_na" -gt 0 ]; then
      warn "     ⚠ 感知流有超时但未达阈值（点云 ${n_lidar_to} / 图像 ${n_vision_to} / 深度未就绪 ${n_depth_na}；阈值 ${perc_to_min}/${depth_na_min}）："
      warn "       起栈头十几秒属正常启动噪声（「深度图未就绪」1~2 条尤属正常），终判再看；"
      warn "       持续偏高先查仿真端限流丢弃、录制体积与 rosbag 切片上传时段。"
    fi
  fi
  if [ -n "${cut_tmp:-}" ]; then
    rm -f "$cut_tmp" 2>/dev/null || true
  fi
}

# ---- ⑦ 车端数据处理明细（V0.3.6）----
# ⑥ 只能回答「有没有 ESTOP / 超时」，回答不了 SIL 最常问的那三问：
#   **某条流是根本没到车端、还是到了解不开、还是发出去没人订？**
# 于是 sil_bridge 每 10s 打一组自带固定前缀 `SIL 数据｜` 的明细行（收/发/丢、
# 窗口内最大到达间隔、距上次到达、ROS 订阅者数、下行帧与失败数）；⑦ 只做两件事：
# 把**最后一组**明细原样摊出来 + 按块内标记派生下一步动作。仍满足本脚本纪律：
# **只 tail 日志认锚点，不新增任何 ROS 话题/服务/消息。**
DETAIL_PREFIX="SIL 数据｜"

gate7_data_check() {
  local tag="${1:-未定时刻}"
  local tmp n_rows n_zero_pub n_unrecv n_sub0 n_down0 depth_line
  local n_warn depth_hz depth_low depth_sparse
  tmp="${TMPDIR:-/tmp}/hunter_sil_detail.$$"
  # awk 取**最后一组完整**明细行：进程还在写时最后一组可能只有窗口头几行（< 3 行），
  # 此时回落到上一组完整块，避免 ⑦ 只吐半截看不出结论。
  awk -v p="$DETAIL_PREFIX" '
    index($0, p) { cur = cur $0 "\n"; ncur++; next }
    { if (ncur > 0) { prev = cur; nprev = ncur; cur = ""; ncur = 0 } }
    END {
      if (ncur >= 3) printf "%s", cur
      else if (nprev > 0) printf "%s", prev
      else printf "%s", cur
    }
  ' "$LOG_FILE" >"$tmp" 2>/dev/null || true

  log "⑦ 车端数据处理明细（sil_bridge 的「${DETAIL_PREFIX}」块）［${tag}］"
  if [ ! -s "$tmp" ]; then
    rm -f "$tmp" 2>/dev/null || true
    warn "   △ 日志里没有明细块：桥接版本 < V0.3.6，或 sil_bridge_params.yaml 里 stream_detail_log=false"
    warn "     明细每 10s 一组，起栈后要等第一个窗口走完才出现（② 之后十几秒内看不到属正常）。"
    return 0
  fi
  tail -n "${HUNTER_SIL_DETAIL_LINES:-14}" "$tmp" | sed 's/^/     | /'
  n_rows="$(grep -c ' 收=' "$tmp" 2>/dev/null || true)"
  n_zero_pub="$(grep -c '到达但零发布' "$tmp" 2>/dev/null || true)"
  n_unrecv="$(grep -c '整场未收到帧' "$tmp" 2>/dev/null || true)"
  n_sub0="$(grep -cE ' (lidar|rgb|depth|imu|chassis|odom|lio_odom)=0' "$tmp" 2>/dev/null || true)"
  # 下行行是块内唯一含「帧=」的：其余行是「收=」/「发=」
  n_down0="$(grep -c '帧=0(' "$tmp" 2>/dev/null || true)"
  # V0.3.7：明细行自身带的 ⚠ 标记（「距上次到达超看门狗」/「本窗口无帧」等）原版绿灯不看，
  #   2026-12-15 现场 7 行里 2 行 ⚠（彩色图 562ms / 深度图 6137ms）而 ⑦ 仍打 ✓ ⇒ 自相矛盾。
  n_warn="$(grep -c '⚠' "$tmp" 2>/dev/null || true)"
  depth_line="$(grep ' 深度图 ' "$tmp" 2>/dev/null | tail -n 1)"
  depth_hz="$(printf '%s\n' "$depth_line" | sed -n 's/.*收=[0-9]*(\([0-9.][0-9.]*\)Hz).*/\1/p')"
  depth_low=""
  depth_sparse=""
  if [ -n "${depth_hz:-}" ] && awk -v h="$depth_hz" 'BEGIN{ exit !(h < 1.0) }'; then
    depth_low=1
  fi
  : "${n_rows:=0}" "${n_zero_pub:=0}" "${n_unrecv:=0}" "${n_sub0:=0}" "${n_down0:=0}" "${n_warn:=0}"
  : "${depth_hz:=}"
  rm -f "$tmp" 2>/dev/null || true
  # V0.5.3：深度 <1Hz 不再一律判稀疏。只有明细带 ⚠（超看门狗/本窗口无帧）或「整场未收到帧」
  #   才算真异常（depth_sparse=1 阻断绿灯）；收=发、无 ⚠ 的低频档只提示不阻断。
  if [ -n "${depth_low:-}" ] && { [ "$n_warn" -gt 0 ] || [ "$n_unrecv" -gt 0 ]; }; then
    depth_sparse=1
  fi

  if [ "$n_unrecv" -gt 0 ]; then
    warn "   × ${n_unrecv} 条流「整场未收到帧」⇒ 仿真端没发（或本轮已停写），不是车端问题"
    warn "     先看面板该流「已发送」是否在涨；不涨就查仿真端 EDGE_LINK_*FPS / 限流丢弃 / 录制上传带宽。"
  fi
  if [ "$n_zero_pub" -gt 0 ]; then
    warn "   × ${n_zero_pub} 条流「到达但零发布」⇒ 帧到了车端但解码/尺寸校验失败（车端问题）"
    warn "     看同块「丢弃明细」的原因串：深度尺寸不符 / JPEG 解不开 / JSON 非法 / 点云字节布局不符。"
    warn "     取证：grep -E 'SIL 上行帧丢弃' $LOG_FILE | tail -10"
  fi
  if [ "$n_sub0" -gt 0 ]; then
    warn "   × ROS 订阅者出现 0：帧发出去了但下游没接（感知节点崩/未起/话题名不符）"
    warn "     ros2 node list ; ros2 topic info -v /lidar_points"
  fi
  if [ "$n_down0" -gt 0 ]; then
    warn "   △ 本窗口下行 0 帧：/cmd_vel 无发布者（巡航未启动 / 已停 / 被安全闸掐断）"
    warn "     与 ④ 对照：④ 有 20Hz 而这里 0 ⇒ 两窗口错位；④ 也 0 ⇒ 上游压根没发。"
  fi
  if [ -n "${depth_line:-}" ]; then
    log "   · 深度图抽样：${depth_line#*深度图 }"
  fi
  if [ "$n_warn" -gt 0 ]; then
    warn "   △ 明细块内有 ${n_warn} 行带 ⚠ 标记（上面逐行有标记的即问题流）"
    warn "     「距上次到达超看门狗」已按每流周期判定：阈值 = max(1000ms, 3×周期)，低频流不再按 500ms 误判"
    warn "     「本窗口无帧」= 该流本窗口一帧未到；看整轮终判是否持续。"
    warn "     取证：grep 'SIL 数据｜' $LOG_FILE | tail -20"
  fi
  if [ -n "${depth_sparse:-}" ]; then
    warn "   △ 深度图实测仅 ${depth_hz}Hz（< 1Hz，且明细有 ⚠ 或整场未收到帧）：vision_perception 基本拿不到深度"
    warn "     先查仿真端：EDGE_LINK_DEPTH_FPS（0.1≈关闭，先提到 1 再看面板流表实际 Hz / 限流丢弃）、"
    warn "     录制体积与 rosbag 切片上传时段；改 .env 后必须重启 huntersim up。"
  elif [ -n "${depth_low:-}" ]; then
    log "   · 深度图实测 ${depth_hz}Hz（低频档正常：收发一致、明细无 ⚠/无未收到帧，不再视为稀疏异常）"
    log "     如需更高深度频率：调仿真端 EDGE_LINK_DEPTH_FPS，改 .env 后重启 huntersim up。"
  fi
  if [ "$n_zero_pub" -eq 0 ] && [ "$n_unrecv" -eq 0 ] \
     && [ "$n_sub0" -eq 0 ] && [ "$n_down0" -eq 0 ] \
     && [ "$n_warn" -eq 0 ] && [ -z "${depth_sparse:-}" ]; then
    log "   ✓ ${n_rows} 条流均有收有发、下游有人接、下行有帧（明细块无 ⚠ 标记，深度实测 ${depth_hz:-?}Hz）"
  fi
  log "   · 明细每 stream_detail_interval_s（默认 10s）一组；整轮终判看桥接退出前最后一组。"
  return 0
}

# ---- ① 起栈（后台，日志进文件；本脚本负责编排与收尾）----
# shellcheck disable=SC2086
ros2 launch hunter_bringup hunter_sil.launch.py ${HUNTER_SIL_EXTRA_ARGS:-} \
  > "$LOG_FILE" 2>&1 &
LAUNCH_PID=$!

cleanup() {
  # V0.5.1（L4）：临时文件兜底清理——原 round_log 只在 arm_and_verify 正常路径 rm，
  #   die / Ctrl-C（INT/TERM trap → exit 130 → EXIT trap）会遗留 /tmp/hunter_sil_*。
  #   必须在下面任何 early return（systemd 单元在跑 / 已无桥接进程）之前执行。
  rm -f "${TMPDIR:-/tmp}/hunter_sil_round.$$.log" \
        "${TMPDIR:-/tmp}/hunter_sil_gate6.$$" \
        "${TMPDIR:-/tmp}/hunter_sil_detail.$$" 2>/dev/null || true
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
trap 'gate6_link_check "中断收尾"; gate7_data_check "中断收尾"; exit 130' INT TERM

sleep 3
kill -0 "$LAUNCH_PID" 2>/dev/null || { tail -n 40 "$LOG_FILE"; die "ros2 launch 启动即退出（上面是日志尾部）" ; }
if [ "$do_arm" -eq 1 ]; then
  log "① 栈已起（pid=$LAUNCH_PID），常驻待命：不设超时等待，随时接收仿真端下发的新场景"
  log "   会话建立后自动发起巡航（桥接 auto_start_cruise 先行，脚本兜底不双发）"
else
  log "① 栈已起（pid=$LAUNCH_PID），常驻待命：不设超时等待（--no-arm：不自动发起巡航）"
fi

# ---- ② 单会话编排：自动巡航 + 四道验收（每次新「SIL 会话开始：」锚点调用一次）----
arm_and_verify() {
  local sim_line="$1"
  local sim_id map_id armed=0 bridge_armed=0 i=1 out svc_rc died_line started_line
  local node_speed="" file_speed="" want_speed="" TEMPLATE_YAML=""
  local cand pkg_prefix fix_list f expr hz_out bs
  local round_log="" rnd_ln=""
  sim_id="$(printf '%s' "$sim_line" | sed -n 's/.*sim_id=\([^[:space:]]*\).*/\1/p')"
  map_id="$(printf '%s' "$sim_line" | sed -n 's/.*[[:space:]]map=\([^[:space:]]*\).*/\1/p')"

  # 当轮日志切片（V0.4.1）：自最后一个「SIL 会话开始：sim_id=<当轮>」起。
  #   ⚠ 不可再对整份 $LOG_FILE 做 ③/③a/⑤b 的 grep：长驻脚本跨多轮，旧轮的
  #   `自动巡航已启动` / `SIL 自动巡航…成功` 行会让判据恒真（2026-12-16 现场：
  #   桥接客户端 120/120 超时，脚本却每轮打印「③ 巡航已发起（桥接自动巡航）」）。
  #   V0.5.0：切片必须**每次判据前重新 tail**——日志在 ③/③a 的等待循环期间仍在增长，
  #   一次性快照看不到之后写入的巡航行（2026-12-17 实测 ③a 假阴性根因）。
  round_log="${TMPDIR:-/tmp}/hunter_sil_round.$$.log"
  round_slice() {
    if [ -n "${rnd_ln:-}" ]; then
      tail -n +"$rnd_ln" "$LOG_FILE" >"$round_log" 2>/dev/null || : >"$round_log"
    else
      : >"$round_log"
    fi
  }
  rnd_ln="$(grep -nF "SIL 会话开始：sim_id=${sim_id}" "$LOG_FILE" 2>/dev/null \
    | tail -n 1 | cut -d: -f1)"
  round_slice

  # ---- ③ 自动发起巡航（把仿真端的 30s 首帧控制窗口从人工时机中解耦）----
  if [ "$do_arm" -eq 1 ]; then
    log "   ${ARM_DELAY}s 后发起 mapping 巡航（sim_id=${sim_id:-?}）…"
    sleep "$ARM_DELAY"
    # V0.3.9：桥接 auto_start_cruise 已开启时它会自行调用 start_mapping_cruise（锚点：
    #   「SIL 自动巡航已排队」/「SIL 自动巡航：调用 … 成功」）。先等它落地，成功则
    #   不重复调用，避免双发 start；未开启或失败时由脚本兜底重试。
    bridge_armed=0
    # V0.4.1：判据只认**当轮切片**里桥接自己打的排队/成功行，且成功行必须带当轮
    #   sim_id。原 `grep -q "自动巡航已启动"`（auto_mission 的输出）分支已删——
    #   它让 bridge_armed 恒 1，兜底 ros2 service call 从未执行（2026-12-16 现场）。
    round_slice
    if grep -qE "SIL 自动巡航已排队|SIL 自动巡航：调用 .* 成功" "$round_log" 2>/dev/null; then
      for _ in $(seq 1 16); do
        round_slice
        if grep -E "SIL 自动巡航：调用 .* 成功" "$round_log" 2>/dev/null | tail -n 1 \
            | grep -q "sim_id=${sim_id}"; then
          bridge_armed=1; break
        fi
        # V0.5.6：桥接日志行尚未落盘/未随 launch 日志透出时，但当轮切片里已有
        #   auto_mission 的「自动巡航已启动」= 巡航实际已生效，同样算已 arm，
        #   避免脚本兜底 `ros2 service call` 再发一次 start（现场双发重调起点）。
        if grep -q "自动巡航已启动" "$round_log" 2>/dev/null; then
          bridge_armed=1; break
        fi
        sleep 0.5
      done
    fi
    if [ "$bridge_armed" -eq 1 ]; then
      armed=1
      log "③ 巡航已发起（桥接自动巡航，sim_id=${sim_id}）"
    else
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
    fi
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
    # V0.4.1：取当轮切片里的**最后一条**（原 `grep -m1` 对全日志取首条 = 首轮旧行）
    # V0.5.0：grep 前刷新切片（一次快照看不到等待期间写入的「自动巡航已启动」）
    round_slice
    started_line="$(grep '自动巡航已启动' "$round_log" 2>/dev/null | tail -n 1 || true)"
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
  if [ -n "$map_id" ] && [ -f "/etc/hunter/sil_waypoints.d/sil_waypoints_${map_id}.yaml" ]; then
    fix_list="/etc/hunter/sil_waypoints.d/sil_waypoints_${map_id}.yaml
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
      round_slice
      node_speed="$(grep '自动巡航已启动' "$round_log" 2>/dev/null | tail -n 1 \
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

# ---- ⑥ 起栈后首判（整轮正常结束与 Ctrl+C 中断收尾还会各判一次，见 gate6_link_check）----
  gate6_link_check "起栈后首判"
  # ---- ⑦ 车端数据处理明细：此时通常只有 1 个窗口，属正常（V0.3.6）----
  gate7_data_check "起栈后首判"
  rm -f "$round_log" 2>/dev/null || true
}

log "════ 编排完成：栈由本脚本托管（日志见 $LOG_FILE，Ctrl+C 优雅退出）════"
log "车端已常驻待命：不设超时等待，仿真端随时下发场景即可自动接入 + 自动巡航"
log "后续手动命令："
log "  启动/重启巡航  ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger"
log "  停止巡航      ros2 service call /auto_mission/stop_mapping_cruise std_srvs/srv/Trigger"
log "  跟踪日志      tail -f $LOG_FILE"

# ---- ② 常驻待命主循环（V0.3.9：不设超时等待，随时接收仿真端下发的新场景）----
# 旧版 ⓪ 等当轮 300s + ② 等会话 300s，超时即 die；本版起栈即待命，主循环监听
# 新「SIL 会话开始：sim_id=」锚点，每出现一次新会话就执行一轮 arm_and_verify。
# 无会话时每 30s 打一条待命心跳（附桥接「SIL 待命：」/「SIL 链路：无会话」最新行）。
last_arm_ln=0
old_round_warned=0
last_beat_ts="$(date +%s)"
if [ "$do_wait_round" -eq 1 ]; then
  waited=0
  while [ "$waited" -lt "$BOOT_TIMEOUT" ]; do
    grep -q "SIL 会话开始：" "$LOG_FILE" 2>/dev/null && break
    kill -0 "$LAUNCH_PID" 2>/dev/null || { tail -n 40 "$LOG_FILE"; die "等待会话期间 ros2 launch 退出"; }
    sleep 1
    waited=$((waited + 1))
  done
  grep -q "SIL 会话开始：" "$LOG_FILE" 2>/dev/null \
    || die "未建立 SIL 会话（--wait-round 超时 ${BOOT_TIMEOUT}s）：① 仿真实例在做「真 SIL」且当轮 carla.{sim_id}.edge_sensor 已创建；② pgrep -af sil_bridge 只应有一个" 2
fi
while kill -0 "$LAUNCH_PID" 2>/dev/null; do
    anchor_ln="$(grep -n "SIL 会话开始：sim_id=" "$LOG_FILE" 2>/dev/null | tail -n 1 | cut -d: -f1)"
    if [ -n "${anchor_ln:-}" ] && [ "$anchor_ln" -gt "$last_arm_ln" ]; then
      sim_line="$(sed -n "${anchor_ln}p" "$LOG_FILE")"
      last_arm_ln="$anchor_ln"
      old_round_warned=0
      log "② 会话已建立：${sim_line#*SIL 会话开始：}"
      arm_and_verify "$sim_line"
      last_beat_ts="$(date +%s)"
      continue
    fi
    # V0.5.3：当前会话态由日志里最后一条「会话开始/会话结束」判定；旧轮警示只在待命态（首次
    #   会话前）报一次，避免 ②/⑦ 之后仍把启动期「SIL 旧轮警示」拖出来误喊「继续待命」。
    session_marker="$(grep -E 'SIL 会话开始：sim_id=|SIL 会话结束：sim_id=' "$LOG_FILE" 2>/dev/null | tail -n 1 || true)"
    active_sim=""
    case "$session_marker" in
      *"SIL 会话开始：sim_id="*)
        active_sim="$(printf '%s' "$session_marker" | sed -n 's/.*sim_id=\([^[:space:]]*\).*/\1/p')"
        ;;
    esac
    if [ "$old_round_warned" -eq 0 ] && [ -z "$active_sim" ] && [ "$last_arm_ln" -eq 0 ] \
       && grep -q "SIL 旧轮警示" "$LOG_FILE" 2>/dev/null; then
      old_round_warned=1
      warn "桥接先绑到了旧轮（见日志「SIL 旧轮警示」）：巡检会自行收敛到当轮，继续待命"
    fi
    now_ts="$(date +%s)"
    if [ "$((now_ts - last_beat_ts))" -ge 30 ]; then
      last_beat_ts="$now_ts"
      if [ -n "$active_sim" ]; then
        # V0.5.3：运行态心跳（不再误打「待命」），只回贴当轮锚点之后的链路行。
        log "⏳ SIL 运行中：已接入 sim_id=${active_sim}（launch pid=$LAUNCH_PID），等待本轮结束或仿真端下发新场景"
        beat_from="$last_arm_ln"
        [ "$beat_from" -le 0 ] && beat_from=1
        beat_line="$(tail -n +"$beat_from" "$LOG_FILE" 2>/dev/null | grep -E 'SIL 链路：sim_id=' | tail -n 1 || true)"
        [ -n "$beat_line" ] && log "   $beat_line"
      else
        log "⏳ SIL 待命：栈已就绪（launch pid=$LAUNCH_PID），随时接收仿真端下发的新场景，不设超时等待"
        # V0.5.3：待命态只回贴当轮锚点（或近期）窗口的桥接行，避免贴出旧轮「无会话 巡检 #N」旧行。
        beat_from="$last_arm_ln"
        [ "$beat_from" -le 0 ] && beat_from=1
        beat_line="$(tail -n +"$beat_from" "$LOG_FILE" 2>/dev/null | grep -E 'SIL 待命：|SIL 链路：无会话' | tail -n 1 || true)"
        [ -n "$beat_line" ] && log "   $beat_line"
      fi
    fi
    sleep 1
  done

if [ "$last_arm_ln" -eq 0 ]; then
  warn "ros2 launch 退出前未收到任何「SIL 会话开始：」帧；日志尾部："
  tail -n 30 "$LOG_FILE"
fi
wait "$LAUNCH_PID"
rc=$?
trap - INT TERM
# V0.3.1：整轮正常结束后再判一次 ⑥——原版只在起栈后 ~15s 判，断流多发生在 3~4 分钟后。
gate6_link_check "整轮结束终判"
gate7_data_check "整轮结束终判"
log "ros2 launch 已退出（rc=$rc）"
exit "$rc"
