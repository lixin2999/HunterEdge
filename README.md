# HunterEdge 自动驾驶车载系统 — 开发指南

> **项目**：HunterEdge 自动驾驶车载系统
> **文档版本**：V2.72（开发指南，对应软件基线 **V0.5.7**）：**V0.5.7 `auto_mission` 构建修复（`CMakeLists.txt` 的 `launch` 目录改条件安装，修 `colcon build --symlink-install` install 阶段 `ament_cmake_symlink_install_directory() can't find .../auto_mission/launch` 致命失败；纯构建修复，无运行时行为/接口变更，配套基线不变 HunterCore V1.30.6 / HunterSim V3.12.9）**——① **根因**：`src/auto_mission/CMakeLists.txt` 的 `install(DIRECTORY launch config ...)` 要求 `src/auto_mission/launch` 存在，但该目录从未被 git 跟踪（本包无自带 launch，启动编排在 `hunter_bringup/launch`），干净重编必失败；② **修法**：`config` 保持必装，`launch` 改 `if(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/launch)` 条件安装（兼容现场自建未跟踪 launch）；③ **无代码/参数/话题变更**，单测基线保持 251 passed。**上一版 V0.5.6（文档 V2.71）**：**V0.5.6 真 SIL「走一步停一步」与「行人过后胡乱行驶」全量修复车端侧（重流异步发布 `async_heavy_publish`、`auto_mission` 完成态幂等+不可达航点脱困+stop 清完成态、`hunter_sil_up.sh` ③ 接受自动巡航已启动；配套 HunterCore V1.30.6 / HunterSim V3.12.9）**——① **重流异步发布（`sil_bridge_agent.py` / `sil_bridge_params.yaml`）**：`DEFAULT_CONFIG` 新增 `async_heavy_publish: false`（部署 YAML 置 `true`），lidar/rgb/depth 的 decode+publish 移入独立 worker 线程（`heavy_publish_loop`，thread-local `_stamp` 帧时钟），消费线程仅保留入槽/限频/`note_sensor`（控制帧 `sim_ts` 不再被重流 decode+publish 阻塞冻结）；同流覆盖计入 `异步发布覆盖` 丢弃（`telemetry.note_drop` + `session.note_drop`）；② **`auto_mission` 完成态幂等与脱困（`auto_mission_node.{hpp,cpp}`）**：`startCruiseCallback` 在完成态 + 同航点重复调用幂等返回 success 不重启巡航；`stopCruiseCallback` 无 active 时也清完成态（返「完成态已清除（可重新 start_mapping_cruise 从头跑）」）；`cruiseControlStep` 航点不可达（`aerr>60°` 且 `dist<min_turn_radius`）或 stall 超 `cruise_stall_timeout_s_`（默认 8.0s）跳过航点、末点则完成停车（修行人后绕最小转弯圆原地打转）；③ **脚本判读（`hunter_sil_up.sh`）**：③ 等待循环新增接受当轮日志「自动巡航已启动」判为桥接成功（不兜底双发 start）；④ 单测 246→251 passed（`test_sil_bridge_node.py` +5 `async_heavy_publish`）。**上一版 V0.5.5（文档 V2.70）**：**V0.5.5 真 SIL「车辆不停左右转向、无法沿车道直行」全量修复车端侧（时钟权威 ego_state + 混钟门控、空闪巡检指数退避、`CRUISE_PARAMS` 横向保守化、`auto_mission` 航向 P+D 与无会话不发 `/cmd_vel`；配套 HunterCore V1.30.5 / HunterSim V3.12.8）**——① **时钟权威（`session.py`）**：新增 `_ego_sim_ts` 与 `_CLOCK_MIX_GUARD_S=5.0`，`ego_state` 帧 `sim_ts` 直接刷新权威并推进，boot 帧只做种子、换会话重置；`note_sensor()` 返回 `bool`，非 `ego_state` 流偏差 >5s 时返回 `False` 且不推进计时/步序；`on_message` 仅在 `clock_ok` 时推进 `/clock`（否则沿用 `session.sim_ts`）；② **空闲巡检退避（`sil_bridge_agent.py` / `sil_bridge_params.yaml`）**：新增 `idle_discovery_interval_s: 60.0`，无会话时 wait 指数翻倍封顶，`session.active` 时回基础间隔（不再空转刷日志）；③ **`CRUISE_PARAMS` 保守化（`sil_waypoints.py` / `gen_sil_waypoints.py` / `sil_waypoints.example.yaml`）**：`cruise_max_speed` 1.2→1.0、`cruise_turn_speed` 0.8→0.6、新增 `cruise_reach_dist` 0.6 / `cruise_brake_dist` 2.0、`cruise_kp_yaw` 1.2→0.6、新增 `cruise_kd_yaw` 0.4、`cruise_max_yaw_rate` 0.5→0.35、`cruise_yaw_slow_deg` 45→25、`cruise_min_turn_radius` 1.9→4.0；④ **`auto_mission`（C++）**：新增参数 `cruise_kd_yaw`（默认 0.0=实车行为不变）+ 航向 P+D 控制律（dt 限幅 `[1e-3, 1.0]s`）；无会话且 `/Odometry` 超时不再持续发零速 `/cmd_vel`（30s 限频 INFO，断流只补一帧零速）；⑤ 单测 **238→246 passed**（+4 时钟契约 +3 discovery 退避 +1 混钟门控，原 `cruise_max_speed` 断言 1.2→1.0）。**未闭环**：本机 Windows 无 ROS2/colcon，`colcon build sil_bridge_agent auto_mission` 与实机复测待 Jetson。**上一版 V2.69（开发指南，对应软件基线 **V0.5.4**）：**V0.5.4 真 SIL 闭环修复车端侧（boot 帧按 ego 出生车道下发航点 + 车端翻系落盘/校验/回退；配套 HunterCore V1.30.4 / HunterSim V3.12.4）**——① **新增 `sil_waypoints.py`**：解析 boot 帧 `meta.waypoints`（CARLA 系 `{x,y,z,yaw}`，≤32 点，非法条目剔除并截断）、校验（首点距 ego 出生位姿 >0.30m、相邻间距 ≥2m）、翻到 ROS 系（`position=(x,-y,z)`、`yaw=-yaw`，负零归一为 `0.0000`/`0.00`）并渲染为 `auto_mission` 约定 YAML（含 13 项 `CRUISE_PARAMS`）；② **`sil_bridge_agent.py` 新增 `_apply_boot_waypoints()`**：boot 帧 `meta.waypoints` 非空时优先装载写入活动航点文件（日志锚点 `boot 航点已装载：沿 ego 出生车道 N 点…`），缺省/校验失败/写入失败时回退 `_apply_map_waypoints()` 静态 `sil_waypoints_<map>.yaml`（旧链路不变）；③ **`gen_sil_waypoints.py`**：`CRUISE_PARAMS` 抽为单一事实源供 `sil_waypoints.py` 复用（生成产物逐字不变）；④ 单测 **229→238 passed**（新增 `test_v054_boot_waypoints.py` 7 条 + `test_sil_bridge_node.py` 2 条节点级）。**未闭环**：本机 Windows 无 ROS2/colcon，需 Jetson `colcon build sil_bridge_agent` 与实机复测。**上一版 V2.68（开发指南，对应软件基线 **V0.5.3**）：**V0.5.3 现场真 SIL 脚本判读修复（`hunter_sil_up.sh` 三处，无桥接/消息/契约变更；配套 HunterCore V1.30.3 / HunterSim V3.12.3）**——① **旧轮警示只在待命态报一次**：主循环按「最后一条 `SIL 会话开始/结束` 标记」判定会话态，旧轮警示只在首次会话前（待命态）报一次，不再在 ②/⑦ 之后把启动期「SIL 旧轮警示」拖出来误喊「继续待命」；② **30s 心跳按会话态分支**：运行态打 `⏳ SIL 运行中：已接入 sim_id=…` 并只回贴当轮锚点之后的 `SIL 链路：sim_id=` 行，待命态只回贴当轮锚点/近期窗口的 `SIL 待命：|SIL 链路：无会话` 行（不再 `tail -n 300` 贴出旧轮「无会话 巡检 #N」乱序旧行）；③ **⑦ 深度 <1Hz 不再一律判稀疏**：只有明细带 `⚠`（超看门狗/本窗口无帧）或整场未收到帧才告警并阻断绿灯，收=发、明细无 `⚠` 的低频档（如 `depth 0.5Hz`）只做温和提示。**未闭环**：本机无 bash/ROS2，`bash -n` 未跑、实机待验（以 Python 静态校验 LF/关键字平衡代验）。**上一版 V2.67（开发指南，对应软件基线 **V0.5.2**）：**V0.5.2 现场真 SIL 三端闭环整改（车端时钟/步序单调取大 + 流到达阈值按实测频率自适应，配套 HunterCore V1.30.2 / HunterSim V3.12.2）**——① **时钟/步序单调（`session.py`）**：`SessionState` 的 `_last_sim_ts` 与 `_last_step_id` 在 boot 帧与 `note_sensor()` 改**单调取大**（多流并发乱序到达 / 重发 boot 时旧帧不再回退已见值），控制回传帧透传的 `sim_ts`/`step_id` 不再倒退，仿真端帧屏障（HunterSim V3.12.2 非阻塞 + 默认 10 步容忍窗口）与时钟监测不再误判滞后；② **流到达阈值自适应（`sil_bridge_agent.py`）**：`_stream_age_limit_ms(stream, watchdog_ms, observed_hz=0.0)` 取 `min(标称 fps, 窗口实测 hz)` 作有效频率（仅窗口收到 ≥2 帧时采信实测，防稀疏误放大），`SIL 数据｜` 明细「距上次到达超看门狗」随仿真端实际下行节奏放大阈值（建图轮 depth 上行 1Hz 不再每窗误报 ⚠）；**`watchdog_ms` 保持 500ms 不变**（与 `safety_guard` 停车安全语义同口径）；③ **单测 225→229 passed**（`test_clock_contract.py` +2 条单调性用例、`test_sil_bridge_node.py` +2 条流阈值自适应用例）。详见 §15.7/§15.8/§15.9 与 release.md V0.5.2。**未闭环**：本机无 bash/ROS2，`bash -n`、车端 colcon 重编与实机验证待执行。**上一版 V2.66（开发指南，对应软件基线 **V0.5.1**）：**V0.5.1 三端设计审查整改（L2 控制帧 `quality` 1Hz 节流 + L4 启动时钟纪律自检与脚本临时文件兜底，配套 HunterCore V1.30.1 / HunterSim V3.12.1）**——① **L2**：`sil_bridge` 控制回传帧 `quality` 快照改按 1Hz 节流携带（常量 `QUALITY_SEND_INTERVAL_S = 1.0`，`SessionState(quality_interval_s=...)`）：**首次控制帧与 stop 零速收尾帧必带**，其余帧距上次不足 1s 省略 `quality` 键（快照为累计值，仿真端 latest-wins 保留最近一次，降频不丢计数）；换会话重置计时，`quality_interval_s<=0` 退回逐帧携带；② **L4**：`sil_bridge_agent.run()` 在 `init_ros()` 后做启动时钟纪律自检 `_check_clock_discipline()`——`sil_clock_source=sim` 但 `use_sim_time=false` 且环境变量 `HUNTER_SIL_CLOCK_SOURCE!=sim`（即未走 `hunter_sil.launch.py` 注入、直接改 YAML 或单起桥接）时打 WARN「时钟自检：…请改用 `ros2 launch hunter_bringup hunter_sil.launch.py sil_clock_source:=sim`」（正常 launch 路径、wall 档、`use_sim_time=true` 均不告警）；`hunter_sil_up.sh` 的 `cleanup` 开头兜底删除 `/tmp/hunter_sil_round.$$.log`、`/tmp/hunter_sil_gate6.$$`、`/tmp/hunter_sil_detail.$$`；③ **单测 217→225 passed**（新增 `test_v050_clock_quality.py` 4 条 L2 + `test_sil_bridge_node.py` 4 条 L4，含 caplog 兼容 fixture）。详见 §15.7 / §15.8 与 release.md V0.5.1。**未闭环**：本机无 bash/ROS2，`bash -n hunter_sil_up.sh`、车端 colcon 重编与 L2/L4 实机验证待执行。**上一版 V2.65（开发指南，对应软件基线 **V0.5.0**）：**V0.5.0 SIL 三端闭环阶段 2——车端时钟中继与链路质量（E-A/E-B，配套 HunterCore V1.30.0 / HunterSim V3.12.0）**——① **E-A `/clock` 中继 + 双档时钟源**：`sil_bridge_agent` 新增 `sil_clock_source`（`wall` 默认 / `sim`）与 `clock_topic`（默认 `/clock`）；`sim` 档从上行信封 `sim_ts` 推进发布 `rosgraph_msgs/Clock`（best-effort + keep_last depth 1，20Hz 线程 `sil-clock`；信封停滞超 `watchdog_ms` 停发、单调不倒退、换会话 reset），`_stamp()` 同步用信封 `sim_ts`（等价 `use_sim_time=true`）；`hunter_sil.launch.py` 新增 `sil_clock_source:=wall|sim`（默认 wall），`sim` 档统一给 description/perception/decision_making/data_agent/command_agent/health_monitor 注入 `use_sim_time:=true`（子 launch 均显式声明该参数）并打印时钟纪律横幅；`sil_bridge.launch.py` 新增 `clock_source`（经环境变量 `HUNTER_SIL_CLOCK_SOURCE` 注入，空串沿用 YAML）。② **E-B 控制帧 `quality` 字段**：`edge_control` 控制帧新增可选 `quality` 对象（严格对齐 HunterCore `carla_edge_control.schema.json`：`recv` 五流 `recv/drop/seq_gaps`、`last_sim_ts`、`clock_stalled_ms`），缺省不写键（旧键集兼容）；传感器帧 `step_id` 支持 `meta.step_id` 回退（HunterSim V3.12.0 信封契约）。③ **单测 195→217 passed**（新增 `test_v050_clock_quality.py` 17 条 + 节点级 `/clock`/quality 用例）。详见 §15.7 / §15.8 与 release.md V0.5.0。**上一版 V2.64（开发指南，对应软件基线 **V0.4.1**）：**V0.4.1 SIL 现场回归收口（2026-12-16 现场四轮联调）**——① **sil_bridge 时钟域回退墙钟（修 V0.4.0 回归）**：`use_sim_time` 默认改回 **false**（`DEFAULT_CONFIG` + `sil_bridge_params.yaml`），`_stamp()` 默认墙钟；V0.4.0 只把桥接切成信封 `sim_ts`（仿真经过秒）而全栈其余节点固定墙钟 → `sensor_fusion` 用 `now()`（墙钟 epoch）减 sim 秒戳恒超时 → `/perception/fused_objects` 零发布 → auto_mission 判感知超时停车（现场实证 `/lidar_points` stamp `sec:6.63`）；仅当仿真端发布 `/clock` 且全链路 `use_sim_time=true` 时才可显式开启（控制帧 `sim_ts/step_id` 透传不受影响）；② **自动巡航 client 回调组隔离 + 重试节流**：client 挂独立 `ReentrantCallbackGroup`（与 `/cmd_vel` 默认互斥组隔离）；`_tick_auto_start` 重试间隔从阻塞调用返回后起算（旧版 `now + interval` 被 5s 超时甩在过去 → 5.2s 连打 30 次≈157s 烧光整轮）；③ **`hunter_sil_up.sh` 当轮日志切片**：③/③a/⑤b 只在自最后一个 `SIL 会话开始：sim_id=<当轮>` 起的切片内 grep，删全日志 `grep -q "自动巡航已启动"` 假阳性分支（旧版让 `bridge_armed` 恒 1，兜底 `ros2 service call` 从未执行）；④ **`auto_mission` `start_mapping_cruise` 幂等**：已在巡航且航点未变时保持 `current_wp_idx_`/`cruise_obstacle_wait_`（不再每次成功把车拖回起点）；⑤ 单测 195 passed（新增默认墙钟守卫/回调组/重试 due 计入阻塞耗时）。**未闭环**：车端重编与现场重跑验证；`vision_perception` 零帧（lifecycle 未激活/TensorRT 引擎）另列独立条目。详见 §15.7 / §15.9 与 release.md V0.4.1。**上一版 V2.63（开发指南，对应软件基线 **V0.4.0**）：**V0.4.0 SIL/VIL 三端统一闭环（配套 HunterCore V1.29.0 / HunterSim V3.11.0 契约）**——① **sil_bridge V0.2.0 统一时钟**：ROS stamp 默认改用信封 `sim_ts`（`use_sim_time: true` 默认翻转，无 sim_ts 自动回退墙钟），控制帧增 `sim_ts/step_id`，boot 解析 `run_id/calib_version/seed` 打「SIL 会话溯源」；② **新增 vil_guard_agent V0.1.0**：消费 `carla.{sim_id}.vil_constraint` → `/safety/virtual_constraint`（std_msgs/String JSON，**不新增自定义消息**），vehicle_id + 会话绑定 + seq 去重 latest-wins + ttl 过期，fail-open 空约束；③ **safety_guard V0.1.19 唯一仲裁点**：`enable_virtual_constraint=false` 默认关，虚拟限速与 `max_linear_vel` 取 min（封顶 `virtual_speed_limit_max=0.5`）、危险区按距离滞环分级 `VIRTUAL_SLOWDOWN/VIRTUAL_STOP`，优先级 **ESTOP > 碰撞闸 > 虚拟约束 > 地图围栏**，超时 fail-open 记 WARN；④ **data_agent telemetry 增可选 safety 段**（`/safety/state` + `/safety/virtual_constraint`，未收到整段省略）供 vil-forwarder 回灌仿真端孪生体；⑤ **测试加固**：sil/vil 两测试文件假模块注入改逐用例 autouse 重注（修合跑污染）、限频用例显式 frame_ts、rediscover 注入零延迟探针缝。**默认双开关（车端 `enable_virtual_constraint` / 仿真端 `VIL_CONSTRAINT_ENABLED` 均 false），实车安全语义零变化**。验证：239 passed（含 vil_guard 43 条）+ flake8 E/W/F 0 告警；两个 C++ gtest 待车端 colcon。详见 §15.7 / §15.12 与 release.md V0.4.0。**上一版 V2.62（开发指南，对应软件基线 **V0.3.9**）：**V0.3.9 车端 SIL 常驻待命（不做超时等待）+ 新场景自动接入 + 会话 boot 自动巡航 + 可选 rosbag2 录制（`record_bag`）；跨仓 HunterSim 修 6 类根因**——2026-12-15 13:57 现场：⓪ 先空等 13 次超龄旧轮（`sim-20261215024711-be4b482e` 创建于 11346s 前）才在第 14 次命中当轮 `sim-20261215055706-9e5c543c`；②–⑤ 全绿（会话 map=Town06、③a 8 航点 1.2 m/s、④ `/cmd_vel 19.996`、⑤ 三层贯通 1.2）、⑥ ESTOP 全 0，但终态 succeeded 却评估未通过（追踪误差 2.91 m/s ✗ 上限 1.15、偏移 35m ✗ 2.41m），面板自车 0.00 m/s、控制延迟 1088ms 红、控制频率 25.8Hz、限流丢弃 1059~1986、encode slow 1211ms。**车端**：桥接启动/巡检用 `round_max_age_s`（900，双时区解析）跳过超龄旧轮、不退回正则回放历史，无当轮时打 `SIL 待命` 并每 30s 心跳、新场景自动实名接入；boot 后 `auto_start_cruise=true` 自动调 `/auto_mission/start_mapping_cruise`（延迟 2s、重试 30×1s、换轮重排、stop 取消、耗尽只 WARN）；health sil_link 追加 `standby`/`visible_rounds`/`auto_start_cruise`/`arm_target_sim`/`cruise_started_sim`；`hunter_sil_up.sh` 默认不再等轮/不等会话超时（`--wait-round` 显式等轮），会话出现即自动 ③~⑦ 并先等桥接自动巡航锚点避免双发；`hunter_sil.launch.py` 新增 `record_bag:=true`（录 `/cmd_vel /chassis/state /Odometry /perception/fused_objects /planning/behavior_state`，`HUNTER_SIL_BAG_DIR` 默认 `/tmp/hunter_sil_bags`）。**跨仓 HunterSim**：解除 TM autopilot、场景 brake/speed_change 事件在 SIL 下 deferred、`_reapply_post_spawn_controls_once` 排除 control_driver、`_edge_twist_to_control` 分母、`_warn_ego_speed_stuck` 按 `/cmd_vel`、EdgeLink 锁内不播 Kafka（控制延迟 1088ms 根因）+ 控制消费者低延迟 fetch、评估支持 `success_criteria.desired_speed_ms`/`target_speed_ms` 覆盖。**未闭环**：仿真端 `.env` `EDGE_LINK_DEPTH_FPS=1`/关录制切片上传/重启 `huntersim up`；平台 `desired_speed_ms` 与 `cruise_max_speed`（1.2）对齐；CARLA 自车蓝图轴距 2.9m vs Hunter-SE 0.46m 转向饱和；下行 `/cmd_vel→edge_control` 7.9Hz；详见 §15.11 与 release.md V0.3.9。**上一版 V2.61（开发指南，对应软件基线 **V0.3.8**）：**V0.3.8 修 V0.3.7 ⓪ 的时区误判（探针脚本 1 处 + 1 份新单测）**——2026-12-15 10:47 现场：仿真端已起新轮 `sim-20261215024711-be6b482e` 并在发五条流，车端脚本却报最新轮 `sim-20261215024458-92b59a21`「创建于 28921s 前」并当成超龄旧轮一直等到 300s rc=3。对账：28921 s = 8h02m01s ⇒ **sim_id 的 14 位时间戳是 UTC**（`02:44:58 + 8h = 本地 10:46:59`；`sim-20261215021054` ↔ 本地 10:10:54 同理），V0.3.7 的 `_age_s` 用 `time.mktime` 按本机本地时解析 ⇒ 新轮年龄被多算 8h > `--max-age 900` ⇒ 当轮也被判超龄、⓪ 永久阻断。本版 `_age_s` 按「本地时/UTC」各算一次取更年轻者（clamp ≥0），仿真端任一时区生成都不误判；新增 `hunter_bringup/test/test_hunter_sil_round_wait.py` 4 条。**同场仿真端另有跨仓问题**：控制消费者组 `carla-edge-control-sim-…` join 被拒 `Broker: GroupAuthorization failed` ⇒ 60s 收不到 `/cmd_vel` 判 `edge_control_unavailable`、场景 failed（需 broker ACL 给仿真端主体对 GROUP `carla-edge-control-*` 的 READ/DESCRIBE，或仿真端改用已授权固定组名）。**部署**：只改探针脚本（`hunter_sil_up.sh` 仅版本行/注释），无需编译；车端先 `bash -n` + `py_compile`。**未闭环**：仿真端组 ACL；面板各流实测仍只有标称 0.3~0.9 倍、限流丢弃累积（录制/切片上传挤占，跨仓）。上一版 V2.60（开发指南，对应软件基线 **V0.3.7**）：**V0.3.7 修 V0.3.6 明细与脚本闸门的 4 处失准（桥接 3 项 + 编排/探针 1 项）**——2026-12-15 10:10–10:14 那轮：⓪ 放行了 **7 天前的超龄旧轮**（桥接绑它空转 ≈250s、25 条 `SIL 链路：无会话`）后才收敛到当轮 `sim-20261215021054-c6c54729`，③a 8 航点 1.2 m/s、④ `/cmd_vel 20.003`、⑤/⑤b 三层贯通；⑥ 本体 `ESTOP 计数全 0` 却因心跳打成 `传感器 age=Nones` 取不到 age、又叠加旧轮空转的 25 条「SIL 无会话」⇒ **误打档 7 兜底**；⑦ 明细里彩色图 562ms、深度图 6137ms 带 `⚠ 距上次到达超看门狗` **仍打 ✓**、`/cmd_vel 发布者=?`。**四条根因与修法**：① `StreamRateLimiter` 原来拿**处理时刻**限频——`consumer.poll(0.2)` 同批出队的帧处理时刻挤在微秒级，现场 ego_state 配置 20fps 却每 10s 窗口「收 61 + 限频丢 88」（59% 误丢），ego/lidar/imu 明细限频丢 59%/54%/51%；改为 `kafka_loop` 取 `msg.timestamp()` 帧时间戳判限频（时间戳回退则重置基线放行），并把 `note_sensor` 提前到限频之前（被丢帧也刷新链路时间）；② `Subscription.get_publisher_count()` 在 rclpy Humble 不可用 ⇒ `_publisher_audience` 改走 `Node.count_publishers()`（旧接口降级）；③ 心跳 `sensor_age_ms is None` 原用 `%sms` 打 `Nones` ⇒ 改为 `传感器 age=-`，且明细「距上次到达超看门狗」由统一 500ms 改为 **每流 `max(1000ms, 3×周期)`**（`*_fps<=0` 回退会话看门狗），低频流不再每窗必挂 ⚠；④ ⓪ 对「只有超龄旧轮」**默认阻断**（探针继续轮询等当轮，超时 rc=3 并提示应急 `--allow-stale`/脚本 `--allow-stale-round`），⑥ 只扫最后一个 `SIL 会话开始/订阅收敛` 之后的日志（`tail -n +N` 切临时文件），⑦ 把 `⚠` 行数与 depth `<1Hz` 稀疏流纳入判据、`✓` 条件收紧。**仿真端恢复配置**：`.env` 把 `EDGE_LINK_DEPTH_FPS` 0.1→先 1、`EDGE_LINK_MAX_RECORD_BYTES=8388608`（broker `message.max.bytes` 本场 10485760 已够），联调轮关录制/切片上传，改 `.env` 后**必须重启 `huntersim up`**；验收＝面板实际 Hz≈标称、限流丢弃不持续累积（ego_state 丢 0）、车端 ⑦ 无 ⚠ 且深度实测 ≥1Hz、`/cmd_vel 发布者≥1`、⑥ 无 `Nones`。**部署**：Python 桥接 + 脚本改动，重启栈即生效。**⚠ 未闭环**：`bash -n` 未在本机做（Windows 无 bash）；per-stream 阈值/深度 1Hz 为经验值；`count_publishers` 现场 rclpy 待确认；录制挤占与场景 brake 属跨仓；评估分母未确认。上一版 V2.59（开发指南，对应软件基线 **V0.3.6**）：**V0.3.6 给车端 SIL 补「数据处理 + 链路访问」明细日志，并给编排脚本加 ⑦ 闸门**——2026-12-08 18:10–18:14 那轮：五个闸门全绿（② 当轮 `sim-20261208100953-46be29b8`、③a 8 航点 1.2 m/s、④ `/cmd_vel 20.003`、⑤/⑤b 三层贯通），只有 ⑥ 打在「感知流大面积超时」（点云 2 / 图像 12 / 深度未就绪 1），而**车端日志说不出「哪条流、丢在哪一步」**：`_publish_*` 解码失败是**静默 return**，与「仿真端没发」完全同形；`publish()` 成功但**订阅者为 0** 时日志一片绿。本版让桥接每 10 s 打一组固定前缀 `SIL 数据｜` 的明细（窗口头 / 逐流 `收=发=丢` + 实测 Hz + 窗口内最大到达间隔 + 距上次到达 / 丢弃原因累计 / 各发布器订阅者数 / 下行帧与失败），`_publish_*` 全部改返回 bool，解码失败改为计数 + 单流限频告警（`decode_warn_interval_s`），进程退出时打整轮终判；编排脚本新增 ⑦ `gate7_data_check`（awk 取最后一组完整块 + 四类派生判读），挂首判/终判/中断三处。**三条据此轮的判读**：① **depth 在仿真端就断了**（已发 22 / 限流丢 2388 ≈99%、标称 0.1 Hz）⇒ ⑥ 的「深度未就绪」与 `/perception/fused_objects` 只剩激光目标，车端无责；② **仿真端跑不满实时**（仿真 108 / 218.6 s vs 墙钟 ≈196 s ⇒ 0.4~0.7×，rgb ≈1.7 Hz、lidar ≈5.7 Hz）⇒ 与车端 0.5 s 级 timeout 必然冲突；③ **ego_state 零丢弃（3084/0）** ⇒ `/chassis/state` 与 `/Odometry` 全程新鲜、⑥ 打 ✓ 是真的，**别改 `chassis_timeout`/QoS/航点**；车不动是控制量 `0.20`（< `cruise_min_speed` 0.3）落在降速/到点分支，仿真侧另有 `ego_brake brake=0.6` 与 `trigger_reached (38.580)`；评估 `desired=3.0` vs 车端 1.2 ⇒ 即使跑满仍 1.8 > 1.15，**改速前必须确认评估分母**。**部署**：Python 桥接 + 脚本改动，重启栈即生效（无需 C++ 编译）；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`。**⚠ 未闭环**：⑦ 的 `bash -n` 未做（本机无 bash）；⑦ 不设 Hz 阈值避免重演 V0.3.4 误报；跨主机时延不可测；录制上传挤占与 `throttle/brake` 跨仓；评估分母未确认；⓪ 对超龄旧轮仍只告警。上一版 V2.58（开发指南，对应软件基线 **V0.3.5**）：**V0.3.5 修 V0.3.4 档 8 的误报（「深度图未就绪 > 0」判据过宽 ⇒ 每轮首判必然打 △）+ 文案改为按命中条件分支出证据**——2026-12-08 17:07–17:08 一轮：V0.3.4 的两个新档**确实都跑到了**（⑥ 打出「深度未就绪」字段与档 8 文案），但 ③a/⑤/⑤b 三层贯通 1.2 的同时档 8 是**误报** —— 首判 `点云 1 / 图像 8（< 阈值 10）/ 深度未就绪 1`，唯一命中项是 `vision_perception` 起栈头几秒**必打**的那条「深度图未就绪」，而同一轮面板**运行期 depth 16.5 Hz / rgb 15.8 Hz / lidar 30.8 Hz**（上轮 0.0 / 1.8 / 4.9 Hz）、录制仅 **213.3 KB**（上轮 4293 MB）⇒ **上一版的降载建议有效**。本版把深度判据改为 `GATE6_DEPTH_NA_MIN`（默认 5），档 8 文案按「图像/点云达阈值」与「仅深度达阈值」分两支，首判另加启动噪声提示。**三条新判读**：① **塌方转移到了 rosbag 切片上传期间**——该轮**终态** depth 又掉到 0.0 Hz（已发 22 / 限流丢 **3978**）、lidar 7.3 Hz（丢 5755），日志同段全是 `slice uploaded` / `cloud upload`、单 slice ≈133 MB ⇒ 取证口径 = 面板流表「已发送」vs「限流丢弃」的时间分布与 uploader 日志时段对齐；② **仿真端彻底没给油门（比上轮更硬）**——上轮 `throttle=0.00 brake=0.30` 可归因 `ego_brake`，本轮 **`throttle=0.00 brake=0.00`** 而 `actual=0.00`，车就是不执行（车端自证 `ros2 topic echo /cmd_vel --once`）；③ **面板「最新指令 v 0.20 m/s」远小于 ③a 的 1.2**（低于 `cruise_min_speed` 0.3）⇒ 巡航当时在降速分支，**不要因此改 `cruise_*`**，取证 `grep -nE '\[巡航\] 目标' $LOG_FILE | tail -5`。本轮评估仍**未通过（D 级）**：速度偏差 **2.94 m/s ✗ 上限 1.15**、最小安全距离 33.12 m ✓，位移 **≈14.2 m**（上轮 23.4 m）。**部署**：脚本改动直接生效，无需编译；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`。**⚠ 未闭环**：上传挤占与 `throttle/brake=0` 均属跨仓；评估口径分母待确认；面板指令 0.20 属哪个降速分支未定位；⓪ 闸门对超龄旧轮仍只告警不阻断（本轮又放行 30166s 前的轮，靠 5s 巡检换轮成功）。上一版 V2.57（开发指南，对应软件基线 **V0.3.4**）：**V0.3.4 补 ⑥ 的观测盲区（感知塌一半却打 ✓）+ 新增「感知流大面积超时」与「档 1 判据失效」两档**——2026-12-08 16:33–16:37 完整一轮：V0.3.3 部署生效（⑥ 打出「同停取证」行、档 1 未误报），② 绑到当轮 `sim-20261208083357-f358df1f`、③a `直行速度上限 1.2 m/s`、④ `/cmd_vel 19.999`、⑤/⑤b 三层贯通；**车动了**（位移 ≈**23.4 m**，V0.2.19 只有 0.22 m），但评估**未通过（D 级）**：速度偏差 **2.90 m/s ✗ 上限 1.15**、最小安全距离 25.80 m ✓。**暴露的真缺陷**：`ego_state` 是唯一零丢弃的流（已发 3033 / 丢弃 **0**）⇒ `n_stall=0` ⇒ ⑥ 打 ✓，而同一屏已打出「图像超时 14｜点云超时 2」、仿真端 depth 实测 **0.0 Hz**（已发 22 / 限流丢弃 **1220 = 98%**）——**感知塌了一半却全绿**。本版新增**不依赖 `n_stall`** 的档 8「感知流大面积超时（车端无责）」（`GATE6_PERCEPTION_TO_MIN` 默认 10，或深度图未就绪 > 0）与档 7「无会话计数 ≥ `GATE6_NOSESSION_COUNT_MIN`（默认 20）但取不到传感器 age ⇒ 档 1 判据失效」。**三条新判读**：① **感知塌方根因在仿真端限流 + rosbag 录制**（同轮录制 **4293 MB** 并持续 `PUT hunter-rosbag` 上传平台；depth 丢 98.2% / rgb 78.6% / lidar 68.5% / imu 44.3%，只有 ego_state 丢 0）；② **车端发了指令 ≠ 仿真端执行**（面板最新指令 `v 1.20 m/s · ω −0.09 / 0.30 rad/s`、控制源 EdgeLink、`autopilot=False`、`tm_managed=0`，但 CARLA 侧 `throttle=0.00 brake=0.30`、自车 0.00 m/s；场景 `ego_brake` 自称 `semantics=expectation_only（评估场景非指令）` 却真的压了 brake —— **跨仓只读，车端无责**）；③ ⚠ **评估口径可能与 `cruise_max_speed` 不匹配**：场景 `desired=3.0 m/s` vs 车端 1.2，**即使车端跑满 1.2 m/s 偏差仍有 3.0−1.2=1.8 > 1.15、仍然不通过**，要过线需 `cruise_max_speed ≥ 1.85`，**改速前必须先确认评估分母是「场景 desired」还是「车端设定值」**。**部署**：脚本改动直接生效，无需编译；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`。**⚠ 未闭环**：感知限流与 brake 语义均属跨仓；评估口径分母待确认；⓪ 闸门对超龄旧轮仍只告警不阻断（本轮放行了 43216s 前的旧轮，靠 ② 的 5s 巡检换轮成功才没白跑）；`障碍=DBL_MAX` 用 `%.2f` 打印应改 `inf`/`无`。上一版 V2.56（开发指南，对应软件基线 **V0.3.3**）：**V0.3.3 取证回来证伪 V0.3.1 第五节与 V0.3.2 第三节（根因：交付给现场的取证 grep 未转义方括号，BRE 下 `[巡航]` 是 bracket expression、恒不命中）+ ⑥ 新增「绑到已停写旧轮」与「仿真端整体停写（四流同停）」两档 + 修 `warn` 行裸反引号（双引号内反引号＝运行时命令替换，`bash -n` 查不出）**——A/B/C/D 四组取证：`bash -n` **OK**；`awk -F'[][]' -v T=1796704621.686 '$6>T-5 && $6<T+5'` 显示断流窗口内**四条流同时停**（点云超时 0.41s / 图像超时 0.73s / `/Odometry` 超时 >4.0s / `/chassis/state` age=4.085s，最后到达时刻集中在 **617.60~618.03，0.43s 内**）⇒ **仿真端整体停写**，V0.3.1 第二节「空洞来自桥接消费停顿」**彻底否定**（不再是待取证）。断流前 4 秒日志 `[巡航] 目标[1/8] 检查点1 距离=83.84m 航向偏差=0.1° v=1.20 w=0.00` ⇒ **巡航当时正常在跑、速度已修对**，V0.3.1「20Hz `/cmd_vel` 发的全是零速」不成立；`[巡航] 已暂停` 与 `[建图] 暂停巡航：behavior.mode=ESTOP` 实测**成对刷** ⇒ `mapping_paused_` 确实置位、V0.3.0 的 ESTOP 掐死方向**仍然成立**（V0.3.2 第三节「两种病」整节作废）。**当前轮是第三种病**：`SIL 链路：无会话` **40 条**、`可见 33 轮` 冻结、订阅锁在 `carla.sim-20261208043315-f3497ad4`（≈11 小时前的旧轮）、`传感器 age` 10210s→10510s 线性增长、`/Odometry` 与 `/perception/fused_objects` **双零帧** ⇒ 桥接锁在已停写的历史轮上，**本轮白跑，车端无责**。**取证命令务必转义方括号**：`grep -cF '[巡航] 已暂停'` 或 `grep -c '\[巡航\] 已暂停'`（未转义恒 0）。**部署**：脚本改动直接生效，无需编译；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`。**⚠ 未闭环**：⓪ 闸门对超龄旧轮只告警不阻断（`--max-age 900`）是否改致命待现场确认；`障碍=DBL_MAX` 用 `%.2f` 打印（单行 300+ 字符）应改 `inf`/`无`；断流前 214s 的实际位移未复核。上一版 V2.55（开发指南，对应软件基线 **V0.3.2**）：**V0.3.2 同一轮数据复算后更正 V0.3.1 两处判读（那一轮断流其实是「收尾断流」、本轮病根不是 ESTOP）+ ⑥ 新增「收尾断流」分档 + 修 V0.3.1 写错的时间窗取证命令（`$2` → `$6`）**——2026-12-08 现场复算：那一轮断流 `age=4.085s`，起点 621.686−4.085=617.601，AUTO 段总长 **219.0s**（面板整轮 218.6s）⇒ **断流窗口就是整轮最后 4.1s，且此后日志再无 `ESTOP → AUTO` 恢复**。运行期随机停顿恰好落在收尾且不恢复，形态更像**仿真端收尾停写 `ego_state`**（CARLA 停 tick / edge link 关闭），而不是桥接消费卡死（后者会恢复、会打 `SIL 链路` 异常心跳）⇒ **V0.3.1 第二节「空洞来自桥接消费停顿」降级为待取证**（仍成立的部分：age 没变小 ⇒ 不是 BEST_EFFORT 丢包，V0.3.0 第三节「QoS 放大器」作废）。同时更正 V0.3.1 对 ⑥ 假阴性的措辞：原版在「起栈后首判」打 ✓ 其实**是对的**（那一刻确实没断流），准确说法是「采样时刻覆盖不到整轮，缺一次终判」。**本轮病根也不是 ESTOP**：`[巡航] 已暂停` **0 条**（V0.2.21 是 532 条）⇒ `mapping_paused_` 整轮没置位、V0.3.0 定的「78% 时间被掐死」一条都不成立；`[巡航] 目标` 0 条（它是 `mappingCruiseStep()` 最后一行）⇒ 巡航卡在早退分支，20Hz `/cmd_vel` 发的全是零速。**新增纪律：「车不动」有两种病，先看 `[巡航] 已暂停` 计数再决定查哪条路。** ⑥ 因此新增「收尾断流」分档（打 △、不算「巡航被掐死」）：判据 = 末次断流起点距此刻 ≤ `GATE6_TAIL_GRACE_S`（默认 6s）**且**此后无 `ESTOP → AUTO` 恢复行；不修的话 V0.3.1 新增的「整轮结束终判」会同时打 `× 巡航被掐死` 与 `暂停累计 0 次 × 3s ≈ 0s 被掐死` 两行自相矛盾。另修 V0.3.1 时间窗命令：`awk -F'[][]'` 下时间戳是 **`$6`**（`$2` 是节点名、`$4` 是级别），原 `$2>T-5` 拿字符串比数字、**恒不命中**。**部署**：脚本改动直接生效，无需编译；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`（本机 Windows 无 bash/WSL/shellcheck，只做了 Python 静态校验，且校验器本身做了 5 类注入缺陷的反向验证）。**⚠ 未闭环**：收尾断流 vs 桥接停顿未定性、巡航早退分支未定位（**`/perception/fused_objects` 最可疑**——`colcon build` 报过 `ignoring unknown package 'hunter_perception'`）、`autopilot=True` 与 `/cmd_vel` 抢控制权。上一版 V2.54（开发指南，对应软件基线 **V0.3.1**）：**V0.3.1 撤回 V0.3.0 的「QoS 放大器」结论（实测证伪）+ 修 ⑥ 闸门两处缺陷（假阴性 + 废命令）**——2026-12-08 现场：V0.3.0 部署后首轮取证（`colcon build` 里 `decision_making` 耗 23.5s = 真编译），栈起来后回读 QoS，两处均已 `Reliability: RELIABLE`（`/chassis/state` 与 `/estop`），**C++ 改动确实生效**。但断流 age 从 V0.2.21（BEST_EFFORT）的 `4.016s / 4.012s` 变成 V0.3.0（RELIABLE）的 **`4.085s`，没有变小反而略大** ⇒ 断流不是 BEST_EFFORT 丢包造成的。V0.3.0 第三节「QoS 放大器」结论**作废**：原推理把 `ros2 topic hz` 约 10 秒窗口的 `max 2.686s` 与 `decision_making` 219 秒运行期的 `age 4.016s` 直接相减得出「QoS 放大 1.3s、离 4.0s 阈值只剩 1.3s 余量」，**两者观测时长不同、不可比**。**真根因方向改为 publisher 侧真实停顿**：sil_bridge 消费 Kafka `ego_state` 停了约 4 秒（面板侧 `ego_state` 12.7Hz / 标称 20.0Hz、`限流丢弃 0`、`overview encode slow 129~138 ms/frame`）。⚠ **取证顺序坑**：`ros2 topic info -v` 必须在**栈已起**之后跑，否则 `Subscription count: 0`，`grep decision_making` 必然空输出（V0.3.0 交付时给的那条命令就跑在了起栈之前）。⑥ 闸门修两处：① 原版紧跟 ⑤ 执行，采样窗口只有 ~15s，而断流发生在**起栈后 219s**（整轮 218.6s 收尾那一刻），2026-12-08 现场确实打了 `✓ 三种 ESTOP 来源均未出现`、随后整轮结束才断流 —— **假阴性**；现抽成 `gate6_link_check()`，全程判三次（起栈后首判 / `wait "$LAUNCH_PID"` 返回后的整轮结束终判 / `trap ... INT TERM` 中断收尾），`✓` 文案加「仅截至某时刻」限定。② 原版写进 warn 的两条 `ros2 topic hz /chassis/state --qos-profile reliable|sensor_data` **跑不通**（实测 `error: unrecognized arguments`——`ros2 topic hz` 不支持该参数，只有 `echo`/`pub` 有），已删除，换成 age 对比 + `awk -F'[][]' '$2>T-5 && $2<T+5' $LOG_FILE | head -40` 时间窗取证。**部署**：脚本改动直接生效，无需编译；车端跑一次 `bash -n src/hunter_bringup/scripts/hunter_sil_up.sh`（本机 Windows 无 bash/WSL/shellcheck，只做了 Python 静态校验：LF 行尾、引号/注释/`if-fi`/`for-done`/`case-esac`/花括号全平衡、函数定义 L255 早于 trap L331、正文调用 2 处 + trap 内 1 处）。**⚠ 新发现未闭环**：巡航主循环 219s 全程卡在早退分支 —— `[巡航] 目标` 0 条（它是 `mappingCruiseStep()` 的最后一行）、`[巡航] 已暂停` 0 条、`到达航点` 0 条，20Hz `/cmd_vel` 发的全是零速，5 条早退分支待补查，详见 release.md V0.3.1 第五节。上一版 V2.53（开发指南，对应软件基线 **V0.3.0**）：**V0.3.0 「车 78% 的时间被 ESTOP 掐死」——`/chassis/state` 断流撞穿 4.0s 阈值，`decision_making` 订阅 QoS 从 BEST_EFFORT 改 RELIABLE + 编排脚本新增 ⑥ 断流闸门**——2026-12-08 现场：V0.2.21 已把速度修对（`③a 节点生效 … 直行速度上限 1.2 m/s`、`⑤b ✓ 节点自报 1.2 = 文件 1.2：三层贯通`），但车仍不动。逐轮取证最终由一条日志定案：`模式切换：AUTO → ESTOP（/chassis/state 断流：age=4.016s > 4.000s）`——`/chassis/state` 由 sil_bridge 从 Kafka `ego_state` 流发布，出现秒级空洞 → `decision_making` 判 `chassis_stale` → ESTOP → `auto_mission` 的 `mapping_paused_` 置位 → 巡航发零速。时间账：ESTOP 段 571s + 1034s = **1605s**，与 `grep -c '[巡航] 已暂停'` = 532 × 3s 节流 = 1596s 误差仅 0.6% ⇒ **车 78% 的时间被掐死**。放大器是 QoS 不匹配：发布端 `sil_bridge_agent` 为 RELIABLE+KEEP_LAST(1)，而 `decision_making` 用 `SensorDataQoS()`（BEST_EFFORT）订阅——DDS 语义下 BEST_EFFORT reader **不请求重传**，丢了就永久丢；同一段断流 `ros2 topic hz`（默认 RELIABLE）看到 max **2.686s**，本节点却看到 age **4.016s**，差的 1.3s 正好撞穿 4.0s 阈值。本版：`chassis_sub_` 与 `estop_sub_` 改 `rclcpp::QoS(10).reliable()`（`/estop` 一并修——BEST_EFFORT 订阅急停信号等于允许急停丢包，属安全语义漏洞）；脚本新增 **⑥ SIL 链路 ego_state 断流闸门**，按三种 ESTOP 来源分档点名、算出被掐死秒数并给出两条 QoS 对比验证命令。**刻意不继续放宽 `chassis_timeout`**（V0.2.18 已从 0.5 放宽到 4.0，再放宽属掩盖问题）。部署：`colcon build --packages-select decision_making && source install/setup.bash` 后重跑脚本；验收 `⑥ ✓ 三种 ESTOP 来源均未出现：/chassis/state 未断流`。上一版 V2.51（开发指南，对应软件基线 **V0.2.21**）：**V0.2.21 「文件对齐了，节点还在用上一轮」——参数生效点差一轮，热重载从不读 `cruise_*`**——2026-12-08 现场：V0.2.20 的两道闸门首次全跑通且自相矛盾：`③a 节点生效 … 直行速度上限 0.1 m/s` 而 `⑤ 车端活动文件 … = 1.2` 并打 `✓ 与仓库期望一致`。两层叠加：① `auto_mission` 在 init（`declareParameters()` 后 `L389`）就读 `cruise_*`，而 `/etc/hunter/sil_waypoints.yaml` 要等 sil_bridge 收到 boot 帧（带 `map_id`）才被 `.d/` 覆盖 ⇒ 节点初值**必然是上一轮那份文件**，“重启节点”只是把上一轮再读一次（V0.2.20 验收表第 3 行的判读当场被证伪）；② `reloadWaypointsFromFile()` 的行扫描只认 `waypoints:`，同文件同段的 `cruise_*` 从不重读。⇒ 改文件、重启节点、重发巡航，三条路全堵死。本版：C++ 侧新增 `parseYamlScalar()` + `kReloadParamKeys[]`，热重载**先收后应用**10 个动参（`cruise_max_speed`/`min`/`turn`/`reach`/`brake`/`kp_yaw`/`max_yaw_rate`/`yaw_slow_deg`/`min_turn_radius`/`odom_timeout`；`cruise_cmd_rate` 除外——改它要重建 timer），日志追加 `动参已按文件更新： cruise_max_speed 0.1→1.2`，且**只覆盖文件里真有的键**（`.d/` 产物缺 `cruise_odom_timeout` 时不会把 V0.2.18 的 4.0s 退回 1.0s）；脚本侧 ③a 抽出 `node_speed`，新增 **⑤b**：节点值 ≠ 文件值时**自动重发一次** `start_mapping_cruise` 并 2s 内复核，追上打 ✓、追不上判“可执行体还是旧版”并给 `colcon build --packages-select auto_mission`。⇒ **改 yaml 不需重启节点**。上一版 V2.50（开发指南，对应软件基线 **V0.2.20**）：**V0.2.20 「改了生成器，车端还是旧值」——`hunter_sil_up.sh` 新增 ③a / ⑤ 两道速度对账闸门**——2026-12-08 现场：V0.2.19 已把 `CRUISE_PARAMS` 的 `cruise_max_speed` 改到 `1.2`，但随后两轮 `[巡航] 目标` 首条时间戳完全相同、`v=0.10` 岿然不动——不是「改了没起效」，是**改动根本没到车端**。三层根因：`cruise_*` 是 `gen_sil_waypoints.py` **生成时**烧进 yaml 的字面值；编排脚本全程不碰航点（`auto_params_file` 直指 `/etc/hunter/sil_waypoints.yaml`，由桥接 boot 从 `.d/` 覆盖）；`cruise_max_speed_` 只在节点 init 读一次、`reloadWaypointsFromFile()` 不重读 cruise 参数。本版让「没生效」在脚本输出里立刻可见：③ 之后回显节点真正吃到的 `直行速度上限`（③a），④ 之后把车端活动 yaml 与仓库模板比对，不一致时直接打印可复制执行的 `sudo sed`（⑤，同时改 `.d/` 源头与活动文件）。上一版 V2.49（开发指南，对应软件基线 **V0.2.19**）：**V0.2.19 SIL 车不动的最外层原因——`cruise_max_speed: 0.1` 是「指令到达但不执行」**——2026-12-08 现场：V0.2.18 三项验收里 **#1/#2 已过**（`模式切换` 全片仅 2 条、巡航启动到收尾 **217.2s 全程 `mode=AUTO`**、面板 `控制 线性 0.10 m/s`、延迟 8~14ms、`角 0.00 rad/s`），但 `自车状态 速度 0.00 m/s`、`位置 x=563.56` 全程不变、位移 `0.22m`、评估「未达标（零速）」。把「帧本身没问题」钉死只需三步：`[巡航] 目标… v=0.10 w=0.05` 从启动持续到收尾、`codec.build_control_frame()` 的 `linear_x/angular_z` 与仿真端 `_handle_control` 同名、仿真面板 `控制 线性 0.10` 正是解析到的 `linear_x` —— 即 **帧到达并被接受，车不动是因为 0.1 m/s 低到仿真端不执行**（218.6s 仅蠕动 0.22m ≈ 0.001 m/s），且该值同时低于评测口径（`要求 1.15×`）。本版把 SIL 巡航速度回调到 `cruise_max_speed 1.2 / cruise_min_speed 0.3 / cruise_turn_speed 0.8`（改 `gen_sil_waypoints.py` 与 `sil_waypoints.example.yaml`；`autonomous_nav_params.yaml` 不含 `cruise_*` 键，**实车语义不变**），车端只改 `/etc/hunter/sil_waypoints.d/sil_waypoints_Town06.yaml` 一行、**不用重编**。上一版 V2.48（开发指南，对应软件基线 **V0.2.18**）：**V0.2.18 SIL「巡航已发起但全程零速」——`chassis_timeout` 0.5s 被 2.371s 断流打穿**——2026-12-08 现场：V0.2.17 的崩溃修复验收通过（③ 第 1 次 `success=True`、④ `/cmd_vel` `average rate: 20.001`、日志 `[巡航] 热重载成功，共 8 个航点`），但车没动：面板 `线性 0.00 m/s`、位移 `0.03 m`、评估「未达标（零速）」，`grep -c '暂停巡航'` = **132**。真因不在巡航：`/chassis/state` 由 sil_bridge 从 Kafka `ego_state` 流发布，`ros2 topic hz` 实测 **max 2.371s**（average 5.4~8.4Hz），decision_making 的日志显示 AUTO↔ESTOP 是**严格 10s 周期**（AUTO 保持 7.8s → ESTOP 2.3s，宽度与 hz 的 max 完全一致）；`chassis_timeout=0.5s` < 2.371s ⇒ 每轮必判 stale ⇒ 当拍进 ESTOP ⇒ auto_mission `mapping_paused_` ⇒ 停车。同一空洞还会打穿 `cruise_odom_timeout`（1.0s，`/Odometry` 与 `/chassis/state` 在 sil_bridge 同一回调里发布）与 `perception_timeout`（2.0s）。本版 SIL launch 把三处放宽到 **4.0s**（实车路径不经该文件，100ms CAN 语义不变），并让 decision_making 的模式切换日志**带出原因**（急停 / 底盘故障 / `断流 age=…s > …s`）。那 2.3s 断流本身列为已知限制，见 release.md §五。上一版 V2.47（开发指南，对应软件基线 **V0.2.17**）：**V0.2.17 SIL 巡航“服务永远无响应”根因修复——航点热重载碰到空行直接 terminate 整个 auto_mission**——2026-12-08 现场：脚本 ③ 连打 15 次 `巡航服务 10s 无响应`、`/cmd_vel` 4s 零帧，而日志里 `auto_mission_node` 明明在按 5Hz 发 `[待命心跳]` 零速帧，航点也已按地图装载。真因在 `reloadWaypointsFromFile`：空行时 `line.find_first_not_of(" \t")` 返回 `npos`，而代码把 `npos` 直接传给 `substr` ⇒ 抛 `std::out_of_range`；异常发生在 `start_mapping_cruise` 服务回调里无人捕获，`std::terminate` 整个进程（exit code -6），服务随进程一起消失，之后每次 `ros2 service call` 都在 `wait_for_service` 里空等满 10s（异常文本 `size() (which is 0)` 就是“这一行是空行”的铁证）。`gen_sil_waypoints.py` 产出的 yaml 只要含一个空行就必中招，且该路径只在调服务时才走到——所以“待命心跳正常、一连服务就死”。同时 `hunter_sil_up.sh` ③ 每次超时先查 `process has died`，命中就立刻摘日志退出（退出码 4），不再白耗 15×12s 把整轮仿真耗死。上一版 V2.46（开发指南，对应软件基线 **V0.2.16**）：**V0.2.15/V0.2.16 SIL 编排两处加固（都不改操作命令）**——① ③ 巡航服务调用加 **10s 超时**：服务端不响应时 `ros2 service call` 会永久阻塞，脚本连 `③ 巡航已发起` 和 `④ /cmd_vel` 验收都打不出来，现场看着就是“卡死在 `2s 后发起 mapping 巡航…`”；现在 10s 后必有一行（超时 WARN / 发起失败原因 / ③），并附 `ros2 node list`+`ps` 取证行。② 脚本退出时**兜底清扫 `sil_bridge` 子进程**：`ros2 launch` 先退、子进程后活是常态（现场父 21120 已死、子 21125 仍在消费分区），此前每轮都要 ⓪a 再清一个孤儿；`systemctl is-active sil-bridge` 为真时脚本**不碰**（那是单元托管的桥接）。上一版 V2.44（开发指南，对应软件基线 **V0.2.14**）：**V0.2.14 SIL 单实例闸门 + “车不动”的吞吐定性**——① 起栈脚本起栈前清上一轮残留 `sil_bridge`（`carla.*.edge_sensor` 单分区被同组第二消费者独吞 ⇒ 本轮 300s 空转；失败退出由 `EXIT` trap 收尾，`--no-clean` 关闭）；② depth 4.9MB 单帧的**可持续吞吐实测 ≈5MB/s**，超帧率会把全流拖到 ~2Hz，降载 `EDGE_LINK_DEPTH_FPS=1` 且改 `.env` 后必须重启 `huntersim up`；③ 面板“控制 5Hz 正常但车不动”要看车端 `behavior.mode=AUTO`（非 AUTO 时下发的是 5Hz 零速待命心跳）；④ broker 本场 `message.max.bytes=10485760` 已够用，核查用 `--entity-name 1` + 容器内 `localhost:9092`，不要重建。上一版 V2.43（开发指南，对应软件基线 **V0.2.13**：**V0.2.13 真 SIL 四路收口——首帧控制从人工时机解耦、模式仲裁去抖、SIL 口径参数分离、深度链路打通（§15.9、release.md V0.2.13）**——2026-12-07 现场：车端比仿真早 101s 起栈→收敛到旧轮空等 100s；换到当轮后 28s 内 `decision_making` 在 `ESTOP↔AUTO` 横跳约 200 次（`/chassis/state` 在 SIL 下由 `ego_state` 流发布，实测周期 135ms > `chassis_timeout=100ms`）；30s 内 `/cmd_vel` **零帧**（mapping 巡航未激活而待命态静默）→ 仿真端判 `edge_control_unavailable` 并停写主题，车端从此永久无会话。本版：① 新增 `hunter_sil_up.sh` 四步编排（⓪ 等当轮 `carla.*.edge_sensor`→① 起栈→② 认「SIL 会话开始」锚点→③ 自动 `start_mapping_cruise`→④ `/cmd_vel` 验收），配套 `hunter_sil_round_wait.py` 只查 broker 元数据的闸门；② `decision_making` 新增 `mode_confirm_ticks`（进更紧急模式**当拍生效**，退出需连续 N 拍）+ SIL launch 覆盖 `chassis_timeout 0.5` / `5 拍`（实车基线 0.1s / 3 拍不动）；③ `auto_mission` 新增 `mapping_idle_cmd_hz`（默认 0=关闭，SIL 置 5.0）在待命态发零速心跳，首帧控制不再依赖人工调服务时机；④ `vision_perception` 增 `32FC1→16UC1(mm)` 换算 + 彩色/深度分辨率换算投影（SIL 下 rgb 640×360 与 depth 1280×720 不同）。深度**记录上限**口径已定 **8 MiB**（仿真端 `.env` 加 `EDGE_LINK_MAX_RECORD_BYTES=8388608`，该值同时决定 kafka-python 的 `max_request_size`；broker 抬 `message.max.bytes=8388608` 后重启——**两侧必须同步**，车端无需改动，详见 release.md V0.2.13 四）。上一版 V2.42（开发指南，对应软件基线 **V0.2.12**：**V0.2.12 SIL 桥接换轮订阅归位消费线程（cimpl 句柄串行化锁跨线程互等，巡检线程只排队）（§15.9、release.md V0.2.12）**——V0.2.11 五次跟进（2026-12-07 现场，pid 6007 活体取证）：子进程探针每轮正常（可见 14→15 轮、零失败、零残留、线程数稳定），但运行期换轮时巡检计数冻结——py-spy native 栈显示 sil-discovery 停在 `Consumer_subscribe → Handle_serialize_enter → usleep` 自旋、**从未进入 `rd_kafka_subscribe`**，sil-sensor 停在正常 poll 定时等待，ss 全 Send-Q=0 ⇒ 毒化面＝confluent_kafka Python 绑定层的**消费者句柄串行化锁**（poll in-flight 时跨线程 subscribe 永久互等）。本版：**换轮订阅动作归位 sil-sensor 消费线程**——① 运行期巡检判出新一轮只置 `_pending_topic` + 打 `SIL 换轮已排队：旧 → 新（订阅由消费线程执行）`（同一目标去重），绝不触碰 consumer 句柄；② `kafka_loop` 顶部 `_apply_pending_subscribe()` 落地实名订阅 + `SIL 订阅收敛` + 旧会话收尾补零速（≤1 拍）；③ 启动路径 init_kafka 同步订阅逐字不变；④ 线程契约单测锁死（consumer 变更调用只允许消费线程或线程启动前）；另修 codec 单测写反的 rgb8 字节序断言（产品代码无改动）。单测 159 全绿。上一版 V2.41（对应基线 **V0.2.11**）：**V0.2.11 SIL 桥接元数据探针子进程隔离（三套同进程机制整体退役）（§15.9、release.md V0.2.11）**——第四次跟进判别器（2026-12-03 16:58）：桥接进程仍每轮元数据失败的同时，同配置**新进程**一次性 `AdminClient.list_topics(timeout=5)` **0.20s 返回 319 主题**；结合 16:50 py-spy（约 230 条 sil-meta daemon 线程堵死在 list_topics C 调用、自身 timeout 不生效）与 ss 全 Send-Q=0 ⇒ **毒化限定在 sil_bridge 进程内**：进程内 `list_topics` 一旦挂起永不返回，V0.2.9 重建 / V0.2.10 借消费者都在同一被毒化进程里再 spawn 探针，结构性无效且每轮再泄漏一条线程。本版：① 新增 `meta_probe.py` 子进程入口——每轮巡检 spawn 短命子进程查元数据，conf 走 **stdin JSON**（凭据不进 argv），子进程自身收紧 socket/metadata 超时 3s；② 父进程 `run_meta_probe` 用 `subprocess.run(timeout=topic_discovery_timeout_s+1)`，到期 **kill** 子进程，父进程零线程/零句柄/零泄漏；③ 失败保持当前订阅（`SIL 元数据查询失败`），连续失败后恢复打 `SIL 元数据探针已恢复（子进程隔离，…）`；④ V0.2.8 线程探针 / V0.2.9 重建 / V0.2.10 回退整体退役，配置键 `admin_rebuild_after_failures`/`metadata_fallback_timeout_s`/`admin_degraded_retry_rounds` 移除（旧 YAML 残留键被忽略）；旧锚点 `SIL AdminClient 已重建/已恢复`、`SIL 元数据回退已启用/亦失败` 不再出现。单测 156 全绿。上一版 V2.40（对应基线 **V0.2.10**）：**V0.2.10 SIL 桥接元数据回退（无会话期借消费者既有连接收敛 + 降级态重试节拍）（§15.9、release.md V0.2.10）**——现场第三轮（2026-12-03 14:59–15:00）：V0.2.9 重建按期触发，但**新句柄**的 `list_topics` 仍每轮超时、可见轮次冻结 12、当轮主题始终不被发现 ⇒ 无会话、无 `/cmd_vel`、仿真端首帧控制超时。对照：消费者既有连接（group 心跳保活）同场拿到分区并收帧、data_agent producer 既有连接整场无投递失败、仿真机自身客户端连接并拿分区正常 ⇒ 挂的是**新建 admin 连接/其元数据请求**这一层，不是句柄层，V0.2.9 重建救不到。本版：① admin 元数据失败且**无会话**时 `_metadata_fallback` 借传感器消费者**既有连接** `list_topics`（硬截止 `metadata_fallback_timeout_s` 默认 2s，<=0 关闭），只采纳非空视图（空视图＝无证据保持现状）；② 回退接管即入降级态：跳过 admin（停止每轮挂探针/重建风暴）、每 `admin_degraded_retry_rounds`（默认 12）轮重试一次，成功切回并打 `SIL AdminClient 已恢复`；③ **会话期绝不借**（list_topics 占用 poll，超 watchdog 500ms 即断流误判停发），会话期保留 V0.2.9 重建自愈；④ 心跳异常列降级态显示 `元数据回退（消费者既有连接）`。本版是收敛层韧性，连接层根因需车端取证（ss / openssl s_client 新建连接对照 / py-spy，见 release.md V0.2.10 §五）。单测 162 全绿。上一版 V2.39（对应基线 **V0.2.9**）：**V0.2.9 SIL 桥接 AdminClient 自愈（超时收紧 + 元数据连续失败重建 + daemon 退役）（§15.9、release.md V0.2.9）**——V0.2.8 的硬截止只保证巡检线程不死，不保证挂死的客户端恢复：`admin_client` 只构建一次永不重建，而 librdkafka 默认 `socket.timeout.ms=60s`，mTLS 挂起时 broker 线程被拖满 60s、`list_topics(timeout)` 截不断它（现场 2026-12-03 14:34 起：心跳正常、巡检 #N 在涨，但每轮「元数据查询失败」、可见轮次冻结在 11、订阅永远停在旧轮，仿真端首帧控制超时）。本版：① admin 自身 `socket.timeout.ms`/`metadata.request.timeout.ms` 收紧到 3s（重连退避 500ms~2s），让底层快速放弃并重连自愈；② 元数据**连续**失败达 `admin_rebuild_after_failures`（默认 3，<=0 关闭）即退役旧句柄、按配置快照重建新连接（成功一次即清零计数，偶发失败不累积）；③ 旧句柄退役在 **daemon 线程 + Event 握手**（`rd_kafka_destroy` 可能阻塞；「谁后 del 谁析构」是竞态，且嵌套函数内 `del` 是绑定操作会吞掉释放——用容器 `clear()` 交还最后一份引用，析构必然落在 daemon 线程）。重建只影响发现通道，消费/控制回传不受影响；同 group 双消费者（空分配）与启动顺序仍是纪律项。单测 156 全绿。上一版 V2.38（对应基线 **V0.2.8**）：**V0.2.8 SIL 桥接巡检可观测性解耦（心跳搬到看门狗 + `list_topics` 硬截止 + 换轮次立即重选 + 首轮旧轮警示 + 无会话统计行）（§15.9、release.md V0.2.8）**——V0.2.7 补齐了锚点，但**心跳本身写在巡检线程循环体的末尾**：巡检线程一旦卡在 `list_topics()`（现场 2026-12-03 14:11 起 90 s 内 60 s 心跳、30 s 自检、异常 WARN 三行全缺，进程却没退出），可观测性就与被观测对象一起消失——「日志什么都没打」既可能是「没有变化」也可能是「线程已死」，两者处置完全相反。本版：① 心跳搬到已被证明活着的 10 Hz `sil-watchdog` 线程，格式改为 `SIL 发现心跳：巡检 #N（上次 X.Xs 前…）`，`N` 不涨或 `ago` 持续变大即巡检卡死；② `list_topics()` 加**硬截止**（daemon 探针线程 + `Event.wait(timeout+1s)`，超时抛 `TimeoutError` 并保持当前订阅；**不用 `ThreadPoolExecutor`**，其非 daemon 工作线程会在 Ctrl+C 收尾时 join 住补零速）；③ 收到 stop 帧/断流即 `_rediscover_evt.set()` 唤醒巡检线程立即重选，并打 `SIL 轮次待换：…`；④ 首轮会话存活 < `startup_round_alive_s`（3 s）即打 `SIL 旧轮警示`，点名「启动瞬间可见的最新轮次其实已停写」这一启动顺序问题；⑤ 10 s 统计行在**无会话**时也照打（旧版只在 active 时打印，使「没会话」与「卡死」同形）。单测 150 全绿。上一版 V2.37（对应基线 **V0.2.7**）：**V0.2.7 SIL 桥接「先订阅后收敛」顺序倒置修复（启动即实名订阅最新一轮）+ 独立 AdminClient 发现与心跳 + 换轮次终止旧会话 + 航点权限提示（§15.9、release.md V0.2.7）**——V0.2.6 把收敛做成了「**先**按宽正则订阅、**再**由发现线程收敛」，而 `auto.offset.reset=earliest`，正则一挂上 librdkafka 就把 broker 上**全部**历史 `carla.*.edge_sensor` 纳入分配并各自从 offset 0 回放（现场一次拿到 9 个历史分区）：旧 boot 帧先到即把会话绑到旧 `sim_id`，控制帧全部发往**旧** `carla.<旧 sim_id>.edge_control`，仿真端永远 `control_received=0`（与被测栈无关）。本版 `init_kafka()` **先收敛后订阅**（看得见就实名订最新一轮，一个都看不见才退回正则）；发现线程改用**独立 `AdminClient`**（构造前剔除 `group.id` 等消费者专属键），不再与 `poll()` 抢同一句柄（V0.2.6 现场「首轮收敛后再无任何输出」），并每 `discovery_heartbeat_s`（60s）打一条 `SIL 发现心跳：可见 N 轮，订阅=…，分区=…，会话=…`，区分「真的没变化」与「巡检线程已死」；收敛**换轮次**时 `session.close()` 并向**旧** `edge_control` 补恰好一帧零速（`SIL 会话切换`）；同一 `sim_id` 的重复 boot 只打一条 `SIL 会话开始`（旧 Topic 回放 2 s 刷了 15 条）；航点装载 EACCES/EPERM 追加 `sudo chown $(id -un) … && sudo chmod 664 …` 处置命令（`/etc/hunter/sil_waypoints.yaml` 常是部署时 `sudo cp` 的 root 文件，桥接以普通用户运行 → 航点永远没换、车用旧图占位点跑到 9.17 m/s）；`auto_mission` 的 mapping 停巡日志拆成 `behavior.mode` 与 `health` 两因（SIL 下 health 无发布者，旧文案一律误导向 health）。单测 142 全绿。上一版 V2.36（对应基线 **V0.2.6**）：**V0.2.6 SIL 桥接整场静默修复（工作线程早于 `running` 启动）+ 订阅收敛到最新一轮 + 静默自检（§15.9、release.md V0.2.6）**——`init_kafka()` 在末尾启动 `sil-sensor`/`sil-producer`/`sil-watchdog` 三个线程，而循环条件都是 `while self.running`，`self.running = True` 却写在 `run()` 里 `init_kafka()` 返回之后 → `Thread.start()` 返回时新线程已判 `False` **秒退**，消费/投递证实/看门狗**一次都没跑过**（现场：日志停在「等待仿真 session boot 帧」，之后既无 `SIL 会话开始`、也无 10s `SIL 链路` 统计/断流告警/消费错误；仿真端 2213 帧在写而 `control_received=0`）。本版置位提到线程启动之前，并补可观测性：传感器消费者挂 `error_cb`（ACL/集群/认证错误只在它里面可见，`poll()` 不抛）、`subscribe(..., on_assign=...)` 打印 `SIL 分区已分配`、新增 `sil-discovery` 线程每 5s `list_topics()` 把订阅**收敛到最新一轮**（`sim_id` 内嵌 14 位时间戳，字典序即时间序）——`carla.*` 常年堆积历史轮次，宽正则 + `earliest` 会整个回放（旧 boot 顶掉当轮会话、旧 `map_id` 覆盖航点）；启动 30s 仍无会话时 `SIL 自检：…` 按三口径点名（看不见主题=ACL/集群、可见无分区=同 group 第二消费者、有分区无帧=偏移/仿真未写），首帧另打 `SIL 首帧到达`。单测 132 全绿。上一版 V2.35（对应基线 **V0.2.5**）：**V0.2.5 SIL 桥接晚启动/中途重启丢 boot 会话帧修复（§15.9、release.md V0.2.5）**——传感器消费者 `auto.offset.reset` 由 `latest` 改 **`earliest`**、新增 `topic.metadata.refresh.interval.ms=5000`（默认 300000）。定性：仿真端每轮新建 `carla.{sim_id}.edge_sensor`，**boot 会话帧就是该 Topic 的 offset 0**，而 `session.py` 只认 boot 帧才置 active——桥接晚启动/中途重启时 `latest` 会把消费者定位到 Topic 尾部（boot 之后），整场都拿不到 boot → **整场 `control_received=0`、`rejected_frames` 持续上涨**；次因是**正则订阅**的新 Topic 靠元数据刷新发现，librdkafka 默认 300 s，而首帧控制窗口只有 30 s，即使偏移对也会整窗吞掉。不变项：`enable.auto.commit=true`（传感器易逝、无续点需求，与指令消费的手动提交语义仍严格区分）、`session.timeout.ms`/`max.poll.interval.ms`/`acks` 与全部 topic 契约，**不新增任何 ROS 话题/服务/消息**；单测 121 全绿（断言改为 `earliest` + `5000`，旧实现必挂）。**约束：`sil-bridge` 必须常驻（`Restart=on-failure`），不要「跑一轮起一次」——`earliest` 仅在「该 group 对目标 Topic 无已提交 offset」时生效，新 sim_id 的新 Topic 天然无提交；若复用同一 `sim_id` 又清过 offset，会回放历史旧 boot（旧 `map_id` 装载错图、旧 `session_id` 判定错乱）**。验收三锚点：仿真端 `EdgeLink session boot` 只有 1 条 INFO、车端有 `session active`、仿真端 `control_received` 5~10 s 内 >0（`boot_resends` 停在 0~2）。上一版 V2.34（基线 **V0.2.4**）：**V0.2.4 health 心跳上报车辆 IP（§11.4、release.md V0.2.4）**——按 HunterCore V1.28.x 契约，1Hz `hunter.<vid>.health` 新增**顶层可选 `ip`**（string，3~45 字符，IPv4 点分十进制 或压缩 IPv6），值取**默认路由出口网卡源地址**（UDP `connect()` 探测 8.8.8.8 / 2606:4700:4700::1111，不发包/不做 DNS/无需 root；排除 loopback、169.254、fe80、docker0/br-*/VPN），启动一次 + 60s 重采样 + 接口指纹变化触发（切网 ≤2s 首条报文即变）。**铁律：探测失败 / `off` / 固定值非法 → 整个 `ip` 键省略**，绝不发 `null`/空串/`unknown`/端口/CIDR/zone/mapped——schema `additionalProperties:false`，一个脏值会让整条 health 进 DLQ、在线态与状态一起断更。开关 `health_ip_report`（ROS 参数 > 环境变量 `HEALTH_IP_REPORT` > `auto`）取 `auto|off|<IP>`；**上线顺序：平台先到 V1.28.0+，车端先以 `off` 上线再切 `auto`，回滚只需 `off`**。新增 `health_ip_selfcheck.py` 自检脚本与 gtest 契约单测（10 例：校验/省略/非法固定值与地址准入）。上一版 V2.33（基线 **V0.2.3**）：**V0.2.3 SIL 启动链 argparse 修复（§15.9、release.md V0.2.3）**——`launch_ros.actions.Node(name=...)` 会**无条件**追加 `--ros-args -r __node:=sil_bridge_agent`，而桥接沿用 remote/ota 的「独立进程自建节点 + argparse 读 `--config`」形态（非声明式参数节点）→ `unrecognized arguments` → **exit code 2**；桥接一死则 `/chassis/state` `/Odometry` 双 TF 全断、仿真端 `control_received=0` + `edge_control_watchdog` 零速、面板「SIL 等待车端」。修：新增 `strip_ros_args()`（优先 `rclpy.utilities.remove_ros_args`，rclpy 缺失时遇 `--ros-args` 截断兜底）后再 `parse_args`，节点名仍为 `Node("sil_bridge_agent")` 硬编码故零行为差异，systemd/裸命令行原样透传；单测 120→121。附带运维前置：`carla.{sim_id}.edge_sensor/edge_control` 是每轮仿真新建的一次性主题，broker 未开 `auto.create.topics.enable`（或 mTLS 缺 CREATE）时两侧均报 `not found in cluster metadata`——**不是车端缺陷**。上一版 V2.32（基线 **V0.2.2**）：**V0.2.2 生成器超时鲁棒性修复（release.md V0.2.2）**——0.9.16 实机二跑 Town01~Town11 共 10 图成功，切超大图 Town12 时固定 15s RPC 超时抛错且单图失败掀翻整批（Town15 未获执行）。修：新增 `--timeout`（默认 60s）；`_load_world()` 超时重试 1 次且先复查当前图（**超时≠失败**，server 后台往往加载完成）；逐图 try/except，失败图 `[FAIL]` 跳过并末尾提示可单独重跑；恢复原图段加固。单测 120 全绿，产物格式/命名契约与部署步骤不变。上一版 V2.31（基线 **V0.2.1**）：**V0.2.1 生成器实机（CARLA 0.9.16）首跑修复（release.md V0.2.1）**——版本行两次误用 API（`World.get_client()`、`Client.get_service_version()` 均不存在），0.9.16 实测为 `Client.get_server_version()`，改为 `_server_version()` 按存在性探测、取不到不阻塞生成；生成主流程其余 CARLA API 逐处复核，单测 118 全绿，产物格式/命名契约与 V0.2.0 部署步骤不变。上一版 V2.30（基线 **V0.2.0**）：**V0.2.0 SIL 航点体系升级：分地图航点生成器 + boot 按地图自动装载（§15.10、release.md V0.2.0）**——① Town 坐标无可信静态表（随 CARLA 版本变），唯一正确来源是运行中 server 的 `map.get_spawn_points()`，新增仿真侧生成器 `sil_bridge_agent/tools/gen_sil_waypoints.py` 逐图筛出生点产出 `sil_waypoints_<Map>.yaml`（输出 ROS 侧坐标，转换≡`codec` 有单测防漂移）；② `sil_bridge` 在会话 boot 时按 boot 帧 `map_id` 把 `waypoints_map_dir`（`/etc/hunter/sil_waypoints.d`）下对应文件覆盖到活动文件（`/etc/hunter/sil_waypoints.yaml`），`start_mapping_cruise` 热重载自然拿新航点——**换地图后须重新发起巡航**；缺文件/异常只 WARN 沿用现有，链路不受影响；③ `hunter_sil.launch.py` 的 `auto_params_file` 默认改为 `/etc/hunter/sil_waypoints.yaml`（与桥接同源），部署 `.d` 目录后裸命令起栈即全自动。单测 103→117 全绿。上一版 V2.29（基线 **V0.1.39**）：**V0.1.39 SIL 实车首跑三处阻塞修复（§15.9、release.md V0.1.39）**——① `hunter_sil.launch.py` 经 `_isolated()`（`GroupAction(forwarding=False)` 清空父作用域）直传 `LaunchConfiguration('sil_params_file')` 致启动即抛 does not exist，改 `OpaqueFunction`+字面量（与 hunter_full.launch.py §6b 同构，同坑第二次复发，教训升级：**凡经 `_isolated()` 向子 launch 传父级参数必须字面量**）；② `sil_bridge_node`/`sil-bridge.service` 系 Windows 新建 CRLF 文件，shebang 被内核解析成 `python3\r` → exit 127，字节级转 LF 并新增仓库根 `.gitattributes` 强制 `**/scripts/*_node`、`*.service`、`*.sh` eol=lf（**排障口径扩展：127 除查路径外还要查行尾**，`head -1 | cat -A` 见 `^M$` 即中招）；③ 新增仓库首个 SIL 航点模板 `hunter_bringup/config/sil_waypoints.example.yaml`（此前 `/etc/hunter/sil_waypoints.yaml` 无任何模板，缺失仅 WARN + 0 航点、巡航门控⑤必失败；模板巡航参数与实车同源、坐标为 Town10HD 占位值须重标）。**版本号规范自本版生效：每次变更 release.md 追加新条目；功能新增/变更→次版本号递增，修复/完善→修订号递增**。上一版 V2.28（基线 **V0.1.38**）：**V0.1.38 新增 `sil_bridge_agent` 真 SIL 桥接 + `hunter_bringup/launch/hunter_sil.launch.py` SIL 整栈编排（§15）**——CARLA 传感器经 Kafka `carla.{sim_id}.edge_sensor` 注入车端**真实输入话题**，全栈（perception/fusion/decision_making/auto_mission **mapping cruise**）产出的 `/cmd_vel` 经 `carla.{sim_id}.edge_control` 回传仿真自车，取代此前「仿真侧脚本自车」的假 SIL。**被测软件与实车完全相同，只换输入来源**，评估结论可迁移；平台（HunterCore）侧零改动。**不新增任何 ROS 话题/消息**（话题名与 frame_id 取自 `sensor_params.yaml`）；`carla.*` 是 SIL 专用 Kafka 通道，不走 `topic_name()` 8 Topic 契约。三条安全语义：会话绑定+实例隔离、传感器断流>500ms **停发 ROS 帧**（不伪造零速点云，让车端超时停车语义自然生效；控制回传不停）、stop/**进程退出**补恰好一帧零速（防仿真自车沿用末帧滑行≈1.75m）。坐标系翻转区分真向量 `(x,-y,z)` 与伪向量 `(-x,+y,-z)`。SIL **固定墙钟**、故意不提供 `use_sim_time` 旋钮（无 `/clock` 发布者，置 true 会让所有定时器停摆）；默认关闭 `health_monitor`（无 CAN 会持续 CRITICAL → 巡航永久暂停）。本版另修两个真实缺陷：限频判定缺时间戳量级容差致 10Hz 退化成约 5Hz（无报错）、进程退出未补零速。**单测 103 项全绿 + flake8 exit=0**；实机端到端联调标注为待办。详见 §15、`User_Manual.md` §11、`Deployment_Guide.md` §9 与 release.md V0.1.38。上一版 V2.27（基线 **V0.1.32**）：**V0.1.32 `data_agent` 车-云链路可靠性加固（断链判据 / 失败落库 / SQLite 索引 / 探测抑制 / respawn）+ 断链不录包 + 回放去重**——现场：2026-10-22 平台侧 docker 端口发布故障（9093/8443/9000 被 RST，同机 80/8080 正常；`tcpdump` 见车端 SYN 正常发出、3.3ms 收到 `[R.]`）约 1.5 小时，车端 `累计送达 0 条` 却**零告警、缓存不生效**。八项改动全在 `hunter_agents/data_agent`：① `checkLinkHealth()`（由 `packAndPublish` 10Hz 驱动）把 `communication_loss` 判据从「`kafkaReady()==false` 即 `outq_len() >= kafka_queue_limit_`」改为「**距上次 broker 证实投递超过 `comm_loss_duration`（默认 10s）**」——旧判据在 broker 不可达时永不成立（消息按 `message.timeout.ms=60000` 逐条超时淘汰，队列到不了 50）；② `dr_cb` 失败分支**真正** `sqliteCache()` + `sqliteCache()` 补 `sqlite3_step` 返回值检查；③ `sqliteInit()` 加 `journal_mode=WAL`、`synchronous=NORMAL`、`idx_telemetry_cache_ts`，插入前的过期清理降频为 60s/次（旧实现无索引全表 DELETE，O(n²)：84MB 库时 `STAT D<l`、`%CPU 28.7`）；④ `publishHealth()` 仅在 `kafka_connected_` 时采 `network_latency_ms`（断链期间不再每秒探测已 refused 端口；`kafka_connected_` 仍**不**作 produce 门控，见 V0.1.13）；⑤ `data_agent.launch.py` 加 `respawn=True, respawn_delay=2.0`；⑥ `reportEvent()` 新增 `isLinkOnlyEvent()` 白名单，`communication_loss` 不再 `triggerBagRecord()`（断链根因在链路/平台侧，且断链瞬间应保持车端轻载）；⑦ `sqliteReplay()` 新增 `replay_inflight_ids_`（`std::set`，`db_mutex_` 保护）在途 id 快照跳过 + **先登记再 produce**（`dr_cb` 不论成败都 `erase`），避免慢链路下同一批缓存被反复 produce。⑧ `checkLinkHealth()` 的「缓存 N 条待回放」改用新增的 `sqliteRowCount()`（真实 `COUNT(*)`，仅断链/恢复各查一次，不进 10Hz 热路径）；旧值取 `cached_count_`（本进程累计写入、只增不减），2026-10-22 16:52 复验即暴露「日志报 612、实际回放 574」的假差额。实测（16:28–16:30、16:52、17:22 三次故障注入）：`kill -9` → 2s 自愈；断链 10.1s 触发 `communication_loss`；48.5s / 50.0s 两次断链均在恢复后按 50 条/轮回放至 `telemetry_cache` 归零（第二次实测 574 条 / 12 轮；第三次 28.6s 断链对账 `X=376`、`ΣN=383`，差 7 条为回放期间队列满新落库的实时报文）；`journal_mode=wal`、`STAT S<l`、`%CPU 4.0`；50.0s 那轮 `/data/rosbag` 无新增目录（断链不录包生效）。不新增/修改任何 ROS 接口；`communication_loss` 的 `data` 只增 `failed`/`cached` 字段。部署：`rm -rf build/data_agent install/data_agent && colcon build --symlink-install --packages-select data_agent && sudo systemctl restart hunter-edge`（详见 release.md V0.1.32）。上一版 V2.23（基线 **V0.1.27**，**V0.1.28–V0.1.31 条目未逐版刷新，详见 release.md**）：**V0.1.27 车端 ROS Bag 上传接入平台 presign 契约（V1.21.13）**——`uploader.py` 由「车端 boto3 直连 MinIO + 自拼 object_key + 逐文件上传」改造为「服务端 presign 生成 object_key + 车端 mTLS 直连 `https://<SERVER_IP>:8443` + 裸 PUT 预签名 URL + 服务端 complete 校验 md5/sha256/size」；一个录制片段打包成单个 tar 归档、一个 bag 一轮 presign→PUT→complete；新增 `presign.py`（mTLS 客户端 + 错误码类型化异常）与 `pack.py`（tarfile 打包 + 单次流式三元组）；默认 `endpoint_type→presign`（保留 s3/gateway 兜底）、`bucket→hunter-rosbag`、`rate_limit_mbps→10`；仅需 requests 依赖；纯 Python，symlink 即生效无需重编 C++；契约 E2E 尚未实跑，实机闭环标注为待办（详见 release.md V0.1.27）。上一版 **V0.1.26**：**V0.1.26 V0.1.25 部署补丁（不改变行为）——① `triggerBagRecord` 磁盘水位保护行 `PRIu64` 格式串缺 `%` 导致 `-Wformat-extra-args`（磁盘不足时日志不显示数值）；② C++ 空编译 mtime 陷阱实机确诊：Windows 同步旧 mtime 使 colcon 跳过重编（`Finished [0.53s]` 但参数 `not declared`、旧行为不变），处置=以“编译耗时应明显变长”为真实编译判据 + `rm -rf build/<pkg> install/<pkg>` 强制干净重编 + `strings install/<pkg>/lib/<pkg>/<exe> \| grep <新增字串>` 验证新代码已入二进制；另确认 `/data→/home/data` 为软链（同一分区），默认 `bag_output_dir=/data/rosbag` 无需调整**；上一版 V0.1.25 `data_agent.triggerBagRecord` 无界录制修复（磁盘 909GB 事故治理）——`timeout --signal=INT` 截止 + PID 追踪 + `statvfs` 磁盘水位硬保护 + 新参数 `bag_record_duration_s`/`bag_output_dir`；重编 `data_agent`(C++) 并 `systemctl restart hunter-edge`**；上一版 V0.1.19 遥控转向字段兼容（target_steer/target_steering 多名称 fallback）+ 上电不自动巡航（auto_mission 新增 require_explicit_start + /auto_mission/arm 服务，平台发 enable_auto_driving 后才启动）+ 视频首帧诊断日志 + command_agent MISSION_START/STOP 改路由 arm/disarm；上一版 V0.1.18 safety_guard 遥控执行桥修复（`/remote/command` ChassisCommand→`/cmd_vel` Twist 转换在 REMOTE 新鲜时由 safety_guard 完成，与 Nav2 共用同一套安全闸）+ remote_agent 会话内失联刹停保持（session_active：断流>500ms 持续发零速保持 REMOTE，不再立即交还 AUTO）+ GStreamer 推流诊断修复（stderr 改 PIPE + `_drain_gst_stderr` 线程，相机被占用/缺 plugins-good/SRS 不可达等错误转写 journalctl）；修复 V0.1.17 遗留问题：平台侧全绿（发送287·回执275·超时0·8ms、目标 0.4 稳定）但速度/位移恒 0，遥控 target 到了 `/remote/command` 就断链；新增参数 `enable_remote_bridge`/`remote_topic`/`remote_timeout`/`remote_max_linear_vel(2.0)`；实机生效需重编 hunter_safety(C++)+remote_agent：`colcon build --symlink-install --packages-select hunter_safety remote_agent && sudo systemctl restart remote-agent && sudo systemctl restart hunter-edge`；上一版 V0.1.17 command_agent 登记 HunterCore V1.21.0 会话信令 `rc_session_start`/`rc_session_end` 为无副作用即时确认（仅回 SUCCEEDED；起流/接管/交还仍由 remote_agent 消费 remote_control boot/stop 完成）——修复 HUNTER-001 接入 192.168.31.35 时平台会话信令被 `_guard` 判“不在白名单”REJECTED、致平台从未进入 20Hz 控制帧阶段的“遥控秒断+黑屏+已发 N 回执 0”（V0.1.16 曾误归因平台侧）；实机生效需重编 `command_agent` 并整栈重启 `sudo systemctl restart hunter-edge`；上一版 V0.1.16：修复三个消费型 Agent（remote/ota/command）`Consumer.commit(offsets=[Message])` 写法错误导致手动提交自 V0.1.05 起从未生效（实机每帧报 `expected cimpl.TopicPartition`；改为构造 `TopicPartition(topic,partition,offset+1)`，与 kafka_bus 同口径，不改行为）；上一版 V0.1.15**：remote_agent 对齐 HunterCore V1.21.0《车端远程操控部署指南》——会话制 RTMP 推流（boot 帧起/stop 帧停，流名 hunter_{vid}_{session_id} 前缀=平台 RC_SRS_STREAM_PREFIX，替代旧开机常驻 udpsink/WebRTC 链路）+ command_result 逐帧回执（acks=all，平台 >500ms 无回执即结束会话）+ brake 仅 1.0 判急停 + WS 备用通道默认关闭；现场接入平台 192.168.31.35（srs_rtmp_base_url），详见 release.md V0.1.15 与 Deployment_Guide §6.9**；上一版 V0.1.13：**V0.1.13 data_agent Kafka 发送死锁修复（`kafkaReady()` 循环门控 → 车端自检全绿、平台却“尚未上线”）**——`hunter-kafka-check` 六层全过（含端到端 broker ack）但运营后台车辆一直“离线/尚未上线”：根因是 `data_agent::kafkaReady()` 把 `kafka_connected_` 当发送前置门控，而它只能由投递回调 `dr_cb` 置真、`dr_cb` 又只有真正 produce 后才触发，开机即形成“永不 produce→永不证实→恒 false”闭环死锁，所有 telemetry/health/event 只落 `/data/data_agent/telemetry.db`（实测堆到 110MB）、一条都不发往 broker；health 是平台判活依据故永远不上线（check 独立进程不受门控，掩盖了问题）。修复：去掉 `!kafka_connected_` 门控（只保留 `!producer_` 与 `outq_len()<kafka_queue_limit_`），连通性交 dr_cb 异步证实/回退，断网缓存+续传语义不变。**上线前先清陈旧积压**（`stop hunter-edge && mv /data/data_agent/telemetry.db{,.bak_$(date +%s)}`）避免首次连通全量回放灌平台；重编 `colcon build --packages-select data_agent`，验收 `journalctl -u hunter-edge | grep 投递恢复` 出现“累计送达 N 条”、平台“最近在线”刷新。**通用口径：子类里“能否发送”的门控条件不得依赖“已发送成功才置位”的状态位（循环死锁）**；上一版 V0.1.12：**V0.1.12 OTA 启动自检伪报回滚修复（pending_selftest 标记）+ hunter-edge.service 停止语义与 SHM 残留自清**——① `ota_agent.py run()` 旧行为下无论是否有升级任务只要 `self_test_on_start=true` 就会进自检，失败直接 `self.rollback()` + 上报 `ROLLBACK`；普通开机时因 `/opt/hunter/version` 未写入 / ROS daemon 未起 / 单次 candump 对 can2 接口拉起与首帧 0x211 存在竞态而“瞬时失败”，现场日志里反复出现 `自检 can: FAIL → 无可用备份、回滚失败 → 状态上报：ROLLBACK`。新行为：`handle_task` 安装成功后写 `/data/ota/.pending_selftest.json`（含 `task_id`/`target_version`），`run()` 以标记存在为门控才走 self_test+rollback；无标记⇒**一行 log 即返 IDLE**，不报 ROLLBACK。`_can_ok` 1×1s → **3×2s**（中间 0.5s），无 candump 仍降级 True；`_version_ok` 优先取 `self.task.version`，次优取 pending 标记里的 `target_version`，两者均无时直接 True。② `ota-agent.service` `After=network-online.target hunter-can.service`（不使 `Requires`）；`hunter-edge.service` `KillMode=mixed → control-group`，`TimeoutStopSec=120 → 60`，新增 `ExecStopPost` 自清 `/dev/shm/fastrtps_*` `sem.fastrtps_*` `CycloneDDS.*` `sem.CycloneDDS.*`（双保险、兼容 FastDDS 回退）。③ 新参数 `use_pending_marker: true` / `pending_marker_file: "/data/ota/.pending_selftest.json"` 写入 `ota_agent_params.yaml` 与 DEFAULT_CONFIG；`false` 可临时回旧行为（不推荐）。验收口径：`journalctl -u ota-agent | grep 启动自检` 应只看到“无 pending_selftest 标记 → 普通开机，跳过”；`systemctl show hunter-edge -p ExecStopPost` 应含 `rm -f /dev/shm/fastrtps_*`；上一版 V0.1.11 `command_agent` 成员名 `self._clients` 撞 rclpy.Node 内部字段——`Node.__init__` 建的 `self._clients: List[Client]` 被业务代码覆盖成 `Dict[str, Client]`，executor 走 `node.clients` 时 `list(dict)` 迭代得到键（str），对 str 调 `entity._executor_event` → `AttributeError`；`destroy_node()` 又 `self._clients[0]` 抛 `KeyError: 0`。修复仅重命名→`self._srv_clients`（声明/get/sorted 三处），**不改行为**，只重编 `command_agent`。写法约定：子类化 `Node` 时一律避开 rclpy 内部名 `_clients/_services/_publishers/_subscriptions/_timers/_guards`；上一版 V0.1.10 投递证实改 `on_delivery` 包装 + rclpy 空数组参数容错 + 服务停止语义**——① 本库 confluent-kafka **2.16.0 没有 `dr_cb` 回调 kwarg**（本机同版本逐写法实测：`Producer(conf, dr_cb=cb)`、`{**conf,"dr_cb":cb}`、属性赋值全部失败；只有 `error_cb`/`stats_cb`/`throttle_cb`/`logger` 可用）→ 改用 `_ProducerWithDeliveryReport` 包装类在 `produce()` 上挂 `on_delivery`，`ota_agent`/`command_agent` 不再 `_INVALID_ARG`；② 现场 YAML 的 `extra_allowed_types: []` 在 rclpy 下会落成"未初始化"（`ParameterUninitializedException: ... is not initialized`）→ 新增 `_param_string_list()` 容错；③ 两个 unit 加 `KillSignal=SIGINT`+`KillMode=mixed`+`TimeoutStopSec=20`，消除 `remote-agent` 停止超时被 SIGKILL（`Failed with result 'timeout'`）。附 11 项回归断言（含**真实 2.16.0 API 冒烟**）；上一版 V0.1.09：**V0.1.09 三处阻塞修复（`dr_cb` 传参 / rclpy 日志参数 / 消费者配置噪声）**——① `hunter_kafka.make_producer()` 把 `dr_cb` 塞进配置字典（librdkafka **不认**，要求构造参数）→ `command_agent`/`ota_agent` 的 `_init_kafka()` 启动即崩 `_INVALID_ARG`；本版改为 `Producer(conf, dr_cb=cb)`（`hunter-kafka-check` 不传回调，故自检全绿也照不出这个坑）；② `command_agent.py` **17 处** `get_logger().fatal("...%s", exc)` 用了 printf 风格位置参数，而本 rclpy 版本 `RcutilsLogger` **只接受单 message** → `TypeError`（最致命的是 `except` 分支自身的日志把 `dr_cb` 真因盖掉）；本版全部改为 `%` 预格式化；③ 消费者 conf 混入生产者键导致 librdkafka 逐条 CONFWARN，按 `role` 分流去除；④ `websocket-client` 缺失时的每 5s ERROR 改为只提示一次并补进部署脚本依赖。新增 `dr_cb`/配置回归测试（14 项断言）；上一版 V0.1.08：**V0.1.08 systemd 可执行路径修复（隔离安装布局）**——`ota-agent`/`remote-agent` 两个 unit 按 `--merge-install` 布局拼路径（`<install>/lib/<pkg>/<pkg>_node`），而本工作空间是 colcon 默认的**隔离安装**（`<install>/<pkg>/lib/<pkg>/<pkg>_node`）→ 实机 `status=127 No such file or directory`、每 10s 重启一轮（`is-active` 显示 `activating`）；本版改为「隔离安装 → 合并安装 → 源码树」三候选探测 + 失败时打印候选路径与处置命令，并补 `hunter_edge_up.sh` 的自检入口候选；新增"抽取 unit 内层 bash 命令跑 `bash -n`"自检（6 处全 PASS）。**排障要点：127 先看路径，不看业务**（详见 §13.10 与 release.md V0.1.08）；上一版 V0.1.07：**V0.1.07 车端 Agent「启动崩溃」修复 + 事件等级/字段/风暴与运营端契约全面对齐**——① `command_agent` **自 V0.1.05 起从未成功运行**（`__init__` 的 `create_subscription` 引用了四个类里不存在的回调 → 启动即 `AttributeError`），本版补齐，平台指令链首次真正上线；② `ota_agent` 恒 `activating`（`main()` 漏 `args = parser.parse_args()` → `NameError` → 重启循环），本版补齐；③ 事件等级按契约 `enums.md` §3 校正（`over_speed`/`communication_loss` 必须为 `critical`）；④ **事件风暴 + 磁盘风险**修复（`detectEvents` 100ms 无状态判定 → 每秒约 10 条重复事件且每条拉起一个 `ros2 bag record`；本版加边沿触发抑制期 `event_min_interval`，默认 10s）；⑤ 契约字段三处对齐（`ota_status` 改 `{status, phase, progress}` 且无 `task_id` 不上报；遥控事件改 `{event_type, event_level}` 且只上报受控词表类型；遥控帧改读 `control.target_velocity/target_steer` + `reason`/`heartbeat` 会话结束帧）；新增 AST/ruff/降级冒烟三重静态防复发（§13.10、release.md V0.1.07）；上一版 V0.1.06：**V0.1.06 上电自启链路 + Kafka 消息体契约对齐**——① **上电自动启用底盘 CAN**（新增 `hunter_can_up.sh` + `hunter-can.service`：等待 USB-CAN 枚举 → `can2 down / type can bitrate 500000 / up` → `candump` 抓底盘反馈帧 0x211/0x221 才算通过；退出码 2=无接口、3=无底盘帧）；② **CAN 就绪后自动启动 HunterEdge 并进入自动驾驶准备状态**（新增 `hunter_edge_up.sh` + `hunter-edge.service` + `hunter_edge.launch.py`，`Requires/After=hunter-can` 严格时序，生产默认 `use_autonomous_nav=true`）；③ **车端与运营端建立连接并按契约上传数据**——`data_agent` 上行 JSON **逐字段对齐** HunterCore `contracts/kafka/schemas/*.schema.json`（telemetry 六段嵌套 + `seq`；health 8 态 `status` + `system{}` + `free_storage_mb`；event 契约 `event_type`/`event_level`/`description`/`data`），新增 `communication_loss` 中断事件与 `system.network_latency_ms` 实测（旧版平铺字段会被平台 `schema_name="auto"` 判非法 → DLQ，这正是**运营端 0 行**的直接原因）；④ **平台自动驾驶指令 → 进入相应模式**——`command_agent` 改读契约 `command_type/timestamp/params/timeout_ms`（兼容旧 `type/issued_at/payload`）、映射 `enable_auto_driving → MISSION_START`（别名表可配），回执改为契约 `{command_id, vehicle_id, timestamp, success, result_code, message, data}`；`hunter_core_setup.sh` 步骤⑥ 扩到 4 个 systemd 单元（新增 `--no-start`）；`hunter_status.sh` 新增「上电自启链路」与「运营端上行（车端侧自证）」两段，详见 §7.8 / §7.9 / §13.10；上一版 V0.1.05：**V0.1.05 HunterCore 车端接入全链打通**——把接入方式从“自填 YAML 参数”改为“**以平台下发的接入包为唯一可信源**”（`/etc/hunter/kafka/kafka.properties` + CA/客户端证书，`SASL_SSL + SCRAM-SHA-512` 上叠加 **mTLS**，主机名校验 `https`）；补齐 8 Topic 契约（`hunter.<vehicle_id>.<type>`）中此前沿未打通的四条断链：`health`（1Hz）、`command`/`command_result`（**新增 `command_agent` 包**）、`remote_control`（`remote_agent` 改为 Kafka 消费驱动，并修复“遥控超时后永不交还 AUTO”缺陷）；`acks` 按 Topic 分档（telemetry/health=1，event/command_result/ota_status=all）、SQLite 缓存加 `topic` 列做**三类消息统一断点续传**（投递证实才删行）、消费端**手动提交 offset**、OTA 按 `task_id` **幂等**；四份 `*_params.yaml` **凭据出仓**；新增 `hunter_kafka` 公共库（properties → librdkafka 映射）+ `hunter-kafka-check` 六层自检 CLI + `hunter_core_setup.sh` 一键部署（详见 §11.3、§7.7 与 Deployment_Guide §5.6）；上一版 V0.1.04**：V0.1.04 车端 Kafka 安全认证配置落地**——完成与数据采集分析系统对接，Broker `120.202.73.105:9093`（SASL_SSL + SCRAM-SHA-512），统一配置到 data_agent/remote_agent/ota_agent 三个模块；上一版 V0.1.03**：V0.1.03 修复「开启自主导航、刚起步车辆即停下、无法进入正常自动驾驶」**——NDT 重定位「跟踪/置信度」彻底解耦：位姿刷新只由跳变闸门 `step_ok` 决定，`fitness_hard_ceiling` 降级为仅调节对外置信度、不再冻结位姿（旧逻辑车一动 fit 越过 ceiling 即冻结 map→odom → 越走越偏 → fit 发散锁死的死亡螺旋），并将 `fitness_max 2.5→3.5`、`fitness_hard_ceiling 3.0→5.0` 容纳稀疏地图行驶期 fit 基线，仅重编 `hunter_relocalization`（根因缓解：行驶期 fit 基线偏高源于全局地图过稀，必要时重建更密地图）；上一版 V0.1.02**：《HUNTER SE 低速自动驾驶避障解决方案》逐条对表落地**——对表审计确认方案的避障主链（扫掠弧闸/REEDS_SHEPP/MPPI 4.0s/自愈四件套/BT/五级预检）**已全部在位**，本轮只补齐 5 处量化参数：① 代价地图尺度（全局 `inflation_radius 0.40→0.55`、全局 `update_frequency 2.0→1.0`、局部 `update_frequency 10.0→5.0` + 窗口 `10m→6m`，局部图算力降至 ≈1/5.6）；② 感知（`lidar_perception` 新增可配 `ground_max_slope 5.0°`、`outlier_mean_k 10→50`、`cluster_tolerance 0.5→0.15`；`sensor_fusion.vision_conf_min 0.45→0.50`）；③ `safety_guard.max_linear_vel` 默认值 `0.8→0.5`；并把 6 项**有意保留的偏差**写明理由（对照全表见 Deployment_Guide §5.5.2、避障 10 项验收见 §5.7、本节 §10.10）。上一版 V0.1.01：**health_monitor「相机崩溃/重启风暴」误报修复**——频率看门狗把 15Hz 标称帧率在系统过载下的正常抖动误判为进程崩溃（`checkNodes` 不 respawn 任何进程，仅按相机话题频率做异常-恢复边沿计数）：`camera_min_rate` 10→5Hz + 措辞去误导（“疑似崩溃/重启”→“频率异常/恢复”，逻辑与对外语义不变），重编 `hunter_monitor`，详见 release.md V0.1.01。上一版 V0.1.00：实车日志「`[FAULT] 任务已锁存（单航点导航超时连续达上限）……处置后将模式开关离开 AUTO 再切回以重启任务`」的彻底修复——`auto_mission` 任务层「**自愈四件套**」：① **逐航点失败隔离 + 自动轮转**（失败计数由「跨航点总量」下沉为「单个航点」，超时/受阻 → 放弃该点 + 清两张代价地图（重新规划）+ 改发下一个可用航点，隔离冷却 120s 后自动重试；任务级 `max_consec_failures`(12) 才兜底进 FAULT）；② **车身四周/脚底「假障碍占位」自动诊断**（`/local_costmap/costmap` × `/perception/lidar_objects` × `/perception/fused_objects`（含仅相机确认的目标）三路交叉：代价地图在车身框±35cm 内占位而两路传感器均无实体 ⇒ 判【假障碍】并自动清图，不再需要人拿 rviz2 看图）；③ **航点可达性按地图范围判定**（5/7 chamfer 净空场 + 8 邻域可通行连通域 BFS，与车位不在同一连通域 ⇒ 永久隔离该点并继续跑其他航点，按冷却周期自动复判）；④ **FAULT 由「永久锁存等人工解锁」改为自愈态**（静置 20s → 诊断 + 清图 + 全航点复判 + 三重门控 → 自动回 IDLE 重启；**遥控接管后切回 AUTO 即自动复驶**）。历史：V0.0.99（阿克曼几何参数一致性修正）、V0.0.98（safety_guard 轨迹扫掠弧碰撞闸 + MPPI 4.0s 时域 + 取消静置门控）、V0.0.97（绕障几何 + goal 世代号）、V0.0.96（航点净空校验、恢复池倒车）修复均已实车验证生效）
> **编制依据**：《自动驾驶车辆系统详细设计文档 V2.0》（下称"设计文档"）
> **面向对象**：开发人员 / 测试与现场运维人员

---

## 目录

- [1. 项目简介](#1-项目简介)
- [2. 硬件清单](#2-硬件清单)
- [3. 软件环境与版本](#3-软件环境与版本)
- [4. 项目目录结构](#4-项目目录结构)
- [5. 依赖安装](#5-依赖安装)
- [6. 编译步骤](#6-编译步骤)
- [7. 快速启动](#7-快速启动)
- [8. ROS2 关键话题总览](#8-ros2-关键话题总览)
- [9. 系统控制模式](#9-系统控制模式)
- [10. 自主导航模块](#10-自主导航模块)
- [11. 开发指引](#11-开发指引)
- [12. 运维脚本说明](#12-运维脚本说明)
- [13. 已知限制与注意事项](#13-已知限制与注意事项)
- [14. 文档索引](#14-文档索引)
- [15. 真 SIL 仿真模式（sil_bridge_agent）](#15-真-sil-仿真模式sil_bridge_agent)

---

## 1. 项目简介

**HunterEdge** 是 HUNTER 自动驾驶平台的**车辆端（边缘智能端）**软件工程。系统运行于基于 **HUNTER SE 阿克曼 UGV 底盘**与 **EDU Pro Kit 传感器套件**构建的自动驾驶车辆上，核心计算平台为 **NVIDIA Jetson AGX Orin Developer Kit 64GB**（设计文档基线为 AGX Xavier 32GB，现场实机为 AGX Orin，以实机为准，详见 §2.2；设计文档 §1.5、§3.2）。

根据设计文档 §1.2，系统定位为 HUNTER 平台的**边缘智能端**，承担以下核心职能：

1. **环境感知**：基于激光雷达、深度相机、IMU 等传感器感知周围环境；
2. **多传感器融合**：融合多源传感器数据，输出统一环境表示；
3. **高精度定位**：融合 IMU、轮速计、LiDAR 里程计，输出车辆位姿；
4. **行为决策**：根据环境和任务决定驾驶行为；
5. **轨迹规划**：生成安全、平滑、可执行的运动轨迹；
6. **运动控制**：将轨迹转化为 CAN 控制指令，驱动 HUNTER SE 底盘；
7. **OTA 升级**：接收平台软件升级并安全完成更新；
8. **远程操控**：支持远程视频回传和人工接管；
9. **数据上传**：将实时遥测、事件和传感器数据上传至平台。

**软件架构**：基于 ROS2 Humble 的分布式节点架构（设计文档 §2.2），由应用层（感知/融合/定位/规划/控制/Agent/监控）、中间件层（rclcpp/rclpy/tf2/pluginlib）、驱动层（LiDAR/Camera/IMU/CAN 驱动）与系统层（Ubuntu+JetPack）构成。

> 💡 **【开发者视角】** 本仓库是车辆端全部算法与集成代码的载体；构建、启动、联调均在此工作空间完成。

---

## 2. 硬件清单

### 2.1 底盘 — HUNTER SE（设计文档 §3.1）

| 参数 | 规格 |
|------|------|
| 车型 | 阿克曼转向 UGV |
| 外形尺寸 | 820 × 640 × 310 mm |
| 轴距 | 460 mm |
| 轮距 | 550 mm |
| 整备质量 | 42 kg |
| 最大负载 | 50 kg |
| 驱动方式 | 前轮双电机驱动 |
| 驱动电机 | 2 × 350W 直流无刷电机 |
| 转向电机 | 1 × 150W 直流无刷电机 |
| 最高行驶速度 | 4.8 m/s（17.28 km/h） |
| 最大爬坡角度 | 20° |
| 最小转弯半径 | 1.9 m |
| 电池规格 | 24V / 30Ah 锂电池 |
| 通信接口 | CAN 2.0B（500Kbps），DB9 接口 |
| 工作温度 | -10℃ ~ 50℃ |
| 防护等级 | IPX4（底盘主体） |

### 2.2 计算平台 — NVIDIA Jetson AGX Orin Developer Kit（实机；设计文档 §3.2 基线为 AGX Xavier 32GB）

> ⚠️ **【设备差异警示（V0.0.68/69 现场教训）】** 实机为 **AGX Orin Developer Kit 64GB**（`cat /proc/device-tree/model` → `NVIDIA Jetson AGX Orin Developer Kit`），**不是**设计文档基线的 AGX Xavier。两者 GPU 架构与 CUDA 计算能力不同（**Orin = 8.7 / Xavier = 7.2**），部署 GPU 组件（OpenCV CUDA 源码编译、TensorRT engine）时**勿照抄教程或设计文档中的 Xavier 参数**，必须先按实机确认。

| 参数 | 规格（实机 AGX Orin：官方规格 + 现场实测） |
|------|------|
| CPU | 12 核 NVIDIA Cortex-A78AE @ 2.2GHz |
| GPU | 2048-core Ampere GPU + 64 Tensor Cores（**计算能力 8.7**；trtexec 实测 16 SMs） |
| AI 算力 | 275 TOPS（INT8） |
| 内存 | 64GB 256-bit LPDDR5（trtexec 实测约 62GB 可用） |
| 设备识别 | `/proc/device-tree/model`；`trtexec` 输出 `Device 0: "Orin"`、`Compute Capability: 8.7` |
| 功耗模式 | 以 `sudo nvpmodel -q` 实际档位为准（Orin 档位与 Xavier 不同，勿按 Xavier 档位表执行） |
| 操作系统 | Ubuntu 22.04.5 LTS + JetPack 6（实测内核 5.15.148-tegra / CUDA 12.6 / TensorRT 10.3.0） |

> 设计文档基线 AGX Xavier 32GB（8 核 Carmel / 512-core Volta / 32 TOPS / 10W-15W-30W-50W）仅作历史追溯保留，不作为部署依据。

### 2.3 传感器（EDU Pro Kit，设计文档 §3.3）

| 传感器 | 型号 | 关键规格 |
|--------|------|----------|
| 激光雷达 | RoboSense RS-Helios-16P | 16线，0.2~150m，360°水平，-15°~+15°垂直，10Hz(600rpm)，±2cm |
| 深度相机 | Intel RealSense D435 | 深度 1280×720@90fps，RGB 1920×1080@30fps，0.1~10m |
| IMU | CH10X | ±16g / ±2000°/s，100Hz，含 EKF 融合，UART 输出 |
| 路由器 | GL.iNet GL-AR750S | 双频 WiFi + 4G Dongle + 千兆网，车-云通信 |

> ⚠️ **【现场运维视角】** 传感器安装位置与精确外参以设计文档 §20.2 标定流程与附录 D 为准；未标定的外参可能导致感知/定位偏差。

---

## 3. 软件环境与版本

完整版本清单（设计文档 §4.1 + 现场实测修正）：

| 组件 | 版本 | 说明 |
|------|------|------|
| 操作系统 | Ubuntu 22.04.5 LTS（Jammy Jellyfish） | JetPack 6 自带 |
| Linux 内核 | 5.15.148-tegra | 实测值；JetPack 6 / L4T R36.x（Orin 特征） |
| CUDA | 12.6 | GPU 计算（实机 Orin：计算能力 8.7） |
| cuDNN | 9.3.0 | 深度学习加速 |
| TensorRT | 10.3.0 | 模型推理优化；`.engine` 与 GPU 绑定，**须在目标机生成** |
| OpenCV | **4.10.0（源码编译 with CUDA，/usr/local，CUDA_ARCH_BIN=8.7）** | 视觉节点专用（编译方法见 §5.3）；apt 4.5.4 仅供 cv_bridge 等旧组件，不得与视觉节点混链 |
| ROS2 | Humble Hawksbill | 机器人中间件 |
| Python | 3.10.12 | 系统默认 |
| CMake | 3.22.1 | 构建工具 |
| GCC | 11.4.0 | C++ 编译器 |

> ⚠️ **【单一 OpenCV 铁律（V0.0.67/68 现场教训）】** 同一进程绝不允许混链两套 OpenCV（4.10 与 4.5.4 并存会破坏 `cv::Mat` 不变量，每帧必现 `setSize` 断言崩溃）。`vision_perception` 已**解耦 cv_bridge**（自实现 `imageMsgToMat()` 完成消息转换），其 CMake 强制 `OpenCV_DIR=/usr/local/lib/cmake/opencv4`；configure 日志必须包含指纹 `vision_perception: OpenCV 4.10.0 选自 /usr/local/lib/cmake/opencv4`，`ldd` 检查只允许 `so.410`、无 `4.5d`、无 `libcv_bridge`（验收命令见 §6）。

> 💡 **【开发者视角】** 视觉感知依赖 TensorRT + OpenCV CUDA，仅 NVIDIA Jetson 环境可用；CPU 部分算法可跨平台编译，但完整系统需在车载 Jetson 上运行。TensorRT `.engine` 与目标 GPU 绑定，**必须在目标机上用 trtexec 生成**（命令见 §6）。

---

## 4. 项目目录结构

基于设计文档 §4.2 的工作空间 `~/HunterEdge/src` 结构如下：

### 4.1 自定义功能包

| 包 | 用途 | 设计文档章节 |
|----|------|--------------|
| `hunter_bringup` | 全系统/模块化启动 launch、参数 config、行为树、URDF | §4.2 / §4.4 |
| `hunter_drivers/ch10x_driver` | CH10X IMU 驱动 | §3.3.3 |
| `hunter_perception/lidar_perception` | 激光感知（地面分割+欧式聚类+跟踪） | §5.1 |
| `hunter_perception/vision_perception` | 视觉感知（YOLOv8+TensorRT；已解耦 cv_bridge，强制链接 /usr/local OpenCV 4.10.0 CUDA，GPU/CPU 自适应预处理） | §5.2 |
| `hunter_agents/data_agent` | 数据采集上传：Kafka `telemetry`(10Hz)/`event`/`health`(1Hz) + SQLite 断点续传 + MinIO；**V0.4.0** telemetry 增可选 `safety` 段（订阅 `/safety/state` 与 `/safety/virtual_constraint`，未收到整段省略） | §14 |
| `hunter_agents/command_agent` | **V0.1.05 新增**：消费平台指令 `hunter.<vid>.command` → 复用既有 ROS 服务/话题执行 → 回执 `command_result`（白名单/TTL/幂等/超时护栏） | §14（扩展） |
| `hunter_agents/ota_agent` | OTA 升级（systemd 服务，消费 `ota_notify`、上报 `ota_status`） | §12 |
| `hunter_agents/remote_agent` | 远程操控（WebRTC + Kafka `remote_control` 消费驱动，systemd 服务） | §13 |
| `hunter_agents/sil_bridge_agent` | **V0.1.38 新增**：真 SIL 桥接——CARLA 传感器经 Kafka `carla.{sim_id}.edge_sensor` 注入车端**真实输入话题**，全栈 `/cmd_vel` 经 `carla.{sim_id}.edge_control` 回传仿真自车（**仅 SIL 联调启用，实车严禁**）；**V0.2.0（V0.4.0）统一时钟**：控制帧 sim_ts/step_id、boot 溯源 run_id/calib_version/seed；**V0.4.1 默认回退墙钟**（`use_sim_time: false`，显式 true 才用信封 sim_ts）+ 自动巡航 client 独立回调组；**V0.5.0 E-A/E-B**：`sil_clock_source: sim` 中继 `/clock` 并统一注入下游 `use_sim_time`，控制帧增可选 `quality` 字段（`recv/drop/seq_gaps/last_sim_ts/clock_stalled_ms`，对齐 HunterCore V1.30.0） | §15 |
| `hunter_agents/vil_guard_agent` | **V0.4.0 新增**：VIL 虚拟约束守卫——消费 `carla.{sim_id}.vil_constraint`（会话绑定/seq 去重 latest-wins/ttl 过期）→ `/safety/virtual_constraint`（String JSON），fail-open 空约束（**仅 SIL/VIL 联调启用，实车默认不部署**） | §15.12 |
| `hunter_common/hunter_kafka` | **V0.1.05 新增**：HunterCore Kafka 接入公共库——`/etc/hunter/kafka/kafka.properties` 单一可信源 → librdkafka 配置映射（SASL_SSL + SCRAM-SHA-512 + mTLS）、Topic 命名、acks 分档、手动提交 Consumer、`hunter-kafka-check` 自检 CLI | §12/§13/§14 |
| `hunter_common/hunter_msgs` | 自定义消息（DetectedObject/ChassisState/Trajectory/HunterStatus 等，含 AgileX 底盘消息） | §4.3 |
| `hunter_common/hunter_utils` | 公共工具函数库 | §4.2 |
| `hunter_perception/sensor_fusion` | 多传感器目标级数据融合（时间对齐 + 置信度门控 + 匈牙利关联 + 加权融合 + 可行驶区域） | §6 |
| `hunter_monitor/health_monitor` | 系统监控与健康管理 | §15 |
| `decision_making` | 模式仲裁决策（AUTO/REMOTE/ESTOP 状态机） | §13.5 |
| `auto_mission` | AUTO 模式自主任务调度（航点巡航/安全守护/建图控制） | 自主导航扩展 |
  | `hunter_safety/safety_guard` | 碰撞防护与运动学安全约束（scan 碰撞闸/阿克曼曲率钳制/分级预警/测试模式，速度链末级）；**V0.1.19（V0.4.0）虚拟约束仲裁**（默认关；ESTOP > 碰撞闸 > 虚拟约束 > 地图围栏） | §10.8 / §15.12 |

### 4.2 第三方依赖包（外部依赖，需按 §5 安装）

> 以下为设计文档 §4.2 定义的 vendor 外部依赖，**当前 `src/` 源码目录中不包含**，需按 §5 安装后随工作空间一起编译。

| 包 | 用途 |
|----|------|
| `ugv_sdk` | AgileX 官方 UGV SDK（底盘通信） |
| `hunter_ros2` | AgileX 官方 HUNTER ROS2 驱动 |
| `rslidar_sdk` | RoboSense LiDAR 驱动 |
| `realsense-ros` | Intel D435 相机驱动（ROS2） |
| `fast_lio2` | FAST-LIO2 雷达惯导里程计 |
| `robot_localization` | EKF 传感器融合 |
| `navigation2` | Nav2 导航栈（SmacPlanner、RPP、MPPI） |
| `yolo_trt_ros` | YOLO TensorRT 推理 ROS2 封装（可选） |

---

## 5. 依赖安装

在 Ubuntu 车载环境执行 `bash ./src/hunter_bringup/scripts/import_vendor.sh`，自动 git clone 全部第三方包。脚本会自动：

- **Nav2 跳过**：检测环境中是否已 apt 安装 `ros-humble-navigation2`，若已装则跳过 `navigation2` 源码编译（避免与二进制包同名冲突）；
- **yolo_trt_ros 去重**：仅保留 `src/jetson` 子包，其余同名 ROS 包自动禁用（重命名 `package.xml`）。

### 5.1 AgileX 底盘驱动（设计文档 §11.6）

```bash
cd ~/HunterEdge/src

# 安装 ugv_sdk
git clone https://github.com/agilexrobotics/ugv_sdk.git
cd ugv_sdk && mkdir build && cd build && cmake .. && make -j4

# 安装 hunter_ros2（humble 分支）
cd ~/HunterEdge/src
git clone -b humble https://github.com/agilexrobotics/hunter_ros2.git
```

### 5.2 其他第三方包

以下包可用 `apt` 安装二进制版本（更快更稳）：

```bash
sudo apt install -y ros-humble-navigation2 ros-humble-nav2-bringup
sudo apt install -y ros-humble-robot-localization
sudo apt install -y ros-humble-realsense2-camera
sudo apt install -y librdkafka-dev librdkafka++1 libsqlite3-dev libsasl2-dev libssl-dev libsasl2-modules   # data_agent/command_agent（Kafka SASL_SSL + mTLS + SQLite 缓存；libsasl2-modules 含 SCRAM 插件，实测属主包）
pip3 install confluent-kafka            # Python Agent（ota_agent / remote_agent / command_agent / hunter_kafka）
```

> ⚠️ **【SCRAM 机制必装（V0.1.05）】** 接入口要求的 `SCRAM-SHA-512` 由 Cyrus SASL 插件 `libscram.so` 提供，**缺它必报 `No worthy mechs found`**，表象极像口令错或网络不通，是现场最易误判的一条（详见 §7.7、Deployment_Guide §5.6.3）。
> **包名坑（jammy 实测）**：Ubuntu/Debian **没有** `cyrus-sasl-scram` 这个包（那是 RHEL/openSUSE 的名字，照它装会直接 `Unable to locate package`）。
> **属主包（HUNTER-001 实机定论）**：`dpkg -S /usr/lib/aarch64-linux-gnu/sasl2/libscram.so` → **`libsasl2-modules:arm64`**（不是先前根据官方 amd64 清单推的 `libsasl2-modules-gssapi-mit`）；但判据一律以**插件文件在不在**为准，包名只当处置提示。
> **查法与陷阱**：判可用性一律用 `ls /usr/lib/*/sasl2/libscram.so`（**单模式查**：写成 `ls A B` 时任一操作数不存在就返回非 0，会把“已装”误判为“缺失”），属主包用 `dpkg -S <那个文件>` 现查（`dpkg -L` 与 `dpkg -S` 可能不一致，以 `dpkg -S` 为准）。**同名陷阱**：Ubuntu 里有个叫 `scram` 的包，它是概率风险分析工具，与 SASL 无关，别拿它当替代方案。上述依赖与证书落盘可由 `scripts/hunter_core_setup.sh` 一次性完成（它按插件文件在不在来决定装什么，并把实机的属主包直接打到日志里）。

以下包需源码编译（vendor 源码）：

```bash
cd ~/HunterEdge/src
git clone https://github.com/RoboSense-LiDAR/rslidar_sdk.git                 # LiDAR 驱动
git clone https://github.com/wyf-yfw/TensorRT_YOLO_ROS2.git yolo_trt_ros     # YOLO TensorRT（可选，仅保留 src/jetson）
```

> ⚠️ **【运维视角】** 上述第三方仓库地址/分支以各项目官方文档为准；`ugv_sdk`、`hunter_ros2` 安装见 §5.1（源自设计文档 §11.6）。`navigation2`、`robot_localization`、`realsense2_camera` 建议用上文 `apt` 安装。

### 5.3 车载环境 OpenCV 4.10.0 CUDA 源码编译（必做；设计文档未覆盖，V0.0.69 实测定案）

`vision_perception` 的 GPU 预处理（`cv::cuda::GpuMat` 上下传 / `cuda::resize` / `cuda::cvtColor`）依赖带 CUDA 模块的 OpenCV 4.10.0，安装于 `/usr/local`（源码目录示例 `~/opencv_build`）。**编译 ARCH 必须匹配实机 GPU**（Orin=8.7 / Xavier=7.2），先确认设备再选参数：

```bash
# ① 确认设备（决定 CUDA_ARCH_BIN，勿照抄教程）
cat /proc/device-tree/model        # → NVIDIA Jetson AGX Orin Developer Kit ⇒ ARCH=8.7

# ② 配置（Orin 全量 CUDA 编译约 1~2 小时；FFMPEG/GTK3/Python 绑定均需保留）
cd ~/opencv_build/opencv-4.10.0/build
cmake -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_INSTALL_PREFIX=/usr/local \
      -DCUDA_ARCH_BIN=8.7 -DCUDA_ARCH_PTX=8.7 \
      -DWITH_CUDA=ON -DWITH_FFMPEG=ON -DWITH_GTK=ON \
      -DBUILD_opencv_python3=ON \
      -DOPENCV_EXTRA_MODULES_PATH=~/opencv_build/opencv_contrib-4.10.0/modules ..
# ③ 编译安装；若此前 sudo 操作残留 root 属主文件导致 configure 报 Permission denied，先修复属主
sudo chown -R $USER:$USER ~/opencv_build
make -j12 && sudo make install
# ④ 验证：CUDA 内核须包含 sm_87（旧库曾误编 sm_72，GPU 调用报 -217 no kernel image）
cuobjdump --list-elf /usr/local/lib/libopencv_cudawarping.so.410   # 应见 sm_87.cubin
python3 -c "import cv2; print(cv2.__version__)"                    # 应为 4.10.0
```

> ⚠️ **【教训】** ARCH 与设备不符时，GPU 内核运行报 `error (-217) no kernel image is available for execution on the device`；节点代码已内置一次性降级 CPU 兜底（感知不断流，见 §13.8），但**环境必须按上表重编修正**，重启节点后自动恢复 GPU。`sudo make install` 在旧 build 目录执行可完整保留既有配置（FFMPEG/GTK3/Python 绑定）；`CUDA_ARCH_PTX=8.7` 保留 JIT 回退能力。

---

## 6. 编译步骤

```bash
cd ~/HunterEdge
colcon build --symlink-install
source install/setup.bash
```

**编译指定包**（可加速联调）：

```bash
# 仅编译自定义功能包
colcon build --packages-select hunter_msgs hunter_bringup lidar_perception
```

> 💡 **【开发者视角】** `--symlink-install` 使 Python 脚本与 launch 文件在源码修改后无需重新编译；若修改了 `.msg` 或 C++ 头文件，则需重新 `colcon build` 该包。

**vision_perception 专项（V0.0.68 起）**：

- CMake 强制 `OpenCV_DIR=/usr/local/lib/cmake/opencv4`（EXISTS 守卫 + CACHE 写法），configure 日志必须出现 `vision_perception: OpenCV 4.10.0 选自 /usr/local/lib/cmake/opencv4` 与 `GPU preprocessing enabled`（无 CUDA OpenCV 时自动走 CPU 路径并打印 `CPU preprocessing`，不算错误）；
- symlink-install 工作区重编该包须先清净：`rm -rf build/vision_perception install/vision_perception && colcon build --packages-select vision_perception`；
- 编后自检：`ldd install/vision_perception/lib/vision_perception/vision_perception_node | grep opencv` → 全部 `so.410`、零 `4.5d`、无 `libcv_bridge`（命中即为混链根因修复态）。

**TensorRT 引擎（`.engine` 与 GPU/设备绑定）**：换机、重装 JetPack 或重编 OpenCV 后需在目标机重新生成：

```bash
trtexec --onnx=yolov8s.onnx --saveEngine=/data/models/yolov8s.engine --fp16
```

---

## 7. 快速启动

先加载环境（每次新终端都需要）：

```bash
source ~/HunterEdge/install/setup.bash
```

### 7.1 全系统启动（设计文档 §4.4）

```bash
ros2 launch hunter_bringup hunter_full.launch.py
```

启动顺序（按设计文档 §4.4）：传感器驱动 → CAN 驱动 → 定位 → 感知 → 融合 → 决策 → 规划 → 控制 → Agent → 监控。

**可选参数开关**：

| 参数 | 默认 | 说明 |
|------|------|------|
| `use_perception` | `true` | 是否启动感知模块 |
| `use_navigation` | `true` | 是否启动 Nav2（`use_autonomous_nav=true` 时自动禁用） |
| `use_data_agent` | `true` | 是否启动数据采集 Agent（`telemetry`/`event`/`health` 上云） |
| `use_command_agent` | `true` | 是否启动平台指令接入 Agent（消费 `command`、回执 `command_result`；无接入包时会告警降级，不影响其余模块） |
| `use_autonomous_nav` | `false` | 是否启动自主导航全栈（建图/巡航） |
| `autonomous_nav_mode` | `nav` | `nav`=导航巡航模式，`mapping`=建图模式 |
| `map_yaml_path` | `/home/agilex/HunterEdge/maps/hunter_map.yaml` | 导航模式地图 YAML 路径 |
| `map_file_path` | `/home/agilex/HunterEdge/maps/hunter_map.pcd` | 建图模式 PCD 保存路径 |

### 7.8 上电自动启动（生产运行方式，V0.1.06）→ 详见 §13.10

生产现场**不再手工敲命令**：上电后由 systemd 按依赖链自动拉起，四个需求一次落地：

```bash
# 上电即自动执行（hunter-can.service → hunter-edge.service）
#   ① 底盘 CAN：ip link set can2 down/type can bitrate 500000/up + candump 抓帧验证
#   ② HunterEdge 整栈启动 → 车辆进入自动驾驶准备状态（定位/感知/Nav2/auto_mission 待命）
#   ③ 车端与运营端建立连接：telemetry 10Hz / health 1Hz / event 事件即发
#   ④ 收到平台自动驾驶指令 → 进入相应模式，并按 Kafka 消息格式回传 command_result

systemctl status hunter-can hunter-edge        # 开机链路状态
journalctl -u hunter-can -u hunter-edge -b -f  # 开机时序日志

# 现场手工走同一条路径（排查用；等价于开机自启）
bash src/hunter_bringup/scripts/hunter_edge_up.sh
# 仅复跑 CAN 上电与抓帧验证（退出码 0/1/2/3）
sudo bash src/hunter_bringup/scripts/hunter_can_up.sh

# 建图模式上电自启：改 /etc/hunter/agent_env.sh 的 HUNTER_EDGE_NAV_MODE=mapping
sudo systemctl restart hunter-edge
```

> ⚠ 顺序即安全：`hunter-edge.service` 用 `Requires=hunter-can.service` +
> `After=hunter-can.service network-online.target` 声明依赖——**底盘 CAN 通信没起来，
> 整栈不会启动**（避免把车挂到“AUTO 待命”却连不上底盘）。CAN 服务为 `Type=oneshot`
> +`RemainAfterExit`，上电后适配器掉线可用 `sudo systemctl reload hunter-can` 重新拉起。

### 7.9 平台指令接入（需求④：接收自动驾驶指令并进入相应模式，V0.1.06）

平台下发到 `hunter.<vehicle_id>.command` 的指令由 `command_agent` 消费，落地仍复用既有
ROS 服务/话题（**不新增任何话题/消息**），并按契约回执 `command_result`：

| 平台 `command_type` | 车端动作（内部名） | 说明 |
|---|---|---|
| `enable_auto_driving` | `MISSION_START` | 契约示例（`command.schema.json` examples[0]）→ 启动自主任务，进入自动驾驶 |
| `disable_auto_driving` | `MISSION_STOP` | 退出自动驾驶（停止自主任务） |
| `MISSION_START` / `MISSION_STOP` / `MAP_CONVERT` / `WAYPOINT_SAVE` / `WAYPOINT_CLEAR` / `ESTOP_ENGAGE` / `ESTOP_RELEASE` / `TEST_MODE_ON` / `TEST_MODE_OFF` / `REMOTE_RELEASE` / `STATUS_QUERY` / `HEARTBEAT_ACK` | 同名 | 车端内部动作名，保持可用 |

> ⚠ 平台侧 `command_type` 取值域**尚未定稿**（HunterCore 契约标 pending #17），
> 因此映射表做成**配置**（`command_agent_params.yaml` 的 `command_type_aliases`，
> 形态 `["平台类型=车端动作", ...]`）：定稿后只改 YAML、不动代码。

### 7.2 仅启动感知

```bash
ros2 launch hunter_bringup perception.launch.py
```

### 7.3 仅启动定位 + 导航

```bash
ros2 launch hunter_bringup localization.launch.py
ros2 launch hunter_bringup navigation.launch.py
```

### 7.4 启动数据采集 Agent

```bash
ros2 launch hunter_bringup data_agent.launch.py
```

### 7.5 自主导航模式启动

详见 [§10 自主导航模块](#10-自主导航模块)，快速命令：

```bash
# 全系统 + 在线建图（边建图边记录航点）
ros2 launch hunter_bringup hunter_full.launch.py \
  use_autonomous_nav:=true \
  autonomous_nav_mode:=mapping \
  map_file_path:=/home/agilex/HunterEdge/maps/hunter_map.pcd

# 全系统 + 自主航点巡航（加载已有地图）
ros2 launch hunter_bringup hunter_full.launch.py \
  use_autonomous_nav:=true \
  autonomous_nav_mode:=nav \
  map_yaml_path:=/home/agilex/HunterEdge/maps/hunter_map.yaml
```

> ⚠️ **【巡航前置检查（V0.0.95 实车教训）】** 切 AUTO 前确认：① 车头正前方 **≥2m** 净空
> （V0.0.94 实车即因起点正前方 ~1m 处障碍 + 航点[0]与车位重合，出现原地抖动不前进）；
> ② `waypoints` 首点与车辆起始位姿距离 **>0.30m**（否则该航点被判“已到达”跳过；全部航点
> 都在 0.30m 内会直接 FAULT 锁存）；③ 相机彩色流正常（`ros2 topic hz /camera/camera/color/image_raw`），
> 否则避障退化为单雷达源（见 §13.8 相机全程 0Hz 条目）。

> 💡 **【开发者视角】** 模块化启动便于逐模块联调；`hunter_full.launch.py` 的参数开关见上表（设计文档 §4.4）。

### 7.6 坐标系与 TF 树（V0.0.93 方案A 修订）

每条 TF 边严格**单一发布者**（打架是 V0.0.93 之前“无法自主巡航”根因）：

| TF 段 | 发布者 | 说明 |
|-------|--------|------|
| `base_link → rslidar` / `camera_color_optical_frame` / `imu` | `robot_state_publisher`（URDF 静态外参，文档 7.4/附录D） | 相机外参唯一来源（`camera_color_joint`：xyz 0.40/0/0.30，rpy 0/-π/2/π/2） |
| `odom → base_link` | **FAST-LIO2**（`laserMapping.cpp` 唯一广播；底盘 `hunter_base` 与 EKF 均 `publish_tf=false`） | LIO 紧耦合里程计；帧名已归一（原 camera_init/body） |
| `map → odom` | **`hunter_relocalization`**（NDT 点云配准，V0.0.93 新增；V0.0.94 将 TF 广播与 NDT 解耦） | 将实时点云对齐先验全局 .pcd；替代 AMCL。**V0.0.94**：NDT 低频（2Hz）精炼 `T_map_odom_`，另用 **20Hz 定时器持续广播 `map→odom`**（取最新缓存值）避免下游外推失败；位姿刷新只由跳变闸门 `step_ok`+`fit<=fitness_hard_ceiling` 决定（运动时不冻结、可回弹），`fit<=fitness_max` 仅决定对外协方差置信度（带 `diverge_tolerance_cycles` 去抖） |

- `realsense2_camera` 驱动在 `hunter_full.launch.py` 中固定传入 **`publish_tf: 'false'`**：驱动自建 `camera_link` 树与 URDF 对 `camera_color_optical_frame` 构成同 frame 双父，TF 树分裂为 `base_link` / `camera_link` 两棵，sensor_fusion `lookupTransform` 必败（报 `TF unconnected trees`，V0.0.70 现场问题）；驱动 TF 无任何消费者（相机外参唯一来源是 URDF；`align_depth` 在驱动内部完成不依赖 ROS TF），关闭无副作用，仅 RViz 少显示 realsense 原生 TF 视角；
- 验证：`ros2 run tf2_ros tf2_echo base_link camera_color_optical_frame` 应输出 translation (0.40, 0.00, 0.30)、rotation 对应 rpy (0, −π/2, π/2)；调试可用 `ros2 run tf2_tools view_frames` 导出 frames.pdf 确认全树单棵连通。

### 7.7 HunterCore 车端接入部署与自检（V0.1.05）

车端与 HunterCore 平台的**全部**数据交互以平台按车下发的**接入包**为唯一可信源（`kafka.properties` + `ca-cert.pem` + `client-cert.pem` + `client-key.pem`），**仓内 YAML 不得出现任何凭据**。接入前提：§5.2 依赖已装齐（尤其 SCRAM 插件 `libscram.so`——以 `ls /usr/lib/*/sasl2/libscram.so` 为准，属主包随架构不同）、车-平台网络可达、系统**已校时**（时间漂移会让 TLS 必失败）。

```bash
# 前置：接入包不在仓库内，需先从开发机拷到车上（scp / U 盘），否则第一步就报“接入包目录不存在”
ls -l ~/HUNTER-001-bundle/HUNTER-001      # 应见 kafka.properties + 三个 .pem

# 一键部署：依赖 → 接入包落盘(/etc/hunter/kafka) → 参数落盘(/etc/hunter) → 编译 → 自检 → systemd
cd ~/HunterEdge
sudo bash src/hunter_bringup/scripts/hunter_core_setup.sh \
  --bundle ~/HUNTER-001-bundle/HUNTER-001
# --user / --ws 一般不写：默认取 sudo 调用者与其家目录下的 HunterEdge（显式写则必须是车上真实存在的用户）
# 云端不可达时先只查本地配置/证书：追加 --offline
# 常用开关：--skip-deps / --skip-build / --no-systemd / --force-config / --force-key

# 改完 SCRAM 口令或 /etc/hunter/*.yaml 后的重跑：**不需要再传 --bundle**
# （/etc/hunter/kafka 四件套齐时脚本自动复用现场凭据并跳过步骤②，不碰已部署的凭据）
sudo bash src/hunter_bringup/scripts/hunter_core_setup.sh --skip-deps
```

> ⚠️ **【口令写入是人工动作】** 接入包模板里 `sasl.jaas.config` 的 `password="<SCRAM_PASSWORD>"` 需由运营/现场负责人**手工**换为平台分配的真实口令；脚本与日志均不经手该值。未替换时 `hunter-kafka-check` 会直接失败（退出码 10），**不要当网络问题排**。**写入口令后可放心重跑部署脚本**：包内仍是占位符时，步骤② 保留现场已写入真值的 `kafka.properties`（仅用 `grep -q` 判占位串，不输出内容），要强制用包内容覆盖才加 `--force-config`。

部署完成后，`ros2 launch hunter_bringup hunter_full.launch.py` 会随栈拉起 `data_agent` + `command_agent`；`ota-agent` / `remote-agent` 为 systemd 服务（由脚本步骤⑥ 安装并 `enable`）。日常核验：

```bash
source ~/HunterEdge/install/setup.bash
hunter-kafka-check                # 全量七层自检（含 SASL 机制插件层与端到端投递证实）
hunter-kafka-check --offline      # 仅本地配置/证书/机制层
./src/hunter_bringup/scripts/hunter_status.sh   # 第 8 段输出「HunterCore 接入」状态
```

> ⚠️ **【`hunter-kafka-check: command not found`（退 127）是正常的，直到你跑过一次部署脚本】** ament **只把 `<prefix>/bin` 加进 PATH**，而 ament_python 的 `console_script` 实际装在 `<prefix>/lib/<pkg>/` 下（本仓实测：`install/hunter_kafka/lib/hunter_kafka/hunter-kafka-check`），所以**光 `source install/setup.bash` 并不会让这个命令可用**。两种解法：
> ① 跑一次 `hunter_core_setup.sh`（步骤⑤ 会往运行用户的 `~/.local/bin/` 装一个不依赖包元数据的命令包装，**新开一个 shell** 后 `hunter-kafka-check` 直接可用；未重登则用 `~/.local/bin/hunter-kafka-check`）；
> ② 不依赖任何安装、现在就能跑的等价命令：`cd ~/HunterEdge && PYTHONPATH=src/hunter_common/hunter_kafka python3 -m hunter_kafka.diagnose`（可自行 `alias` 成短名）。

> ⚠️ **【报 `PackageNotFoundError: No package metadata was found for hunter-kafka`】** 这是直接拿**绝对路径**跑 setuptools 生成的入口脚本所致（`load_entry_point` 包装需要包元数据在 `PYTHONPATH` 上；`sudo` 下的 root 环境尤其不带）。它是解释器报错（退出码 1），**不是链路结论**，也不在 10~60 这套退出码里：改用上面的 `python3 -m hunter_kafka.diagnose`（或部署脚本装的 `~/.local/bin/hunter-kafka-check` 包装），它们不依赖包元数据（部署脚本 ⑤ 已自动补 `PYTHONPATH`，并在遇到退出码 1 时自动改走源码跑法）。

> ⚠️ **【报 `cannot import name 'AdminClient' from 'confluent_kafka'`】** **不是没装库**：`AdminClient` 属于 `confluent_kafka.admin` 子模块，顶层不重导出（早期代码写成 `from confluent_kafka import AdminClient`，已在本版修正）。因此车上仍见到这条 = 跑的是**旧版代码**，先把仓同步到车上（`--symlink-install` 下 `src/` 里的 `.py` 同步即生效，无需重编）；同步后还报，才是库本身过旧：`sudo pip3 install -U confluent-kafka`（部署脚本 ① 的依赖判据已改为直取 `admin.AdminClient`，不只看 `import confluent_kafka` 成不成功）。

> ⚠️ **【报 `ssl.key.location failed: … Permission denied`（常伴 Traceback + 退 1）】** **不是 TLS 故障，也不是权限“不够大”，而是属主不对**：私钥按契约给 0600，而 0600 的**组位与其他位都是 0**，所以装成 `root:<组> 0600` 时，以 `agilex` 跑的进程（自检、`data_agent`）**根本打不开自己的私钥**——前 5 层全绿、到建客户端才崩就是这一类。处置（一条命令）：
> `sudo chown agilex:agilex /etc/hunter/kafka/client-key.pem /etc/hunter/kafka/kafka-client.p12 && sudo chmod 600 /etc/hunter/kafka/client-key.pem`，
> 或直接重跑 `hunter_core_setup.sh`（步骤②.1 会收敛属主并以运行用户身份**实测能真打开**）。本版自检已在**第 1 层**逐件真打开凭据并直接给结论，不会等到第 6 层才报 OpenSSL 原文。

**退出码与处置**（逐层递进，前一层失败即短路）：

| 退出码 | 含义 | 首要处置 |
|---|---|---|
| `0` | 全部通过 | 看平台侧该车 `last_online_time` 是否刷新（**联调唯一判据**） |
| `10` | 参数/文件 | 四件套是否齐全、SCRAM 口令是否仍为占位符、`vehicle_id` 能否推出；**接入包未拷到车上/路径层级传错**也归本类 |
| `20` | TLS/证书 | 先 `timedatectl` 校时；再查证书有效期、CN 是否等于 `vehicle_id`、私钥是否 **0600 且属主为运行用户**（报 `ssl.key.location failed: … Permission denied` 就是这一条） |
| `30` | 认证 | SASL 用户名/口令、账号是否已在平台开通、是否缺 SCRAM 插件（`ls /usr/lib/*/sasl2/libscram.so`；无输出则 `sudo apt install -y libsasl2-modules`——**实机 `dpkg -S` 确认的属主包**） |
| `40` | 网络 | `bootstrap.servers` 的 IP:端口需与 broker `advertised.listeners` 一致 |
| `50` | Topic/ACL | 平台未按该车建满 8 个 Topic，或账号无 describe/write 权限 |
| `60` | 投递 | broker 可达但 leader 异常；看 `data_agent` 是否已转 SQLite 缓存 |

> 📌 **退出码按“真因”而非“发在哪一层”**：握手（第 6 层）与投递（第 7 层）的错误都会先按**错误文本关键字**、再按**错误码常量名**归类（常量数值随 librdkafka 版本变，不硬编码数值）——所以投递阶段碰上 `SASL authentication failed` 会报 **30**、`Topic authorization failed` 会报 **50**、`No worthy mechs found` 会报 **30** 并直指缺 SCRAM 插件，而不是一律归到 60（旧写法会把“口令错”伪装成“投递故障”）。

完整 Topic 契约、凭据红线与服务部署细节见 [§11.3](#113-huntercore-车端接入契约v0105) 与 `Deployment_Guide.md` §5.6。

---

## 8. ROS2 关键话题总览

（依据设计文档 §17.1 内部 ROS 接口汇总）

| 话题名 | 消息类型 | 频率 | 用途 |
|--------|----------|------|------|
| `/lidar_points` | `sensor_msgs/PointCloud2` | 10Hz | 激光雷达点云（rslidar_sdk 发布） |
| `/camera/color/image_raw` | `sensor_msgs/Image` | 30Hz | D435 RGB 图像 |
| `/camera/depth/image_rect_raw` | `sensor_msgs/Image` | 30Hz | D435 深度图 |
| `/imu/data` | `sensor_msgs/Imu` | 100Hz | IMU 数据（CH10X） |
| `/chassis/state` | `hunter_msgs/ChassisState` | 10Hz | 底盘状态（hunter_ros2 发布） |
| `/chassis/feedback` | `hunter_msgs/ChassisState` | 50Hz | 底盘运动反馈 |
| `/perception/lidar_objects` | `hunter_msgs/DetectedObjectArray` | 10Hz | 激光检测结果 |
| `/perception/vision_objects` | `hunter_msgs/DetectedObjectArray` | 15Hz | 视觉检测结果 |
| `/perception/fused_objects` | `hunter_msgs/DetectedObjectArray` | 10Hz | 融合目标 |
| `/perception/freespace` | `nav_msgs/OccupancyGrid` | 10Hz | 可行驶区域 |
| `/localization/odom` | `nav_msgs/Odometry` | 50Hz | 融合定位结果 |
| `/Odometry` | `nav_msgs/Odometry` | 10Hz | FAST-LIO2 里程计（**auto_mission mapping cruise 的巡航反馈源**；SIL 由 sil_bridge 用仿真真值发布，与 `/localization/odom` 严格同源） |
| `/planning/behavior_state` | `hunter_msgs/BehaviorState` | 10Hz | 决策行为状态 |
| `/planning/trajectory` | `hunter_msgs/Trajectory` | 10Hz | 规划轨迹 |
| `/control/command` | `hunter_msgs/ChassisCommand` | 50Hz | 最终控制指令 |
| `/remote/command` | `hunter_msgs/ChassisCommand` | 20Hz | 远程控制指令 |
| `/system/health` | `hunter_msgs/SystemHealth` | 1Hz | 系统健康状态 |
| `/auto_mission/status` | `std_msgs/String` | 10Hz | 自主任务状态（IDLE/MAPPING/WAITING_LOCALIZE/NAVIGATING/OBSTACLE_AVOID/ESTOP/FAULT） |
| `/auto_mission/current_waypoint` | `std_msgs/Int32` | 事件 | 当前执行的航点索引 |
| `/pcd_to_map/status` | `std_msgs/String` | 事件 | PCD→地图转换状态（IDLE/CONVERTING/DONE/ERROR） |
| `/navigate_to_pose` (action) | `nav2_msgs/NavigateToPose` | — | Nav2 单点导航 action 接口（方式B 外部下发） |
| `/safety/state` | `std_msgs/String` | 2Hz | safety_guard 分级预警心跳（状态\|原因；OK/SLOWDOWN/COLLISION_STOP/SCAN_TIMEOUT/CMD_TIMEOUT/ESTOP_PASS/TEST_ABORTED/MAP_EDGE_SLOWDOWN/MAP_EDGE_STOP；**V0.1.19 增 VIRTUAL_SLOWDOWN/VIRTUAL_STOP**） |
| `/safety/virtual_constraint` | `std_msgs/String` | 10Hz（latest-wins） | **V0.4.0** vil_guard_agent 发布的虚拟约束 JSON（**只含约束不含指令**；reliable KEEP_LAST(1)；safety_guard `enable_virtual_constraint=true` 才消费，超时 fail-open） |
| `/safety/test_mode` | `std_msgs/Bool` | 事件 | 自动驾驶测试模式开关（true 开启 0.3m/s 限速+严阈值+异常自动中止，V0.0.89） |
| `/cmd_vel_nav` | `geometry_msgs/Twist` | 20Hz | controller_server 原始速度指令（safety_guard 测试模式监控其断流） |
| `/cmd_vel` | `geometry_msgs/Twist` | 20Hz | 最终速度指令（mapping 模式由 `auto_mission` **独占发布**；nav 模式经 `safety_guard`；SIL 由 sil_bridge **订阅**并回传仿真，不改所有权） |
| `/local_costmap/costmap` | `nav_msgs/OccupancyGrid` | 5Hz（= `publish_frequency`） | 局部代价地图整图（帧 `odom`）；**V0.1.00 起被 `auto_mission` 订阅用作“车身近身假障碍占位”诊断**，需 `local_costmap.always_send_full_costmap: true` 才会在几何不变时持续发整图 |

> 自定义消息定义见设计文档 §4.3（`hunter_msgs`）。
>
> ⚠️ **实际运行说明**：话题表为设计文档 §17.1 定义的设计接口。实际实现中：`/control/command` 由 `decision_making` 模式仲裁后发布（而非 §17.1 所述 nav2_controller）；`/planning/behavior_state` 由 `decision_making` 发布（实际约 50Hz）；若使用 Nav2，其全局路径输出为 `/plan`（`nav_msgs/Path`），自定义 `/planning/trajectory`（`hunter_msgs/Trajectory`）需由规划模块按需发布。
>
> 📌 **SIL 模式话题所有权（V0.1.38）**：真 SIL 模式下 `/lidar_points`、`/camera/camera/*`、`/imu/data`、`/chassis/state`、`/localization/odom`、`/Odometry` 与 `odom→base_link`/`map→odom` TF 改由 `sil_bridge_agent` **独占发布**（真实传感器驱动与 LIO/EKF/NDT 不启动）；`/cmd_vel` 仍由 `auto_mission` 发布、桥接只订阅回传仿真。**严禁双发布者**（同名话题两个发布者会让点云/图像互相覆盖，感知结果不可信）。另注意相机话题是 RealSense **双层 namespace** `/camera/camera/color/image_raw`，写成 `/camera/color/image_raw` 会静默无消费者。详见 §15.3。

---

## 9. 系统控制模式

车辆支持三种控制模式，由**模式仲裁**节点管理（设计文档 §13.5），**切换优先级：`ESTOP > REMOTE > AUTO`**。

| 模式 | 控制源 | 说明 |
|------|--------|------|
| AUTO | 规划模块输出（Nav2） | 默认；远程未接管时生效 |
| REMOTE | Remote Agent 远程指令 | 平台发起远程操控，操作员接管 |
| ESTOP | 急停（v=0） | 急停按钮/碰撞风险/系统故障时触发 |

**关键行为**：

- **ESTOP 优先**：急停信号、底盘故障、CAN 通信丢失均立即切换到 ESTOP，输出零速度 + 紧急制动（设计文档 §16.2）。
- **REMOTE 接管**：远程指令覆盖自动驾驶输出（设计文档 §13.4），最高限速 2.0 m/s，指令超时 500ms 自动停车。
- **AUTO 默认**：无急停、无远程接管时，使用 Nav2 规划输出的控制指令。

---

## 10. 自主导航模块

`auto_mission` 包实现 AUTO 模式下的完整自主导航能力，包含**建图模式**与**定位导航模式**，以及三个自动化工具节点，消除建图、转换、航点采集三项手动操作。

### 10.1 模块架构

```
hunter_full.launch.py (use_autonomous_nav:=true)
└── hunter_autonomous_nav.launch.py
    ├── [mapping 模式]
    │   ├── fast_lio2_param_injector  ← 自动注入 pcd_save_en=true + 路径
    │   ├── auto_mission_node         ← 状态机（MAPPING 状态，不下发 goal）
    │   ├── pcd_to_map                ← 建图结束自动 PCD→PGM+YAML 转换
    │   │                               （V0.0.88：Ctrl+C 退出时派生独立会话后台
    │   │                                进程兜底，等 FAST-LIO2 把 PCD 写完整后转换，
    │   │                                日志 maps/pcd_to_map_final.log）
    │   └── waypoint_recorder         ← /clicked_point 自动写入航点 yaml
    └── [nav 模式]
        ├── fast_lio2_param_injector  ← 自动注入 pcd_save_en=false
        ├── map_server                ← 加载静态 PGM 地图
        ├── Nav2 全栈                 ← 使用 autonomous_navigate.xml 扩展行为树
        ├── auto_mission_node         ← 状态机（航点巡航/安全守护）
        └── safety_guard              ← 碰撞闸（V0.0.85/86：scan 急停/限速 + 阿克曼
                                          曲率钳制 + 速度硬限 + 测试模式，速度链末级，
                                          发布 /cmd_vel 至底盘）

```

### 10.2 AUTO 进入条件（全部满足才允许导航）

| 条件 | 检测方式 |
|------|----------|
| `decision_making` 输出 `mode == "AUTO"` | 订阅 `/planning/behavior_state` |
| 无急停信号 | 订阅 `/estop` |
| `SystemHealth` 非 `CRITICAL` | 订阅 `/system/health` |
| 定位协方差迹 ≤ 0.5（可配） | 订阅 `/localization/odom` 协方差对角元素 |
| **全局重定位(NDT) x+y 方差和 ≤ 0.10（可配，V0.0.93）** | 订阅 `/relocalization/pose`（hunter_relocalization 收敛时小协方差、未收敛时大协方差。**V0.0.94**：NDT 位姿刷新与对外置信度解耦——`fit<=fitness_max` 仅决定协方差且带 `diverge_tolerance_cycles` 连续失败去抖，运动畸变帧仍持续跟踪不冻结，避免虚假未收敛致秒退 IDLE） |
| 感知数据新鲜度 ≤ 2s（可配） | 订阅 `/perception/fused_objects` 时间戳 |

### 10.3 任务状态机

```
IDLE ──[AUTO条件满足]──→ WAITING_LOCALIZE ──[收敛]──→ NAVIGATING
IDLE ──[mapping模式]──→ MAPPING
NAVIGATING ──[障碍物 < warn_dist]──→ OBSTACLE_AVOID ──[路清]──→ NAVIGATING
NAVIGATING ──[障碍物 < stop_dist]──→ ESTOP
NAVIGATING ──[航点受阻：stall_detect_time 内净推进 < stall_move_eps
            或 单航点超时 goal_timeout]──→ 取消 goal → 清图重规划 → 换下一个可用航点
            └─ V0.1.00：失败计入【该航点】，达 max_wp_failures(3) 仅隔离该点
                        （冷却 wp_isolation_cooldown=120s 后自动重试）
NAVIGATING ──[航点已在 already_reached_dist 内 / 越界 / 占据栅格 / 净空不足
            / 不在可通行连通域（V0.1.00）]──→ 跳过并隔离该航点（不发 goal）
NAVIGATING ──[任务级连续失败达 max_consec_failures(12)、全部航点均被隔离、
            或 goal 连续被拒收]──→ FAULT
FAULT ──[静置 fault_hold_time(20s) 后周期自愈：诊断+清图+航点复判+三重门控通过]──→ IDLE
                                                （V0.1.00：自动复驶，无需人工解锁）
FAULT ──[模式离开 AUTO（遥控接管/降级）]──→ IDLE（全量复位，含清除地图不可达永久隔离）
任意状态 ──[非AUTO/急停]──→ IDLE / ESTOP
```

> **V0.1.00 任务层「自愈四件套」**（对应实车日志「任务已锁存（单航点导航超时连续达上限）…需将模式开关离开 AUTO 再切回」的彻底修复）：
> ① **逐航点隔离与轮转**：`WaypointRuntime{fail_count, isolated, permanent, isolated_at, last_reason}` 数组 `wp_rt_` 取代旧的跨航点总量 `wp_fail_count_`；`handleWaypointFailure()` 统一处置“放弃当前航点 → 逐点计数 → 即时诊断 → 清图重规划 → `advanceToNextAvailableWaypoint()`”。A/B/C 三个不同航点各失败一次不再拖垮整条任务。
> ② **近身假障碍自动诊断** `diagnoseSelfSurroundings()`：代价地图（车身框 + 外扩 `self_check_margin`）判“Nav2 认为近身有东西”× 激光/融合目标判“传感器确实看到东西”→ A∧¬B 即【假障碍占位】，连判 `self_check_confirm_count` 次后自动清图；结论直接写进 `[航点失败]`/`[FAULT]` 日志。⚠ 硬依赖 `nav2_params.yaml` `local_costmap.always_send_full_costmap: true`。
> ③ **地图可达性** `ensureReachabilityCache()` + `waypointReachabilityDetail()`：静态地图上“非占据、非未建图且净空 ≥ `reach_clearance`”的 8 邻域连通域（斜向需两侧正交格可通行）；航点不在车位连通域 → 永久隔离（不逐圈重复失败）；信息不足/预算截断一律“不可判定→放行”（宁误放勿误杀）。
> ④ **FAULT 自愈态** `faultRecoveryStep()`：静置 → 假障碍则清图 → 遍历航点复判（隔离到期推进 + 地图校验 + 可达性）→ 三重门控（AUTO 条件&Nav2 ACTIVE ∧ 可用航点≥1 ∧ 近身非真障碍包围）→ `resetMissionState()` 回 IDLE 自动重启；失败则按 `fault_retry_interval × 轮次`（上限 180s）退避重试，**永不锁死**。遥控接管后**切回 AUTO 即自动复驶**（`mainLoop()` 检测离开 AUTO 的下降沿做全量复位，回 IDLE 后由 IDLE 分支自动重启）。
>
> **V0.0.95 任务层两条旧防线**（仍有效）：
> ① **航点“已到达”预检**：航点与 `/relocalization/pose` 位置重合（≤ `already_reached_dist` 0.35m）
>    时视为已完成并跳过——goal 与自身位姿重合时 Smac 路径≈0 且要求终止朝向，阿克曼无法
>    原地转向，MPPI 会持续打满转向（日志 `set steering angle: ±0.386428 rad` 即曲率钳制上限
>    对应的最大内轮转角）而纵向零进挪，ProgressChecker(0.1m/10s) 必判 `Failed to make progress`；
> ② **受阻（stall）检测**：goal 在途且朝目标推进量 < `stall_move_eps`(0.15m) 持续 `stall_detect_time`(25s)
>    → 明确判“前方障碍无法绕行/航点无可达路径”，取消本 goal 并换点（**V0.1.00 起：失败计入该航点，不再直接 FAULT**），
>    日志给出可判读结论，避免“原地抖动 90s 后静默换点”。（V0.0.97 补：累计行程 ≥ `stall_path_allow_m` 1.0m
>    视为绕障机动中不判受阻；V0.0.98 补：换点重发经 `goal_cancel_settle_time` 静置门控，不再取消后 2ms 立即重发）
>
> **V0.0.96 任务层第三条防线 + 到达语义修正**：
> ③ **航点占据栅格 + 净空校验**（`waypoint_clearance_m` 0.50m）：发送前拒绝“落在静态地图障碍上/其
>    膨胀区内”的航点（现场 (5.0,0.0) 即此类，车开到该点后 Smac 持续抛 `Starting point in lethal space!`）；
> ④ **“ABORT 但已在到达半径内 ⇒ 判为完成”**：避免“车已到 0.07m 却因规划失败被整树 ABORT”被计成
>    航点失败而快速累积到 FAULT。
>
> **V0.1.00 发送前预检扩为三级**（`sendNextWaypoint()`）：隔离态（含到期复判）→ 地图四级校验 **+ 可达性**（不通过＝**永久隔离**）→ 已到达。全部被筛掉才 `enterFault`。

### 10.4 安全约束参数（`autonomous_nav_params.yaml`）

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `warn_obstacle_dist` | 1.5 m | 障碍物减速警告距离（V0.0.89 窄小测试场地档） |
| `stop_obstacle_dist` | 0.6 m | 障碍物急停距离（V0.0.89，略大于 footprint 前缘 0.45） |
| `obstacle_fov_deg` | 120° | 前向检测扇区 |
| `localize_cov_threshold` | 0.5 | 里程计（odom→base_link）定位协方差迹收敛阈值 |
| `amcl_cov_threshold` | 0.10 | 全局重定位(NDT)（map→base_link）x+y 方差和收敛阈值（**V0.0.93 语义由 AMCL 改为 NDT**；成员名沿用 amcl_*。hunter_relocalization 收敛时发布 covariance[0]=[7]=0.01（和=0.02）放行，未收敛时=100（和=200）拦截） |
| `localize_wait_timeout` | 15 s | 等待定位收敛超时（NDT 首帧即可收敛，保留 15s 供大场景首帧充分扫到特征） |
| `perception_timeout` | 2 s | 感知数据超时阈值 |
| `max_velocity` | 0.5 m/s | 巡航速度（V0.0.89 窄小测试场地低速档，与 MPPI vx_max/velocity_smoother/safety_guard 一致） |
| `loop_waypoints` | `true` | 完成所有航点后是否循环 |
| `max_wp_failures` | 3 | **V0.1.00 语义变更**：由「跨航点累计」改为【单个航点】连续失败上限——达上限只**隔离该航点**（冷却后自动重试），不再锁存整条巡航线；跳航点的任务级兜底由 `max_consec_failures` 负责。`<1` 强制回 1 |
| `goal_timeout` | 45 s | 单点导航超时（**V0.0.95 90→45**：受阻由 `stall_detect_time` 25s 内提前定性，本超时只兜底“缓慢但可达”的航点） |
| `obstacle_wait_timeout` | 30 s | 障碍物等待超时后触发 ESTOP |
| `already_reached_dist` | 0.35 m | **V0.0.95 新增；V0.0.97 由 0.30 上调**：航点“已到达”判定半径。航点与当前 map 系位姿距离 ≤ 此值时视为已完成并**跳过不发 goal**（修“目标=自身”退化 goal 死锁；0.304m 退化目标实例）。须 > 阿克曼停车精度且 ≥ 2× Nav2 `xy_goal_tolerance`(0.10m)，不宜 >0.4m。全部航点均在此半径内 → FAULT 锁存 |
| `stall_path_allow_m` | 1.0 m | **V0.0.97 新增**：绕障机动宽容——自本 goal 发出起**累计行程** ≥ 此值即视为“多点掉头/倒车绕障中”，即使净推进 <`stall_move_eps` 也不判受阻（放开倒车后正常绕障是“倒 0.4m→进 0.5m→再倒”多段机动，净推进可长期偏小）；兜底 `goal_timeout` 45s |
| `goal_cancel_settle_time` | 2.0 s | **V0.0.98 新增**：取消静置门控。本节点主动 cancel 旧 goal 后换点重发前等待旧结果收敛（CANCELED/ABORTED 先到即提前放行，超时兜底）——消除日志实证的“取消后 2ms 即发新 goal → 新 goal 被旧 BT 失败状态波及 ABORTED → fail_count 误累积→ FAULT”；<0.5 强制回 2.0，不建议 >5s；配套：`ABORTED + 本节点主动取消` 不计失败不换点 |
| `stall_detect_time` | 25 s | **V0.0.95 新增**：受阻判定时长。goal 在途且朝目标推进停滞 → 判“前方障碍无法绕行/航点无可达路径”，取消本 goal 并换点。须 > 一轮 Nav2 恢复周期（ProgressChecker 10s + 清图 + 受限倒车脱困） |
| `stall_move_eps` | 0.15 m | **V0.0.95 新增**：受阻判定位移下限（>2× 定位抖动）。**V0.0.96 判据改“朝目标推进量”**（= 发 goal 时到航点距离 − 当前距离）——倒车脱困会增大到目标距离（推进量为负）仍判受阻，位移标量会被“后退”骗过 |
| `waypoint_clearance_m` | 0.50 m | **V0.0.96 新增**：航点距最近**占据栅格**的最小净空。航点为占据栅格 / 净空不足 → 发送前拒绝并跳过（日志给实测值），全部被拒 → FAULT。必须 > Nav2 内切半径（footprint 半宽 0.32m）；必要性：滚动局部代价地图不含 static_layer，MPPI 不会避开仅存在于静态地图中的障碍，会把车开到该点，随后 Smac 持续报 `Starting point in lethal space!`（清图无效——`StaticLayer::reset()` 只置 `has_updated_data_` 并重新盖章） |
| **V0.1.00 需求①——逐航点隔离与轮转** | | |
| `wp_isolation_cooldown` | 120 s | 临时隔离（导航失败累计）冷却期满自动解除并清零该点失败数；【永久隔离】（地图不可达）也按本周期**复判**（重跑地图校验 + 可达性，通过即解除）——避免永久隔离成为新的死锁。`<10s` 强制回 10s |
| `max_consec_failures` | 12 | 任务级兜底：连续失败期间**一次都没成功到达**过，达此上限才进 FAULT（自愈态）。必须 > `max_wp_failures`（内部校验：不足则自动抬到 `max_wp_failures+2`，否则来不及轮转就锁存） |
| **V0.1.00 需求②——车身四周/脚底假障碍自动诊断（激光 + 相机交叉验证）** | | |
| `self_check_enable` | `true` | 总开关；关闭后诊断降级为“不可判定”，不再自动清图 |
| `self_check_interval` | 5.0 s | `NAVIGATING` 中周期巡检间隔（除周期巡检外，每次航点失败当下、每次 FAULT 自愈检查、进 FAULT 即刻均会跑一次） |
| `self_check_margin` | 0.35 m | 车身框外扩监视边距（“车身四周”）；置 0 则只查“脚底”（原始车身框内） |
| `self_check_box_front / _rear / _half_width` | 0.45 / 0.37 / 0.32 m | 车身框尺寸（base_link 系），**必须与 `nav2_params.yaml` 的 footprint 一致**；存在非正值则回退默认 0.45/0.37/0.32 |
| `self_check_cost_min` | 99 | 代价地图“占据”阈值（Nav2 `cost_translation_table`：0=自由、99=内切、100=致命、-1=未知）；clamp 到 [1,100] |
| `self_check_confirm_count` | 3 | 防抖：连判 N 次“假障碍”才触发自动清图（单帧噪声不致误动作） |
| `self_check_data_timeout` | 1.0 s | 代价地图 / 里程计 / 激光目标新鲜度阈值；超时则结论为“不可判定”（绝不误判、绝不误清图） |
| `local_costmap_topic` | `/local_costmap/costmap` | 诊断数据源 A（帧 `odom`）；⚠ **硬依赖 `nav2_params.yaml` `local_costmap.always_send_full_costmap: true`**——否则 `Costmap2DPublisher` 只在窗口几何变化时发整图，车辆停驻（正是需要诊断的时刻）时收到的是过期图 |
| `lidar_objects_topic` / `vision_objects_topic` | `/perception/lidar_objects` / `/perception/vision_objects` | 诊断数据源 B（激光 base_link 直接参与几何判定；相机原始帧为 `camera_color_optical_frame`，本节点**不引 TF 依赖**，只取其新鲜度/目标数参与结论描述；相机确认实体的几何判定由 `/perception/fused_objects` 承载） |
| **V0.1.00 需求③——航点可达性按地图范围判定** | | |
| `reachability_enable` | `true` | 旧四级校验（矩形界/未建图/占据栅格/净空）之上的**第五级**：可通行连通域 |
| `reach_clearance` | 0.35 m | 可通行格最小净空（≈内切半径 0.32 + 余量）；`<0.32` 自动抬到 0.35（过小会把实际过不去的窄缝判成连通） |
| `reach_recompute_dist` | 1.0 m | 车位移动超此距离才重建连通域（节流）；地图修订号 `map_revision_` 变化则必重建 |
| `reach_bfs_max_cells` | 400000 | BFS 预算（格数）；被截断时“不可达”结论不可靠 → **自动放行**（宁误放勿误杀）；`<10000` 强制回 10000 |
| **V0.1.00 需求④——FAULT 自愈** | | |
| `fault_auto_recover` | `true` | 置 `false` 可退回旧行为（只停驻等人工解锁） |
| `fault_hold_time` | 20 s | 进 FAULT 后首次自愈检查前的静置时长（留给障碍离开/人工移车）；`<5s` 强制回 5s |
| `fault_retry_interval` / `fault_retry_max_interval` | 30 s / 180 s | 自愈重试间隔随轮次递增（`interval × 轮次`，上限 `max_interval`）——防刷屏与慢死循环，但**永不锁死** |
| `max_mission_recoveries` | 5 | 超过此轮次后仅提高告警强度并给人工建议（不锁死） |

### 10.5 自动化工具节点

| 节点 | 可执行文件 | 解决的手动操作 |
|------|-----------|---------------|
| `fast_lio2_param_injector` | 同名 | 自动向 `fast_lio2` 注入 `pcd_save_en` + `map_file_path` |
| `pcd_to_map` | 同名 | 建图结束自动将 PCD 三维点云转换为 Nav2 栅格地图（.pgm + .yaml）；V0.0.88 起 Ctrl+C 退出时另派生**独立会话**后台转换进程兜底（等 FAST-LIO2 写完 PCD 后转换，日志 `maps/pcd_to_map_final.log`），并支持 `--finalize` 离线转换（无需 ROS） |
| `waypoint_recorder` | 同名 | 建图时 rviz2 点击即自动追加写入 `autonomous_nav_params.yaml` |

### 10.6 扩展行为树

`autonomous_navigate.xml` 在原 `navigate_to_pose.xml` 基础上新增：

- **定位门控**：`TransformAvailable(map→base_link)` 前置检查，定位不可用时立即阻断导航；
- **感知保鲜**：`TimeExpired(2s)` 哨兵，感知超时时清除局部代价地图并等待恢复；
- ~~动态减速~~（V0.0.82 移除 `SpeedController`：本 fork 该节点为按平滑速度调子树 tick 周期的装饰器，无"障碍物距离→限速"语义）；障碍物减速由 **MPPI** `CostCritic`/`PathAlignCritic`（近障碍自动降速，V0.0.93）+ approach 减速承担；
- ~~阿克曼后退~~（V0.0.89 移除，**V0.0.95 有条件恢复**）：`BackUp` 在 `FollowPath` 失败恢复序列中恢复为**受限倒车**（`backup_dist=0.45m`、`backup_speed=0.10m/s`、`time_allowance=10s`）。V0.0.89 移除的顾虑是“倒车把车倒进更差的致命栅格 + AMCL 位姿跳变”；V0.0.93 起全局定位改为 NDT 点云重配准（不依赖倒车运动模型），且 `safety_guard` 在指令为负时自动切换**后方走廊**判据（`footprint_rear+self_margin` 起算，后净空 < `stop_dist` 即零速），外加地图边界监护兜底；实车证明“纯非运动恢复”在“阿克曼 + 车头正对障碍”时**永远无法脱困**（V0.0.94 日志：车原地抖动 56s 零位移）。**配套改动**：`velocity_smoother.min_velocity[0]` 由 `0.0` → `-0.20`（该节点对全部速度源做绝对值钳制，置 0 会把倒车指令直接钳成 0 → “恢复行为报成功但车不倒”）；控制器/规划层的禁倒车由 MPPI `vx_min=0` + Smac `allow_reversing=false` 继续保证。**V0.0.97 升级——倒车能力下沉到控制器/规划器**：MPPI `vx_min 0.0→-0.20`（`PathAngleCritic` 据此自动由 `Reversing not allowed` 变 `Reversing allowed`）、`PreferForwardCritic.cost_weight 5.0→1.5`、`PathAngleCritic.reverse_penalty_weight 1.0→0.5`、新增 `vy_max: 0.0`；Smac `motion_model_for_search DUBIN→REEDS_SHEPP`（配 `reverse_penalty 1.5`/`change_penalty 0.3`）。原因：R_min 1.9m 的阿克曼绕开正前方障碍需**提前转向距离** `s ≥ √(2R·c) ≈ 1.33m`，车距障碍 <1.33m 时纯前进无解，必须“先退再转”或多点掉头（旧 `DUBIN` + `vx_min=0` 使正常路径不含倒车段，只能靠恢复行为倒 0.45m 后又被 1.0m 碰撞闸按停 → 满舵死磕至 FAULT）。⚠ 本 fork **`allow_reversing` 参数并不存在**（已核对 `nav2_smac_planner/src/smac_planner_hybrid.cpp` 只读 `motion_model_for_search/reverse_penalty/change_penalty`），倒车自由度只由 `motion_model_for_search` 决定。`Spin`（原地旋转）保持移除——阿克曼不能原地转向。
- ~~重规划提速~~（V0.0.85 1.0→2.0Hz，**V0.0.92 回退至 1.0Hz**）：实车复盘发现，2Hz 重规划在代价地图残留假障碍时会与脏图更新同频共振，导致控制器转向角全幅振荡（蛇形行驶）；1Hz + 起步清图同步门控（`clearCostmapsOnStart()`，V0.0.92）已足够覆盖动态障碍响应（safety_guard 物理碰撞闸 + MPPI 近障碍降速兜底），且不再放大感知噪声。**V0.0.94**：清图客户端类型由 `std_srvs/Empty` 修正为 Nav2 原生主类型 `nav2_msgs/ClearEntireCostmap`——CycloneDDS 下 `service_is_ready()` 的 graph 匹配只认主类型（`std_srvs/Empty` 仅序列化兼容副类型），误用 Empty 会导致清图门控永久 `global=PEND local=PEND`、goal 永不下发。

### 10.8 碰撞防护与安全约束（V0.0.85 新增 hunter_safety/safety_guard）

速度指令链最后一级物理安全闸，串联于 `velocity_smoother` 与底盘之间
（launch 重映射 cmd_vel_smoothed→cmd_vel_pre_safety，safety_guard 发布 /cmd_vel），
数据源为 /scan（pointcloud_to_laserscan 直出），**不依赖感知融合链**，与决策层
（auto_mission OBSTACLE_AVOID/ESTOP）、模式仲裁（decision_making）互为冗余：

| 能力 | 触发条件 | 动作 |
|------|----------|------|
| 碰撞急停（**V0.0.98 双判据**） | 行进中（\|v\|>0.03m/s）按**轨迹扫掠弧净空**、静止/蠕行按**直线走廊净空** < stop_dist(0.90m，**V0.0.97 由 1.0 重标定**，依据见 Deployment_Guide §5.5.1：必须 < 阿克曼绕障“提前转向距离”1.33m)；**V0.0.95 起带释放滞环**（恢复到 stop+0.25m 才放行） | 立即零速 COLLISION_STOP（日志标注净空来源「扫掠弧/直线走廊」） |
| 碰撞限速（**V0.0.98 双判据**） | 同上判据 < slow_dist(1.40m，**V0.0.97 由 1.8 重标定**，取“转向提前量 1.33m”量级，进入可转向区即已限速到 ≈0.2~0.3m/s——恰为绕障带速)；**V0.0.95 起带释放滞环**（恢复到 slow+0.20m 才全速） | 线性限速至 max×(d−stop)/(slow−stop)，SLOWDOWN |
| **轨迹扫掠弧碰撞闸（V0.0.98 核心）** | 行进中把指令 (v,w) 按阿克曼运动学积分真实轨迹（前 `reaction_lag` 0.4s 直线、其后圆弧 \|w\|≤\|v\|/1.9，弧长等步长 5cm、前瞻 ≤3m），车用包络盒（半宽 0.44m）逐步扫掠求首次接触，输出与走廊**同量纲**的纵向等价净空 | **绕得开就放行、真撞才拦**——修 V0.0.97 后“MPPI 能出绕障弧但被执行 0.1~0.3s 就被直线走廊闸按停”的安全/避障互斥死锁；⚠ 不能改回“弧/走廊取小”（取小即回到 V0.0.97 死锁）；静止/蠕行（≤`vel_trust_eps` 0.03）仍用走廊防抖，/scan 断流 fail-safe 回退走廊+SCAN_TIMEOUT |
| **阈值抖振抑制（V0.0.95）** | 净空在阈值附近微抖（实测 ±6mm：0.991↔1.006m） | 释放滞环使状态**不再每 0.1~0.2s 往返切换**（旧实现 56s 内 47 次 SLOWDOWN↔COLLISION_STOP，速度被反复归零 → 车“抖动不前进”+ 日志刷屏）；状态转移日志附带“滞环保持（释放阈值 X.XXm）” |
| **幽灵点门控（V0.0.95；V0.0.98 同弧生效）** | 判据源（走廊/弧）内最近回波纵向 ±`obstacle_cluster_span`(0.25m) 内回波点数 < `min_obstacle_points`(3)；弧判据下为接触后 0.2s×speed 弧长窗口内累计接触点 <3 | 判为孤立噪点（单束噪声/玻璃反光/雨雾），不作为刹车依据，2s 节流 WARN 输出诊断；真障碍必有数点以上回波（可调 2，设 1 即恢复旧行为） |
| 盲区一致性强制（V0.0.91；**V0.0.97 参数重标定**） | 配置的 stop_dist ≤ /scan `range_min`+0.15（急停区落在感知盲区内） | 运行时强制抬升到 range_min+0.15 并一次性 ERROR 告警修参数（撞墙事故根因：range_min 0.8 > stop_dist 0.5）。**V0.0.97：`range_min 0.8→0.70`、`stop_dist 1.0→0.90`（0.70+0.15=0.85 < 0.90 ✔）；⚠ `range_min` 不得 < 0.65——V0.0.88 实测车体自反射可达 ~0.6m，再降自反射会变成“永久障碍”把车钉住** |
| 感知 fail-safe | /scan 超时 0.5s 或未到达 | 零速（宁可停车不盲走）SCAN_TIMEOUT |
| 指令看门狗 | 上游速度指令断流 >0.5s | 零速心跳 CMD_TIMEOUT |
| 急停透传 | /estop=true | 零速（弥补 Nav2 goal 取消延迟窗口）ESTOP_PASS |
| 阿克曼曲率钳制 | 恒生效 | \|w\| ≤ \|v\|/1.9（δ≤0.24rad，杜绝打满转向） |
| 速度硬限 | 恒生效 | \|v\| ≤ 0.5m/s（第二重限速，V0.0.89） |
| 测试模式碰撞急停 | 测试模式开启时同走廊净空 < test_stop_dist(0.90m，**V0.0.97 与正式模式同源**，原 1.0) | 立即零速 COLLISION_STOP【测试模式】 |
| 测试模式减速 | 同走廊净空 < test_slow_dist(1.40m，**V0.0.97 与正式模式同源**，原 1.8) | 限速 ≤0.3m/s（test_max_linear_vel，V0.0.89） |
| 测试模式异常中止 | 疑似碰撞卡死（指令>0.05m/s 而反馈≈0 持续 1s）/ **连续** `test_max_goal_aborts`(3) 次 goal ABORTED（EXECUTING 会清零，V0.0.89）/ goal 活跃但 /cmd_vel_nav 断流 >`plan_fail_timeout`(10s) | 零速锁存 TEST_ABORTED + /estop=true + 取消全部导航目标 |
| 地图边界减速（V0.0.87） | 车辆距未建图(unknown)/界外栅格 < map_edge_slow_dist(1.0m，V0.0.89 原 1.5) | 线性限速至 max×(d−stop)/(slow−stop)，MAP_EDGE_SLOWDOWN |
| 地图边界停车（V0.0.87） | 车辆距未建图(unknown)/界外栅格 < map_edge_stop_dist(0.4m，V0.0.89 原 0.5) | 立即零速 MAP_EDGE_STOP（回到已建图区域自动恢复）；测试模式下升级为中止锁存 TEST_ABORTED |

> **地图边界约束（V0.0.87 三层防线）**：保证车辆行驶范围、预设航点、导航点与
> 规划路径均在已采集地图区域内——① Nav2 规划层：`global_costmap
> track_unknown_space: true` + Smac `allow_unknown: false`，全局规划路径不穿越
> 未采集区域；② 任务层：auto_mission 发送航点前校验（矩形边界+0.5m 边距+
> 非 unknown 栅格+**V0.0.95 已到达预检**），越界/已到达航点自动跳过；③ 执行层：safety_guard 地图边界监护
> （/map + /relocalization/pose 距离场，上表最后两行），行驶中越界零速兜底。建图模式
> 无 /map 与重定位位姿，③ 自动不介入。
>
> **V0.0.96 绕障/脱困能力补强（第二轮，对应“行驶一小段路立即停下、不再漫游”）**：
> ① **任务层三道预检**：已到达跳过 → 越界（边界/未建图）拒绝 → **V0.0.96 占据栅格 + 净空拒绝**
> （`waypoint_clearance_m` 0.50m，修“把车开进静态地图障碍的膨胀区”）；
> ② **行为层两条失败路径都可脱困**：`FollowPath` 失败序列（清局部图 + BackUp 0.45m + Wait）与
> **外层恢复池首位 BackUp 0.45m**（V0.0.96 新增，专治“起点格致命”类规划失败——清图/等待都无效，
> 唯一出路是物理驶离膨胀区）；
> ③ **安全层兜底不变**：倒车按后方走廊判据（后净空 <1.0m 零速）+ 地图边界监护；
> ④ **任务层不再误判**：ABORT 时若车已在 `already_reached_dist`(0.30m) 内 → 判为“已到达”，
> 不计失败（现场：车已到距目标 0.07m，却因“必须先规划成功才跑 FollowPath”被整树 ABORT）；受阻判据
> 改用“朝目标推进量”，倒车脱困不再被误判为“有进展”。
>
> ⚠ **架构已知限制（V0.0.96 记录）**：Nav2 局部代价地图为滚动窗口（odom 系）且插件仅
> `obstacle_layer + inflation_layer`，**不含 static_layer** ⇒ MPPI 只能避开“实时感知到”的障碍，
> 对“仅存在于静态 PGM 地图中”的障碍（建图期存在的物体/被遮挡结构/幽灵障碍）**不减速、不绕行**，
> 全局规划（Smac + 静态层）才是绕障权威。因此**航点必须落在净空 ≥0.5m 的自由区**（任务层已强制校验）。

分级预警：/safety/state（std_msgs/String）2Hz 心跳，格式 状态|原因；
仅导航模式启动（mapping 模式 auto_mission cruise 直发 /cmd_vel，避免双发布者）。

**自动驾驶测试模式（V0.0.86）**：低速实车联调专用。运行时开关：

```bash
ros2 topic pub --once /safety/test_mode std_msgs/msg/Bool "{data: true}"   # 开启
ros2 topic pub --once /safety/test_mode std_msgs/msg/Bool "{data: false}"  # 关闭（恢复常规阈值）
```

开启后 0.3m/s 限速巡航（V0.0.89，原 0.1 易导致“基本不动”）、前方安全走廊净空 <0.90m 急停 / <1.40m 减速（**V0.0.97 由 1.0/1.8 重标定**，见 Deployment_Guide §5.5.1）；
并自动监控四类异常——疑似碰撞卡死、控制器断流（>`plan_fail_timeout` 10s，V0.0.89 原 2s）、Nav2 goal ABORTED（V0.0.89 起**连续**达 `test_max_goal_aborts`(3) 次才触发，EXECUTING 清零，避免起步期瞬时 ABORT 一票否决）、
**地图越界（V0.0.87，距未建图/界外栅格 <0.4m）**——任一发生立即
零速锁存（TEST_ABORTED）并发布 /estop=true（auto_mission 取消全部导航任务）；
锁存后即使外部把 /estop 清回 false 也保持零速，必须重新发布 true 才能解除
（视为人工确认现场安全）。

地图边界监护（V0.0.87）运行时参数（launch 注入，默认全开；V0.0.89 窄场地适配）：
`enable_map_fence`（开关）、`map_edge_stop_dist`（0.4m 零速阈值）、
`map_edge_slow_dist`（1.0m 减速阈值）；监护在 /map 与 /relocalization/pose 均就绪后生效，
启动日志输出 `[边界监护] 已就绪：栅格 WxH @0.050m/cell ...`。

### 10.9 新增/修改文件清单

```
src/
├── auto_mission/                               ← 新增包
│   ├── CMakeLists.txt
│   ├── package.xml
│   ├── config/
│   │   └── autonomous_nav_params.yaml          ← 全部参数配置（含航点列表）
│   ├── include/auto_mission/
│   │   └── auto_mission_node.hpp
│   ├── src/
│   │   ├── auto_mission_node.cpp               ← 7 态状态机 C++ 实现（V0.1.00 含 FAULT 自愈与逐航点隔离）
│   │   └── main.cpp
│   └── scripts/
│       ├── waypoint_recorder.py                ← 航点自动采集
│       ├── pcd_to_map.py                       ← PCD→PGM 自动转换
│       └── fast_lio2_param_injector.py         ← pcd_save 参数自动注入
  ├── hunter_safety/                              ← 新增包（V0.0.85 碰撞防护）
  │   ├── CMakeLists.txt / package.xml
  │   ├── launch/safety_guard.launch.py           ← 独立调试启动
  │   └── src/safety_guard.cpp                    ← scan 碰撞闸/曲率钳制/预警实现
└── hunter_bringup/
    ├── behavior_trees/
    │   └── autonomous_navigate.xml             ← 扩展行为树（新增）
    └── launch/
        ├── hunter_full.launch.py               ← 修改：新增 4 个参数开关
        └── hunter_autonomous_nav.launch.py     ← 新增一体化 launch
```

### 10.10 V0.1.02 避障参数（《HUNTER SE 低速自动驾驶避障解决方案》对表）

对表审计的完整方法见 Deployment_Guide **§5.5.2**（"方案章节 → 实现锚点"表 + "有意保留偏差"表）。本节只列**本轮被改动的值**，便于代码审查与回归定位：

| 文件 | 参数 | 改动 | 依据 / 关键理由 |
|---|---|---|---|
| `hunter_bringup/config/nav2_params.yaml` | `global_costmap.inflation_radius` | 0.40 → **0.55** | 方案 §4.4。全局图是 **Smac** 的规划依据：留白 = 半宽 0.32 + 0.23m，路径"天然取中"→ 少贴墙贴门框 → 少触发安全层 SLOWDOWN/STOP（低速更平顺）。仅 ≥0.32m（内切半径）才是致命格，可通行性不受损 |
| 同上 | `global_costmap.update_frequency` | 2.0 → **1.0** | 方案 §4.4。BT 重规划 V0.0.92 起已回退 1Hz；2Hz 反复刷 100 万格纯属浪费 |
| 同上 | `local_costmap.update_frequency` | 10.0 → **5.0** | 方案 §4.4。@0.5m/s 每拍 10cm；膨胀 0.45m + MPPI 20Hz 重优化足够；近身快闸是 safety_guard 直读 /scan 的 20Hz 扫掠弧 |
| 同上 | `local_costmap.width` / `height` | 10 → **6** | 方案 §4.4。校核：4.0s 时域 @0.5m/s 前瞻 2.0m + 前缘 0.45 + 膨胀 0.45 ≈ **2.9m < 3.0m** ✔；两项合计局部图算力降至 ≈1/5.6（200²@10Hz → 120²@5Hz） |
| `hunter_perception/lidar_perception/config/lidar_perception_params.yaml` + `src/lidar_perception.cpp` + `include/lidar_perception/lidar_perception.hpp` | `ground_max_slope` | **新增（默认 5.0°）** | 方案 §4.1 第 6 步。原为 `RayGroundFilter` 构造默认 8.0°，硬编码不可配；平坦地面 dz≈0 两者判定一致，收紧只让坡道/台阶更早判为障碍 |
| 同上 | `outlier_mean_k` | 10 → **50** | 方案 §4.1 第 5 步。SOR 是全链唯一噪点滤除环节，k 越大越能区分孤立噪点与真实稀疏回波 → 减少 costmap/safety_guard 幽灵点误判 |
| 同上 | `cluster_tolerance` | 0.5 → **0.15** | 方案 §4.1 第 7 步。⚠ 16 线垂直 2°/线 ⇒ 线间距 1m→3.5cm、3m→10.5cm、4.3m→15cm：**近身聚类恒完整，4.3m 外逐环线断开**。只影响 `/perception/lidar_objects` 粒度与跟踪，**不影响避障**（代价地图障碍源是未聚类原始点云与 `/scan`） |
| `hunter_perception/sensor_fusion/config/sensor_fusion_params.yaml` | `vision_conf_min` | 0.45 → **0.50** | 方案 §4.3。低置信度误检不再参与融合，"激光 × 融合"交叉验证（假障碍诊断 B 路）更干净 |
| `hunter_safety/src/safety_guard.cpp` | `max_linear_vel` **默认值** | 0.8 → **0.5** | 方案 §8.3。本参数是第二重速度硬限，默认值必须等于生产值——否则 launch 漏传参时静默放行 1.6× 巡航速度 |

**有意保留的偏差（6 项，理由见 Deployment_Guide §5.5.2(3)，改前必读）**：点云裁剪下界 `0.5m`（方案 0.2，防自反射幽灵目标）、融合对齐窗 `0.20s`（方案 ±50ms，保任务层 ESTOP 可用）、欧式聚类实现（方案称 DBSCAN，本仓为 PCL `EuclideanClusterExtraction`）、相机 `15fps`（方案 §4.2 写 30，§9.3 验收允许 15-30）、`YOLOv8s`（方案写 n，engine 须目标机生成）、局部图无 `static_layer`（方案亦列为"已知限制"）。

**重编清单**：`rm -rf build/{hunter_safety,hunter_bringup,lidar_perception} install/{hunter_safety,hunter_bringup,lidar_perception}` → `colcon build --packages-select hunter_safety hunter_bringup lidar_perception`（若同时应用融合参数再加 `sensor_fusion`），随后 **Ctrl+C 重启 bring-up**。

---

## 11. 开发指引

> 💡 **【开发者视角】**

### 11.1 分模块 AI 任务清单

本项目按功能模块拆分为独立的开发/联调任务，每个模块均对应设计文档章节，便于分模块开发与验收：

| 任务编号 | 功能模块 | 设计文档章节 |
|----------|----------|--------------|
| 任务 00 | 项目骨架与工作空间 | §4.2 |
| 任务 01 | 自定义消息 `hunter_msgs` | §4.3 |
| 任务 02 | 车辆 URDF/Xacro 与静态 TF | §7.4 / 附录D |
| 任务 03 | 启动配置 yaml 集合 | §4.2 / 附录C |
| 任务 04 | CH10X IMU 驱动 | §3.3.3 |
| 任务 05 | 激光感知节点 | §5.1 |
| 任务 06 | 视觉感知节点 | §5.2 |
| 任务 07 | 数据融合节点 | §6 |
| 任务 08 | 定位启动配置 | §7 |
| 任务 09 | Nav2 导航栈启动配置 | §8 / §9 / §10 |
| 任务 10 | 模式仲裁决策节点 | §13.5 |
| 任务 11 | 系统监控健康管理 | §15 |
| 任务 12 | 数据采集 Agent | §14 |
| 任务 13 | OTA Agent（systemd 服务） | §12 |
| 任务 14 | 远程操控 Agent（systemd 服务） | §13 |
| 任务 15 | 全系统总启动 launch | §4.4 |
| 任务 16 | 运维 Shell 工具集 | §20.3 |
| 任务 17 | 自主导航模块（auto_mission + 行为树扩展 + 三工具节点） | 自主导航扩展 |

### 11.2 接口契约驱动开发原则

- 移动端模块之间以 `hunter_msgs` 自定义消息（设计文档 §4.3）为**接口契约**通过 ROS2 话题/服务通信；
- 开发/修改模块时，**先对齐接口契约**（消息字段、话题名、频率、坐标系），再实现内部逻辑；
- 新增或修改消息字段时，需保持与设计文档 §4.3 一致，**不随意增删字段**，以免破坏下游消费者（如 `decision_making`、`data_agent`）。

### 11.3 HunterCore 车端接入契约（V0.1.05）

**身份三合一**：`vehicle_id` 是接入的唯一锚点，必须同时等于 `kafka.properties` 的 SASL 用户名 **与** 客户端证书 CN（本例 `HUNTER-001`）。Topic 命名硬约束 `hunter.<vehicle_id>.<type>`，每车 8 条；拼名时拿不到 `vehicle_id` 则**拒启**（不生成 `hunter..telemetry` 这类非法名，避免“静默发往不存在 Topic”这种最难查的故障）。凭据优先级：`/etc/hunter/kafka/kafka.properties` > YAML（YAML 里只放非凭据参数）。

| Topic | 方向 | 节拍/触发 | acks | 车端实现 |
|---|---|---|---|---|
| `hunter.<vid>.telemetry` | 车→云 | 10Hz | `1` | `data_agent`（C++）：底盘/位姿/感知/任务快照，`key=vehicle_id` 保证同车分区内有序 |
| `hunter.<vid>.event` | 车→云 | 事件即发 | `all` | `data_agent`：急停/碰撞/低电/超速/通信中断/遥控会话/OTA 关键节点，**不可丢** |
| `hunter.<vid>.health` | 车→云 | 1Hz | `1` | `data_agent`：`/system/health`（`SystemHealth`）转 JSON；**无数据时报 `NO_DATA`，不伪造 `OK`** |
| `hunter.<vid>.command` | 云→车 | 平台下发 | — | `command_agent` 消费：组 `command-<vid>`、`earliest`、**手动提交 offset** |
| `hunter.<vid>.command_result` | 车→云 | 每条指令终态一次 | `all` | `SUCCEEDED/REJECTED/TIMEOUT/FAILED` + 状态快照；同一 `command_id` 只允许一条终态 |
| `hunter.<vid>.remote_control` | 云→车 | 摇杆帧 10~20Hz | — | `remote_agent` 消费：组 `remote-<vid>`、**`latest`**（旧帧无意义、防回灌）+ TTL 二次过期 |
| `hunter.<vid>.ota_notify` | 云→车 | 升级下发 | — | `ota_agent` 消费：组 `ota-<vid>`、`earliest`；按 `task_id` **幂等** |
| `hunter.<vid>.ota_status` | 车→云 | 进度 10% 步进 + 终态 | `all` | `DOWNLOADING/INSTALLING/SUCCESS/FAILED/ROLLBACK` |

**指令白名单**（`command_agent` 当前实现；**未登记类型一律 `REJECTED`**，绝不“未知即执行”）：

| 类型 | 车端动作（全部复用既有服务/话题） | 前置条件 |
|---|---|---|
| `MISSION_START` / `MISSION_STOP` | `/auto_mission/start_mapping_cruise` / `stop_mapping_cruise` | 任务层门控（模式/定位收敛） |
| `MAP_CONVERT` | `/pcd_to_map/convert` | PCD 存在 |
| `WAYPOINT_SAVE` / `WAYPOINT_CLEAR` | `/waypoint_recorder/save` / `clear` | **CLEAR 需 `params.confirm=true`**（破坏性） |
| `ESTOP_ENGAGE` / `ESTOP_RELEASE` | 锁存发布 `/estop` | 解除要求车速 < 0.05 m/s（静止） |
| `TEST_MODE_ON` / `TEST_MODE_OFF` | 发布 `/safety/test_mode` | 仅低速联调 |
| `REMOTE_RELEASE` | 发一帧 `control_mode="AUTO"` 的 `/remote/command` 交还驾驶权 | — |
| `STATUS_QUERY` / `HEARTBEAT_ACK` | 直接回执状态快照 | — |

> 🔒 **五条护栏不可绕过**（白名单 / TTL 过期丢弃 / `command_id` LRU 幂等 / 单条在途 + 超时看门狗 / 破坏性指令 confirm + 静止门控）。消费端**手动 commit**，保证“没真正执行完不丢指令”；回执丢失重发时由幂等表抑制重复终态。

> ⚠ **不新增 ROS 话题/消息字段**（.ai-rules）：指令执行一律落在既有接口上；`command_result` 的车端留痕以 INFO 级日志 `COMMAND_RESULT <json>` 输出（`journalctl` 可核对“平台下发过什么、车端回了什么”）。

**凭据红线**（`.gitignore` 已排除，不得口头约定）：`*.pem` / `*.p12` / `*.jks` / `kafka.properties` / `*hunter-*-bundle/` **一律不得入仓、入镜像层、入日志**；私钥 `client-key.pem` 必须 `0600` **且属主为运行 Agent 的用户**（0600 只授予属主；`hunter_core_setup.sh` 步骤②.1 会收敛属主并实测运行用户真能打开，否则直接失败）；SCRAM 口令只存 `/etc/hunter/kafka/kafka.properties`，**不得写进任何 `*_params.yaml`**；代码侧输出配置快照时必须走 `redact()` 打星（`data_agent` 的 `kafka_access`、`hunter_kafka.config.redact`）。

> ⚠ **模式交还硬约束**：`remote_agent` 的 Kafka 消费超时后必须**停止发布** `/remote/command`（而非发零速顶住），`decision_making` 按该话题 0.5s 新鲜度判定 REMOTE，不发即自动回 AUTO；否则会出现“遥控断开后车辆永不交还自主”缺陷（V0.1.05 已修）。仲裁优先级：ESTOP > REMOTE > AUTO。

### 11.4 health 心跳上报车辆 IP（V0.2.4）

> 契约真源：HunterCore `contracts/kafka/schemas/health.schema.json`（draft-07，**`additionalProperties: false`**）。V1.28.1 起 `vehicle_svc.vehicles.ip_address` 的**唯一写路径**是健康心跳回写，建账/台账修改已不再录入 IP。

**字段**（顶层可选，插在 `status` 之后）：

| 项 | 取值 |
|---|---|
| `ip` | `string`，`minLength 3` / `maxLength 45`，IPv4 点分十进制 或**压缩形式 IPv6**；`pattern` 不收 `%`zone、IPv4-mapped、CIDR、端口 |
| 省略 | 探测失败 / 配置 `off` / 固定值非法 → **整个键不写**（写 `null`、`""`、`"unknown"` 都会被 schema 判失败） |
| 不变 | 不新增 Topic、1Hz/acks=1 不动、`system` 七子字段与 `vehicle_id`/`timestamp`/`status` 必填项不变 |

**三条铁律**：

1. **非法值毁整条 health**——消费侧 `schema_invalid` **直接进 DLQ、不重试** → 该车在线态与状态更新全部断更（不只是 IP 不变）。宁可省略键，绝不发脏值。
2. **上报值即权威**——非空合法值覆盖台账（含人工录入的过渡值）；`vehicle_id` 必须等于台账 / Kafka 用户名 / 消息 key，否则回写命中 0 行且平台静默无日志。
3. **车端不做变化检测**——平台按「与上一次写入值比较」去重，1Hz 每秒都带即可（不要为「只在变化时上报」引入状态机）；`ip` 只用于台账标识与展示，**不用于平台反连**，故 NAT 场景报车端网卡地址即可。

**探测口径**（`data_agent/src/health_ip.cpp`，不依赖 rclcpp）：

- 默认路由**出口网卡源地址**：UDP `connect()` 到 `8.8.8.8:80` 读本地 socket 地址；无 IPv4 再试 `2606:4700:4700::1111:80`。不发包、不做 DNS、无需 root；**不用 `hostname -I` 第一项**（多网卡顺序不保证）。
- 排除 `127/8`、`::1`、`169.254/16`、`fe80::/10`、`lo`/`docker*`/`br-*`/`veth*`/`virbr*`/`tun*`/`tap*`/`wg*`/`zt*`/`tailscale*`；双栈优先 IPv4，一辆车只报**一个**地址。
- 重采样：启动 1 次 + `60s` TTL + 网络事件触发（每秒比对「`getifaddrs` 接口=地址」集合 + `/proc/net/route`、`/proc/net/ipv6_route` 的默认路由出口，link up/down、DHCP 续租、WiFi↔4G、默认路由度量切换均会命中）→ 下一拍（≤1s）即带新值；探测失败 **10s** 后重试。
- 校验取「契约 pattern ∩ Python `ipaddress`」的更严一档：拒绝 IPv4 前导零（如 `010.0.0.1`）、任何含 `.` 的 IPv6 文本、`%` zone；IPv6 经 `inet_ntop` 归一为压缩小写。

**配置开关**（`data_agent_params.yaml`，与平台模拟器 `--ip auto|none|<IP>` 对齐）：

| 配置 | 行为 |
|---|---|
| `health_ip_report: "auto"`（默认） | 自动探测，失败省略 `ip` |
| `health_ip_report: "off"` | 永不携带 `ip`（与旧版报文逐字节等价，**回滚开关**；`none` 同义） |
| `health_ip_report: "192.168.10.21"` | 固定值（产线/封闭场地调试），启动时归一化 |

优先级 **ROS 参数 > 环境变量 `HEALTH_IP_REPORT` > `auto`**（参数留空才读环境变量）；非法固定值降级 `off` 并记 ERROR。⚠ **缺键 / 留空 = `auto`**：老车上现存的 `/etc/hunter/data_agent_params.yaml` 没有这一行，升级后若不显式写 `off` 就会立刻开始上报——平台未升级时先写 `health_ip_report: "off"`。现场临时切换可 `export HEALTH_IP_REPORT=off` 后重启服务。

**上线顺序（最容易踩的一条）**：老平台（V1.28.0 之前）schema 无 `ip` 且 `additionalProperties:false`，带 `ip` 的心跳会**整条进 DLQ** → 车辆在线态、状态全部断更。因此：① 平台先升到 **V1.28.0+**（当前部署机 V1.28.1）；② 车端先以 `off` 上线（零风险）；③ 平台确认后切 `auto`，首批 1 台试点无 DLQ 再推全量；④ **回滚只需改回 `off`**，不必回滚车端版本。

**自检**：

```bash
# 全量自检：auto / none / 固定值 / 7 个非法值注入 + schema 反向校验
python3 src/hunter_agents/data_agent/scripts/health_ip_selfcheck.py --selftest
# 校验抓包（每行一条 health JSON）
python3 .../health_ip_selfcheck.py --validate-file captured_health.ndjson
```

**现场判据**：`journalctl -u hunter-edge | grep 'health.ip 上报地址'` 在一次启动内只在值变化时出现；平台列表 IP 列 ≤60s 出现上报值；`grep -E 'health_ip_invalid_ignored|vehicle_ledger_ip_write_failed'` 与 `hunter.<vid>.health.dlq` 均无新增即正常。

---

## 12. 运维脚本说明

> 🔧 **【现场运维视角】** 脚本位于 `hunter_bringup/scripts/`，需先赋予执行权限：

```bash
chmod +x ~/HunterEdge/src/hunter_bringup/scripts/*.sh
```

| 脚本 | 用途 |
|------|------|
| `hunter_status.sh` | 查看系统状态、节点存活、资源占用；**V0.1.05 新增第 8 段「HunterCore 接入」**（四件套存在性与私钥权限、systemd 服务态、`/health` 是否有数据；只查元信息不读 `kafka.properties` 内容，避免口令进日志）；**V0.1.06 新增第 8 段「上电自启链路」**（can2 状态/波特率 + `candump` 抓底盘反馈帧、`hunter-can`/`hunter-edge`/`ota-agent`/`remote-agent` 服务态）与第 10 段「运营端上行（车端侧自证）」（SQLite 待回放缓存条数） |
| `hunter_core_setup.sh` | **V0.1.05 新增**：HunterCore 一键接入部署（依赖 → 接入包落盘 → 参数落盘 → 编译 → 自检 → systemd），六步幂等，可重跑（见 §7.7）；**V0.1.06**：步骤⑥ 由 2 个单元扩到 4 个（`hunter-can`/`hunter-edge`/`ota-agent`/`remote-agent`）并按依赖顺序 enable+启动，新增 `--no-start`（台架只装不启） |
| `hunter_can_up.sh` | **V0.1.06 新增**：上电自动启用底盘 CAN（等待 USB-CAN 枚举 → `ip link set can2 down/type can bitrate 500000/up` → `candump` 抓帧验证底盘反馈帧 0x211/0x221）。幂等；退出码 `0` 成功 / `1` 环境 / `2` 无接口 / `3` 无底盘帧；`--quick` 只复查接口、`--no-strict` 只要求接口 up |
| `hunter_edge_up.sh` | **V0.1.06 新增**：HunterEdge 整栈启动包装（① CAN 复查 → ② 运营端连通性预检 `hunter-kafka-check`（失败不阻断，落 SQLite 待回放）→ ③ `ros2 launch hunter_bringup hunter_edge.launch.py` 进入自动驾驶准备状态）。供 `hunter-edge.service` 调用，也可现场手工执行 |
| `hunter_log.sh` | 查看/导出系统日志 |
| `hunter_can_test.sh` | CAN 通信测试（手动 `up/down/dump/send/test`；上电自启请用 `hunter_can_up.sh`） |
| `hunter_bag.sh` | ROS Bag 录制/回放 |

### 12.1 系统状态

```bash
./hunter_status.sh          # 节点列表 + 关键节点存活 + CPU/内存/磁盘/温度
```

### 12.2 日志查看/导出

```bash
./hunter_log.sh                       # 查看最新日志
./hunter_log.sh /tmp/logs_export      # 导出并打包 tar.gz
```

### 12.3 CAN 通信测试

```bash
./hunter_can_test.sh up      # 配置 can2 @ 500Kbps
./hunter_can_test.sh test    # 检测 0x211/0x221 底盘反馈报文
```

### 12.4 Bag 录制/回放

```bash
./hunter_bag.sh record                 # 录制默认话题
./hunter_bag.sh play /data/rosbag/xxx  # 回放
./hunter_bag.sh info /data/rosbag/xxx  # 查看信息
```

### 12.5 HunterCore 接入部署与状态查看（V0.1.05）

```bash
# 首次接入 / 换车 / 接入包重新下发（需 sudo，可重复执行；接入包需先拷到车上）
sudo bash ./hunter_core_setup.sh --bundle ~/HUNTER-001-bundle/HUNTER-001

# 只是改完口令/参数后重跑（无需再传 --bundle：/etc/hunter/kafka 四件套齐就自动复用现场凭据、跳过步骤②）
sudo bash ./hunter_core_setup.sh --skip-deps

# 接入链路自检（退出码含义与命令入口见 §7.7）
~/.local/bin/hunter-kafka-check          # 由部署脚本⑤ 安装；重登一个 shell 后可直接敲 hunter-kafka-check
PYTHONPATH=~/HunterEdge/src/hunter_common/hunter_kafka python3 -m hunter_kafka.diagnose   # 不依赖任何安装的等价跑法

# 一键确认“接入到底通不通”（含凭据落盘/服务态/health 数据）
./hunter_status.sh

# 平台侧下发过什么指令、车端回了什么（command_result 留痕）
journalctl -u remote-agent -o cat | tail -50
ros2 topic echo /system/health --once        # health 数据源
```

---

## 13. 已知限制与注意事项

> ⚠️ **【现场运维视角】** 联调与部署时需关注以下约束（均源自设计文档）。

### 13.1 性能约束（设计文档 §18）

| 指标 | 设计值 |
|------|--------|
| 感知→控制端到端延迟 | < 200ms |
| 系统 CPU 占用 | ~87%（8 核总占比） |
| 系统 GPU 占用 | ~55%（Orin Ampere GPU） |
| 内存使用 | ~10GB / 32GB |

> 视觉感知（TensorRT + OpenCV CUDA）为 GPU 密集模块；高负载下注意散热与降频。

### 13.2 默认限速与安全（设计文档 §19.3 / §10.5）

- **默认最高速度 2.0 m/s**，可通过平台配置调整（最高不超过底盘 4.8 m/s）；
- `/cmd_vel` 超时 > 500ms 自动停车；CAN 通信丢失 > 100ms 底盘自动制动；
- **地图边界约束（V0.0.87）**：自主巡航行驶范围不得超过已采集地图区域——
  Nav2 规划层不穿越未建图区域（track_unknown_space + allow_unknown=false）、
  航点发送前校验、safety_guard 边界监护行驶中限速/零速兜底（§10.8）；
- 自动驾驶运行时需有安全员监控，可随时急停。

### 13.3 传感器标定要求（设计文档 §20.2）

- 需完成 **LiDAR-Camera 外参标定、LiDAR-IMU 外参标定、车辆运动学标定**；
- 未标定或标定误差会直接影响感知融合与定位精度；关键配置（外参、控制参数）需校验后生效。

### 13.4 散热与功耗模式（设计文档 §3.5 / 附录 B）

- 实机为 **AGX Orin**，功耗档位以 `sudo nvpmodel -q` 实际输出为准（设计文档的 Xavier 档位表仅作历史基线，勿直接执行）；
- GPU 密集任务（TensorRT + OpenCV CUDA 预处理）建议使用高性能档并确认散热正常；
- 温度 > 85℃ 降频告警，> 95℃ 触发保护性降载；依据场景选定功耗模式。

### 13.5 CAN 通信（设计文档 §11.3 / 附录 A）

启动底盘通信前需配置 CAN 接口（can2 @ 500Kbps）。拓扑与说明：
- AGX Orin 与 Hunter SE 底盘通过 USB-CAN 适配器相连，适配器枚举为 **can2**（实测 candump 可见 0x211/0x221/0x231/0x241/0x251 等底盘反馈帧）；
- can0 为 Jetson 板载 mttcan 控制器（`parentdev c310000.mttcan`），未接底盘线束，candump 静默属正常；
- 接口 UP 状态下改波特率会报 `Device or resource busy`，需先 `sudo ip link set can2 down`；
- 建议加总线故障自动恢复：`sudo ip link set can2 type can restart-ms 100`。

```bash
sudo ip link set can2 type can bitrate 500000   # 若已为 500Kbps 可跳过
sudo ip link set can2 up
candump can2 -n 5                                # 期待 0x211/0x221/0x241 等底盘反馈帧
```

核心报文：`0x111` 运动控制、`0x211` 系统状态、`0x221` 运动反馈。

> ⚠️ **【已知待办】** can2 配置（bitrate / restart-ms）**重启后不保留**：每次开机后需重新执行上行配置命令；持久化方案（启动脚本或 `/etc/network/interfaces.d`）尚未落地。

### 13.6 systemd 服务与非 ROS 进程（设计文档 §12 / §13）

- **OTA Agent** 与 **Remote Agent** 为独立 systemd 服务（非 ROS 节点），需单独部署（`data_agent`/`command_agent` 仍由 `hunter_full.launch.py` 拉起，不注册服务）；
- 两者通过 Kafka / WebSocket 与平台交互，Remote Agent 通过 rclpy 桥接发布 `/remote/command`；**V0.1.05 起遥控链路改为 Kafka `remote_control` 消费驱动**；
- 单元文件的 `ExecStart` **不写死 `/opt/hunter/...`**，而是 source `/etc/hunter/agent_env.sh` 取工作空间前缀后执行包内入口——**换目录/换机后重跑 `hunter_core_setup.sh` 即可，不必改 unit**；现场参数文件取 `/etc/hunter/<agent>_params.yaml`（`HUNTER_OTA_CONFIG` / `HUNTER_REMOTE_CONFIG`）。

### 13.7 容器化可选（设计文档 §20.5）

平台支持 Docker 镜像部署（`nvidia` 运行时 + host 网络 + 设备直通 + `--ipc=host`），与 OTA 升级（镜像拉取替换）协同；原生 colcon 工作空间部署仍为默认方式。

> ⚠ **镜像化时凭据不得进镜像层**：`/etc/hunter/kafka/` 四件套属于**运行期注入**（挂载卷 / 下发机制），不得 `COPY` 进镜像；否则同一镜像多人传播等于批量泄露客户端证书（接入包 README 硬约束）。

### 13.8 常见故障排查（设计文档 §20.4）

| 故障现象 | 可能原因 | 排查步骤 |
|----------|----------|----------|
| CAN 无数据 | 接线 / 波特率 / 驱动 | 检查 CAN 线、`ip link show can2`、`candump can2` |
| LiDAR 无点云 | 网络 / 电源 / IP 配置 | `ping` LiDAR IP、检查供电、`rosnode list` |
| 相机无图像 | USB 连接 / 权限 | 检查 USB、`ls /dev/video*`、权限配置 |
| 定位漂移大 | IMU 标定 / 轮速 / 外参 | 检查 IMU 数据、外参文件、EKF 参数 |
| 控制抖动 | 控制参数 / 延迟 | 调整 MPPI 参数（critics 权重/时间步）、检查控制频率 |
| 系统卡顿 | GPU / CPU / 温度 | `tegrastats` 查看资源、降温、降频 |
| 无法连平台 | 网络 / 证书 / Kafka SASL 配置 | **先跑 `hunter-kafka-check` 拿退出码定位到哪一层**（§7.7）：10=配置/口令未填、20=证书/未校时、30=认证或缺 SCRAM 插件、40=网络、50=Topic/ACL；不再靠翻 `kafka_brokers`/`sasl_password` YAML（V0.1.05 起凭据不在 YAML 里） |
| 平台下发指令无反应 / 一直 `REJECTED` | 指令类型不在白名单、接入包未部署（`command_agent` 降级）、旧 `command_id` 被幂等表拦下、TTL 过期 | `ros2 launch … use_command_agent:=false` 可单独排除该节点；看 `command_agent` 日志里 `REJECT …` 原因字串；`ros2 topic echo /system/health --once` 确认 ROS 侧接口在位 |
| 视觉节点每帧崩溃（`setSize` 断言） | OpenCV 4.10 / 4.5.4 **混链**（同进程两套 OpenCV，破坏 `cv::Mat` 不变量） | `ldd vision_perception_node \| grep opencv`：只允许 `so.410`、无 `4.5d`、无 `libcv_bridge`；异常时按 §6 专项重编（禁止在视觉进程重新引入 cv_bridge） |
| 视觉 0Hz，日志 `resize.cu:175 error (-217) no kernel image` | OpenCV CUDA 编译 ARCH 与实机 GPU 不符（如 sm_72 用于 Orin） | `cuobjdump --list-elf /usr/local/lib/libopencv_cudawarping.so.410` 应见 `sm_87`；按 §5.3 以 `CUDA_ARCH_BIN=8.7` 重编后重启节点即恢复 GPU（期间节点自动降级 CPU，感知不断流） |
| sensor_fusion 报 `TF unconnected trees` | 相机 frame 双父（驱动 TF + URDF 并存，TF 树分裂） | 确认 `hunter_full.launch.py` 相机驱动为 `publish_tf: 'false'`；`ros2 run tf2_ros tf2_echo base_link camera_color_optical_frame` 验证外参；必要时 `tf2_tools view_frames` 看全树 |
| 启动时一次性 `彩色图像超时 x.x s` | 启动竞态（视觉节点激活早于彩色流就绪） | 仅出现一次属良性，可忽略；反复出现才按"相机无图像"排查 |
| **相机全程 0Hz**：`xioctl(VIDIOC_QBUF) failed: No such device` + `Failed to resolve the request: Z16 848x480`，`彩色图像超时` 持续递增、`health_monitor` 报 `camera 话题频率异常 0.0Hz`（V0.0.95 已修） | D435 驱动启动后先落默认 profile（depth/infra 848x480x30）再"停传感器→重开"，**重开瞬间 USB 设备节点消失**（ENODEV）→ 整机相机 0Hz，vision/fusion 退化为单雷达源 | ① V0.0.95 起 launch 已显式下发 `640,480,30`（避免默认 profile 触发的 stop/start 重配）并关闭 infra；② 仍复现按硬件链排查：`lsusb`、`dmesg \| grep -iE 'usb\|uvc\|xhci'`（找 disconnect/reset）、D435 直连 USB3 口勿经 HUB、关闭 USB 自动挂起；③ 设备枚举异常（`/dev/video*` 消失）时把 `hunter_full.launch.py` 相机 `initial_reset` 改 `'true'` 重启；④ 验证 `ros2 topic hz /camera/camera/color/image_raw`（应 ~30Hz） |
| **自主巡航车辆原地抖动不前进**：`/safety/state` 在 `SLOWDOWN↔COLLISION_STOP` 间高频往返、`set steering angle` 恒为 ±0.386428、最终 `Failed to make progress`（V0.0.95 已修） | ① 航点与车辆当前位姿重合（"目标=自身"退化 goal，阿克曼无法原地转向）；② 走廊净空贴着急停阈值 ±6mm 抖振，速度被反复归零；③ BT 恢复池只有"清图+Wait"非运动手段，无法脱困 | V0.0.95 已分层修复（航点"已到达"预检 + 阈值释放滞环 + 受限倒车脱困 + 受阻检测）；现场仍复现时：① 确认车头前方 ≥2m 无障碍（`rviz2` 看 /scan 与 costmap，分清真实障碍/幽灵点）；② 看 `safety_guard` 启动日志确认 `释放滞环=+0.25/+0.20m`、`幽灵点门控=≥3 点` 已注入；③ 确认 `velocity_smoother min_velocity[0]=-0.20`（=0 会把倒车脱困钳成 0）；④ `waypoints` 首点不得与车位重合（见 `autonomous_nav_params.yaml` 航点布置约束） |
| **自主巡航报 `[NAVIGATING] 航点[i] 受阻` 或 FAULT** | 前方真实障碍无法绕行 / 航点在障碍后无可达路径 / 全部航点与车位重合 | **V0.1.00 起不再需要人工解锁**：受阻/超时 → 放弃该点 + 清图重规划 + 轮转下一个可用航点；日志直接给自动诊断结论（近身真/假障碍 + 航点可达性）；进 FAULT 后按静置→复检自动复驶，或遥控接管后切回 AUTO 立即复位重启；若仍不动，看 `[FAULT] 自愈未通过：…` 里列的具体门控（Nav2 未就绪 / 无可用航点 / 近身确有实体） |
| **倒车脱困"报成功但车不倒"** | `velocity_smoother` 对全部速度源做绝对值钳制，`min_velocity[0]=0.0` 把负线速度钳成 0（V0.0.94 及以前默认） | `nav2_params.yaml` `velocity_smoother.min_velocity` 应为 `[-0.20, 0.0, -0.8]`（V0.0.95）；禁倒车由 MPPI `vx_min=0` + Smac `allow_reversing=false` 保证，不在平滑器上设 0 |
| **行驶一小段后停下，`planner_server` 持续报 `Starting point in lethal space! Cannot create feasible plan..`，清图/等待均无效，3 次后 `FAULT`（V0.0.96 已修）** | 车辆停在**静态地图障碍的膨胀区**内（起点格代价 LETHAL 254 / INSCRIBED 253）→ Smac 的 `areInputsValid()` 判起点无效；清图无效（本 fork `StaticLayer::reset()` 只置 `has_updated_data_`，静态障碍会重新盖章）；**滚动局部代价地图不含 static_layer**，MPPI 不会避开静态地图障碍，因而会把车一路开到那里 | V0.0.96 三层修复：① 任务层航点净空校验（`waypoint_clearance_m` 0.50m，占据栅格 + 净空双判，发送前拒绝并打印实测净空）；② 行为树恢复池**首位 BackUp 0.45m**（规划失败也能物理驶离膨胀区，1~2s 内生效）；③ 任务层“ABORT 但已在到达半径内 ⇒ 判为已到达”。**现场恢复手段**：`ros2 run teleop_twist_keyboard` 人工把车倒出膨胀区，或 rviz2 确认航点位置后重标 `waypoints` |
| **自主巡航报"距静态地图障碍仅 x.xxm < 净空要求 0.50m（处于 Nav2 膨胀/致命区内）"并跳过该航点** | 航点标定在障碍旁/障碍上（仓库示例航点 (0,0)/(5,0)/(5,3)/(0,3) 为占位值，实测 (5.0,0.0) 不满足净空） | 设计行为（防止把车开进死局）：**V0.1.00 起该航点被永久隔离，巡航线继续跑其他点**，并在日志区分“地图校验”与“地图可达性”两类原因；在 rviz2 中确认目标点四周 ≥0.5m 无占据（黑色）栅格后按 `autonomous_nav_params.yaml` 的标定步骤重标（或遥控接管后切回 AUTO 触发全量复位重判），隔离按 `wp_isolation_cooldown`(120s) 周期自动复判 |
| **`[FAULT] …→ 第 N 轮自愈` 循环不前进（车辆停驻不复驶）** | 三重自愈门控有一项未过：`AUTO 条件 & bt_navigator ACTIVE` / `可用航点≥1` / `近身非真实障碍包围` | 看 `[FAULT] 自愈检查（第 N 轮）：…` 一行即可定位：`AUTO/Nav2就绪=否`→查定位收敛/感知新鲜度/health/Nav2 激活；`可用航点=0/n`→全部航点被隔离，核实地图或重标航点；`近身真障碍=是`→激光/相机确实看到车身四周有东西，需遥控移车或清障（此类**不允许自动复位**，防碰撞）；超 `max_mission_recoveries`(5) 轮后告警会给人工建议，但仍不锁死 |
| **近身假障碍诊断总给“数据不足（代价地图/里程计/激光目标超时），本次不可判定”** | `local_costmap.always_send_full_costmap` 未开（整图只在几何变化时发）、或 `odom→base_link` EKF 断流、或 `lidar_perception` 未发 `/perception/lidar_objects` | `ros2 topic hz /local_costmap/costmap` 应≈`publish_frequency`(5Hz)且**车辆静止时仍有数据**；`ros2 topic hz /localization/odom`（50Hz）、`/perception/lidar_objects`（10Hz，**无目标也发空数组**）；退化到“不可判定”是**安全侧行为**（宁可不自动清图也不误判），不影响需求①③④ |
| **相机仍 0Hz（V0.0.96 已将 `initial_reset` 置 true 仍复现）** | 属 USB 链路级故障（供电/带宽/接触/枚举异常），非驱动参数问题 | 按 §13.8 相机条目硬件排查：D435 直连 USB3 口（勿经 HUB）、`dmesg \| grep -iE 'usb\|uvc'` 查掉线、关 USB 自动挂起、必要时更换线缆/接口。导航不受阻（`health=WARNING` 不拦 AUTO 门控），但视觉避障退化为单雷达源 |
| **日志被 `set steering angle: x` 刷屏（20~50Hz）** | 底盘驱动（`hunter_ros2/hunter_base`，vendor 目录）在每个 `/cmd_vel` 回调 `std::cout` 打印转向角，未节流 | 分析时过滤：`grep -v 'set steering angle' /tmp/hunt7.log`；或 `scripts/hunter_log.sh` 导出后离线过滤。驱动属 vendor 代码（git-ignored），不建议直接改 |
| 一次性 `[TensorRT] Using an engine plan file across different models of devices` | `.engine` 非本机/本设备型号生成（换机或文件被旧引擎覆盖） | 不阻塞运行（话题 15Hz 正常）；目标机重生成：`trtexec --onnx=<绝对路径>/yolov8s.onnx --saveEngine=/data/models/yolov8s.engine --fp16` 后重启视觉节点 |
| **已升 V0.0.97 后仍绕不开障碍：不再满舵死磕，但带转向的绕障轨迹每执行 0.1~0.3s 即被 `COLLISION_STOP（行进方向走廊净空 …）` 清零，车在 stop/slow 间往复抖振（V0.0.98 已修）** | 旧碰撞闸把 (v,w) 只按行进方向直线投影求净空，忽略 w 的横移避让分量——绕障弧起点必落在走廊内，安全层反过来封死避障层 | 升级 `hunter_safety`（轨迹扫掠弧碰撞闸，README §10.8 / Deployment_Guide §5.5.1(5)）+ `hunter_bringup`（MPPI 4.0s 时域）；验收：启动日志 `V0.0.98 轨迹扫掠弧=行进中启用`、行进中拦停措辞「扫掠弧净空」；配套 `auto_mission` 取消静置门控消除换点误判 FAULT |
| Ctrl+C 后 `maps/` 只有 `.pcd`，`.pgm/.yaml` 未生成（V0.0.88 前必现） | FAST-LIO2 在 `main()` 于 `spin` 返回**后**才写 PCD（20.7M 点 ≈ 664MB 需数秒至数十秒），而 Ctrl+C 同时终止 `pcd_to_map`，运行期 `MAPPING→非MAPPING` 跳变不会发生 → 原自动转换从不启动 | V0.0.88 起 `pcd_to_map` 退出时派生独立会话后台转换进程兜底：`tail -f maps/pcd_to_map_final.log`（应见 `PCD 已写完整 → 转换成功`），数十秒内 `ls -lh maps/` 应齐 `.pcd/.pgm/.yaml`；仍缺时手动兜底 `python3 ~/HunterEdge/install/auto_mission/lib/auto_mission/pcd_to_map --finalize --pcd-file ~/HunterEdge/maps/hunter_map.pcd --force` |

### 13.9 HunterCore 接入约束与红线（V0.1.05）

> ⚠️ **【现场运维视角】** 以下四条均为**硬约束**，违反其一就会在现场出现“看着在跑、平台没数据”或“指令重复执行”类难查故障。

1. **凭据位置唯一**：Broker/账号/口令/证书只认 `/etc/hunter/kafka/kafka.properties`，`*_params.yaml` 里的同名字段仅为**开发机兜底**（生产留空）；不得入仓、不得进镜像层、不得写日志（`*.pem`/`*.p12`/`*.jks`/`kafka.properties`/`*hunter-*-bundle/` 已在 `.gitignore` 排除）。
2. **至少一次投递，不是正好一次**：断网期间 `telemetry`/`health`/`event` 写入 SQLite（`/data/data_agent/telemetry.db`，`telemetry_cache` 表），**仅当 `dr_cb` 投递证实才删行**；因此平台侧可能收到重复消息，去重由平台幂等消费保证。缓存上限 `cache_max_hours`(24h) 逐旧淘汰，恢复后按 `replay_batch_size`(50)/轮限流回放（防瞬时冲击）；若长时间断网，需人工确认库大小与丢弃量。
3. **指令只能走白名单，遥控超时必须交还**：未知指令一律 `REJECTED`；破坏性指令需 `confirm=true`；`remote_control` 断开后 `remote_agent` **停止发布** `/remote/command`（而非持续发零速），否则车辆不会回到 AUTO（见 §11.3）。
4. **联调判据只看平台侧 `last_online_time`**：车端日志“发送成功”不等于平台收到；`hunter-kafka-check` 退出码 0 且平台在线时刷新才算接入完成（§7.7）。首次接入需确认已**校时**（`timedatectl`）——证书校验对系统时间极为敏感。

### 13.10 上电自动启动链路（V0.1.06）

> ⚠️ **【现场运维视角】** 这一节回答一个具体故障：**“车端自检全绿、平台侧却永远收不到数据”**。
> 实测根因往往不是链路，而是两件事：① **车端根本没在跑**（上电后没人手工执行 `ip link` 与
> `ros2 launch`）；② **消息体不符 HunterCore 契约**（平台消费侧 `schema_name="auto"` 校验不通过，
> 直接进 DLQ，平台表 0 行）。本轮两条一起修。

**一、时序（systemd 依赖链，无需人工干预）**

```
上电
 └─ hunter-can.service        Type=oneshot + RemainAfterExit
      · modprobe gs_usb → 等待 can2 枚举（USB-CAN 晚于内核启动）
      · ip link set can2 down / type can bitrate 500000 / up
      · candump can2 抓帧：必须看到底盘反馈帧 0x211/0x221 才算“底盘通信建立”
      · 退出码：0 成功 / 2 接口始终没出现 / 3 接口 up 但无底盘帧（CAN_REQUIRE_FRAMES=1）
 └─ hunter-edge.service     Requires=hunter-can.service，After=hunter-can.service network-online.target
      · ExecStartPre：hunter_can_up.sh --quick（CAN 幂等复查，失败即整服务失败并重试）
      · ExecStart：hunter_edge_up.sh
         ① CAN 复查 → ② hunter-kafka-check（运营端预检，失败不阻断、落 SQLite 待回放）
         → ③ ros2 launch hunter_bringup hunter_edge.launch.py
              = 传感器/CAN 驱动 → 定位 → 感知 → Nav2/auto_mission（**自动驾驶准备状态**）
              + data_agent（telemetry 10Hz / health 1Hz / event）
              + command_agent（消费 command → 进入相应模式 → 回执 command_result）
 └─ ota-agent.service / remote-agent.service   平台侧交互（与 CAN 无依赖）
```

**二、关键设计取舍（改前必读）**

| 决策 | 原因 |
|---|---|
| CAN 复检放在**两个地方**（`hunter-can.service` + `hunter-edge.ExecStartPre`） | 上电瞬间 CAN 可能尚未枚举，单靠开机一次性 oneshot 容易“第一次就失败”；整栈启动前再复核一次，失败即由 `Restart=on-failure` 走完整时序重试 |
| 严格模式要求**抓到底盘反馈帧** | 只看 `ip link` 的 UP 标志会把“接线错/波特率错/底盘未上电”判成成功——此时 CAN 写入静默丢弃，车辆看着像在跑却不动（最难查的一类现场故障）。台架可用 `--no-strict` / `CAN_REQUIRE_FRAMES=0` |
| 运营端预检失败**不阻断**启动 | 断网时 `data_agent` 会把三类报文落 SQLite（`/data/data_agent/telemetry.db`），链路恢复后按序回放（至少一次）；若阻断启动，则连缓存都不会发生 |
| 整栈启动走 `hunter_edge.launch.py`（新文件）而非直接 `hunter_full.launch.py` | 生产默认 `use_autonomous_nav=true`（自动驾驶准备状态），调试默认是 `false`；薄封装避免改动既有调试入口 |
| `KillSignal=SIGINT` + `TimeoutStopSec=120` | ros2 launch / fast_lio2 需在退出瞬间写 PCD（建图模式）、data_agent 需 `flush` 残留消息；SIGTERM 截断会写出半截 PCD |
| 不新增任何 ROS 话题/消息 | `.ai-rules` 第 3 条；指令落地全部复用既有服务与话题 |

**三、消息体契约对齐（V0.1.06 修复；“平台 0 行”的直接原因）**

`data_agent` 与 `command_agent` 的输出**逐字段对齐** HunterCore 契约
（`contracts/kafka/schemas/*.schema.json`，`additionalProperties=false`）：

| Topic | 旧（不合契约） | 新（契约） |
|---|---|---|
| `telemetry` | 平铺 `velocity/angle/pose_x/fused_object_count/...` | 六段嵌套 `chassis / localization / perception / planning / control / system` + `seq` |
| `health` | `overall_status: OK\|NO_DATA` + 平铺 `cpu_usage` | `status`（8 态受控词表）+ `system{}` + `free_storage_mb` |
| `event` | `{type: hard_deceleration\|overspeed\|low_battery, level}` | `{event_type: harsh_acceleration\|harsh_braking\|harsh_turning\|over_speed\|battery_low\|battery_critical\|emergency_stop\|manual_takeover\|communication_loss, event_level: info\|warning\|critical, description, data}` |
| `command`（入向） | 只读 `type` / `issued_at` / `payload` | 读契约 `command_type` / `timestamp` / `params` / `timeout_ms`，**同时兼容**旧名 |
| `command_result`（出向） | `{type,status,reason,vehicle_state,ts}` | `{command_id, vehicle_id, timestamp, success, result_code, message, data}` |

> ⚠ 平台侧同一份契约也存在自身缺陷（`data-collector` 通配订阅未转正则 → 订阅到字面
> `hunter.*.telemetry` 而永远无消息；见 HunterCore V1.18.12 修复）。**车端契约对齐是必要条件，
> 不是充分条件**：两侧都修好，平台 `last_online_time` 与 `data_collector.vehicle_telemetry` 才会刷新。
>
> ⚠ 已知缺口（不臆造、不伪造）：契约 `health.gear`（OTA P 档门禁）与 `health.lat/lng`（地理围栏）
> 需要底盘档位与 GPS 数据源，当前 `ChassisState` 消息无对应字段（`.ai-rules` 禁止新增消息字段），
> 故**上报中缺省省略**；平台按契约描述“门禁缺数据即拒绝”的安全默认处理。

**四、验收判据（缺一不可）**

```bash
# 1) 开机链路：两个服务都是 active，且 hunter-can 有抓帧成功日志
systemctl is-active hunter-can hunter-edge ota-agent remote-agent
journalctl -u hunter-can -b --no-pager | grep -E '底盘反馈帧|退出码'

# 2) 运营端接入：退出码必须为 0（10 配置 / 20 证书 / 30 认证 / 40 网络 / 50 Topic / 60 投递）
hunter-kafka-check; echo "exit=$?"

# 3) 平台侧（唯一判据）：该车 last_online_time 刷新 + telemetry/health 有数据
#    HunterCore 侧：
#    docker exec hunter-postgres psql -U hunter -d hunter_core -c \
#      "SELECT count(*), max(time) FROM data_collector.vehicle_telemetry WHERE vehicle_id='HUNTER-001';"

# 4) 指令闭环：平台发 enable_auto_driving → 车端 journalctl 出 COMMAND_RESULT {... success:true}
#    且 /auto_mission/status 进入巡航态；重复发同一 command_id → message 含 [DUPLICATE]（不重复执行）
```

**五、实机避坑清单（V0.1.06 首轮实机反馈，改前必读）**

| 坑 | 现象 | 结论/处置 |
|---|---|---|
| `hunter_core_setup.sh` **不带 `--bundle` 重跑必挂**（V0.1.05 起就存在） | `× 接入包目录不存在:` 且 `$BUNDLE_DIR` 为空白 → 步骤③④⑤⑥全没跑（服务全 `inactive`、`hunter-kafka-check` 127） | **V0.1.06 已修**（校验块收进 `REUSE_BUNDLE=0`）；同步到车后重跑即可。根因：复用分支 `BUNDLE_DIR=""`，而 `[ ! -d "" ]` 恒真 |
| `agent_env.sh` **不能写行内注释** | 值变成 `nav   # nav=…` → `hunter-edge` 起来但**静默没进自动驾驶准备状态**（launch 参数非法） | **V0.1.06 已修**；该文件是 systemd `EnvironmentFile`，注释只能**独占一行** |
| `RMW_IMPLEMENTATION` 在 unit 里硬编码 | 开机自启的节点与登录终端里的 `ros2 node list`/`rviz2` **互相看不见**（两套 DDS） | **V0.1.06 已修**：单元不硬编码，改由 `agent_env.sh` 的 `HUNTER_RMW_IMPLEMENTATION` 继承（③ 自动探测运行用户登录 shell 的值；探测不到＝ROS 默认） |
| `ip -details link show` 的状态回显 | `can2 已启用：` 后面空白 | **V0.1.06 已修**：`bitrate` 与 `can state` 在输出里**分属两行**，必须分开 grep（`hunter_status.sh` 同步补 `can state`，bus-off 一眼可见） |
| **setuptools 入口包装找不到发行版元数据**（本轮最关键） | `command_agent` 起后即退（进程表里没有）；`ota-agent`/`remote-agent` 停在 `activating` 重启循环；`hunter-kafka-check` 退 1 带 `PackageNotFoundError`；`source install/setup.bash` 也不解决 | **V0.1.06 已修**。根因：`--symlink-install` 下 ament_python 走 `setup.py develop`，元数据留在源码目录并靠 `easy-install.pth` 注入——而 **`.pth` 对 PYTHONPATH 条目不生效**（setup.bash 提供的正是 PYTHONPATH）→ 模块能 import、元数据找不到。修法：三个 Python Agent 改走 `lib/<pkg>/<pkg>_node` **普通脚本**入口（与 `health_monitor` 的 ament_cmake 做法一致）；自检改为**源码方式优先**；命令包装加装 `/usr/local/bin`（免重登）；`hunter_bringup/scripts/*.sh` 与三个 `*_node` 在 git 里记为 `100755` 并新增 ④.1 可执行位自愈 |
| 脚本可执行位 | `./hunter_status.sh: Permission denied` | **V0.1.06 已修**（git `chmod=+x` + 部署脚本 ④.1 自愈）；临时也可 `bash <脚本路径>` 直接跑 |
| **`command_agent` 起来后立刻退出**（`exit code 1`，`AttributeError: 'CommandAgent' object has no attribute '_health_cb'`） | `__init__` 里 `create_subscription` 引用的四个回调（`_health_cb`/`_chassis_cb`/`_odom_cb`/`_mission_cb`）**类里不存在** → 每次启动都崩在第一个订阅 | **V0.1.07 已修**（补齐回调）。判据：`ros2 node list \| grep command_agent` 有输出；日志出现「command_agent 启动：… 指令链路=Kafka 已就绪」 |
| **`ota-agent` 恒 `activating`**（重启循环，`journalctl` 只见反复重启、无 ERROR 级信息） | `ota_agent.main()` 漏了 `args = parser.parse_args()` → `NameError: name 'args' is not defined` → 非零退出 → `Restart=on-failure` 重启循环（`is-active` 显示 `activating`） | **V0.1.07 已修**。判据：`systemctl is-active ota-agent` = `active`；`journalctl -u ota-agent -n 20` 出现「OTA Agent 启动」 |
| **事件风暴 / 磁盘被 rosbag 写满**（`pgrep -af 'ros2 bag record'` 出现多个进程；同型事件刷屏） | `data_agent.detectEvents` 为 100ms 无状态判定：低电/超速/急转弯/急停在持续期间**每拍命中** → 每秒约 10 条重复事件，且每条拉起一个 `ros2 bag record` | **V0.1.07 已修**：`reportEvent` 加边沿触发抑制期（新参数 `event_min_interval`，默认 10s）。验证：`pgrep -af 'ros2 bag record' \| wc -l` 应≤1，事件不再成批 |
| 平台看不到 OTA 进度 / 遥控事件被判非法 | `ota_status` 发 `{state, detail}`、`event` 发 `{type, level}` + 自造事件类型 → 均不合契约（`additionalProperties=false`） | **V0.1.07 已修**：改契约字段（`status`/`phase`/`progress`；`event_type`/`event_level`），遥控只上报受控词表内类型（`manual_takeover`/`emergency_stop`），其余仅本地日志 |
| **`ota-agent`/`remote-agent` 报 `status=127`**（`/bin/bash: …/install/lib/<pkg>/<pkg>_node: No such file or directory`，`is-active` 显示 `activating`，每 10s 重启一轮） | unit 按 **`--merge-install`** 布局拼路径 `<install>/lib/<pkg>/`，而本工作空间是 colcon **默认的隔离安装**（真实路径 `<install>/<pkg>/lib/<pkg>/<pkg>_node`） | **V0.1.08 已修**：unit 改「隔离安装 → 合并安装 → 源码树」**三候选探测**，找不到时打印候选路径 + 处置命令；**127 一律先看路径，别看业务**。判据：`systemctl is-active ota-agent remote-agent` = `active`；`ls install/<pkg>/lib/<pkg>/<pkg>_node` 存在 |
| **`command_agent`/`ota_agent` 崩在 `_init_kafka`**：`KafkaError{code=_INVALID_ARG, str="Property "dr_cb" must be set through dedicated .._set_..() function"}` | `hunter_kafka.make_producer()` 把回调塞进配置字典（`conf["dr_cb"]=cb`），而 **本库 confluent-kafka 2.16.0 根本没有 `dr_cb` 回调 kwarg**——本机同版本实测：`Producer(conf, dr_cb=cb)`／`{**conf,"dr_cb":cb}`／`p.dr_cb=cb` **三种写法全部失败**，可用回调只有 `error_cb`/`stats_cb`/`throttle_cb`/`logger`，**投递证实唯一入口是 `produce(..., on_delivery=cb)`** | **V0.1.10 已修**：`_ProducerWithDeliveryReport` 包装类在 `produce()` 上自动挂 `on_delivery`（调用方显式传则尊重），对外语义仍是"构造传回调 → 每条消息回调"。⚠ **`hunter-kafka-check` 不传回调，所以自检全绿也照不出这个坑**：Agent 起不来而自检 0 时优先怀疑这里。判据：`journalctl -u ota-agent`/`-u hunter-edge` 不再出现 `_INVALID_ARG` |
| **`ParameterUninitializedException: The parameter 'extra_allowed_types' is not initialized`**（command_agent 启动即崩） | 现场 YAML 写的是 `extra_allowed_types: []`（部署脚本按约定保留现场配置、不覆盖）→ `declare_parameter(name, [])` 在 rclpy 下**无法推断元素类型 → 空数组落成"未初始化"**，`get_parameter(...).value` 直接抛 | **V0.1.10 已修**：新增 `_param_string_list(name)` 捕获该异常/`None` → 返回 `[]`；`extra_allowed_types` 与 `command_type_aliases` 统一走它。**通用口径：字符串数组参数一律用该 helper 读取** |
| `systemctl restart remote-agent` 卡很久且 `Failed with result 'timeout'`（日志一串 `Killing process … SIGKILL`） | 默认 `KillSignal=SIGTERM` 让 Python **直接终止、不走 `finally`** → GStreamer 子进程残留 → systemd 等满 `TimeoutStopSec`(90s) 再强杀整个 cgroup | **V0.1.10 已修**：两个 unit 加 `KillSignal=SIGINT`（Python 抛 KeyboardInterrupt → `finally` 里 `stop_gstreamer()`/`shutdown()`）+ `KillMode=mixed` + `TimeoutStopSec=20`。判据：`systemctl restart remote-agent` **秒级返回** |
| **`TypeError: RcutilsLogger.fatal() takes 2 positional arguments but 3 were given`**（且它出现在 `except` 分支里，**把真错盖掉**） | 本 rclpy 版本的 `RcutilsLogger` 方法**只接受单个 message**，不支持 printf 风格位置参数；`command_agent.py` 有 17 处 `get_logger().X("...%s", args)`（仓库内运行正常的 rclpy 节点 `pcd_to_map`/`fast_lio2_param_injector` 全部用 f-string 单参数） | **V0.1.09 已修**：17 处改为 `%` 预格式化。写作口径：`get_logger().info("...%s" % (x,))` 或 f-string，**不要**再写 `info("...%s", x)` |
| 日志刷 `CONFWARN … is a producer property and will be ignored by this consumer instance` / `[ERROR] websocket-client 不可用` 每 5s | 消费者 conf 混入生产者键（librdkafka 报**规范名**：`queue.buffering.max.ms`/`message.send.max.retries`/`compression.codec`/`batch.size`/`request.required.acks`）；`websocket-client` 未安装（WS 只是备用通道） | **V0.1.09 已修**：`build_client_conf()` 按 `role` 分流（consumer 不写生产者键）；WS 缺包只提示一次并给出补装命令，`hunter_core_setup.sh` 步骤① 自动 `pip3 install websocket-client` |

---

## 14. 文档索引

关联文档如下：

| 文档 | 说明 |
|------|------|
| 《自动驾驶车辆系统详细设计文档 V2.0》 | 本项目的设计基准；本文档全部参数、话题、CAN 协议、坐标系均可追溯至其对应章节 |
| AI 编码任务清单 | 分模块开发任务（任务 00 ~ 任务 17），指导按模块开发与验收 |
| `User_Manual.md` | 面向现场运维人员的用户手册（独立文档，含详细部署/联调/故障排查/自主导航操作流程，**V2.7** 对应软件基线 V0.1.05） |
| `Deployment_Guide.md` | 部署操作文档 **V2.7**（环境要求/环境配置/环境安装/源码部署/功能操作步骤/异常处理全流程，对应软件基线 V0.1.05；HunterCore 接入全流程见 §5.6） |
| `release.md` | 版本历史（V0.0.1 ~ 当前），记录每版主要功能与修复 |

> **追溯原则**：本 README 中所有硬件参数（§2）、软件版本（§3）、话题（§8）、控制模式（§9）、限制（§13）均源自《自动驾驶车辆系统详细设计文档 V2.0》，未虚构功能。自主导航模块（§10）为在设计文档框架内的扩展实现。


## 15. 真 SIL 仿真模式（sil_bridge_agent）

> **V0.1.38 新增**。与 HunterSim V3.9.0 配套，把 CARLA 仿真接入 HunterEdge **真实全栈**，
> 取代此前"仿真侧脚本自车"的假 SIL。部署步骤见 `Deployment_Guide.md` §9，
> 现场操作与「车不动」排查见 `User_Manual.md` §11。

### 15.1 定位：被测软件不变，只换输入来源

```
CARLA 传感器 → HunterSim EdgeLinkRuntime → Kafka carla.{sim_id}.edge_sensor
  → sil_bridge_agent → /lidar_points /camera/camera/... /imu/data
                       /chassis/state /localization/odom /Odometry + TF
  → lidar_perception / vision_perception / sensor_fusion
  → decision_making → auto_mission（mapping cruise）
  → /cmd_vel → sil_bridge_agent → Kafka carla.{sim_id}.edge_control
  → HunterSim control_driver hook → 仿真自车
```

感知、融合、决策、任务调度**跑的是与实车同一套代码和同一套参数**，因此评估结论可迁移。
平台（HunterCore）侧零改动：车端→平台仍走现有 `hunter.<vid>.telemetry/event/health` 契约。

### 15.2 包结构

| 文件 | 职责 |
|------|------|
| `sil_bridge_agent/codec.py` | 坐标系转换 + 信封/payload 编解码（**无 rclpy / confluent_kafka 依赖**） |
| `sil_bridge_agent/session.py` | 会话绑定 + 断流看门狗 + 控制序号 + 各流限频（同样无 ROS 依赖） |
| `sil_bridge_agent/sil_bridge_agent.py` | ROS2 节点 + Kafka 收发线程；`strip_ros_args()` 先剥离 launch 注入的 `--ros-args` 再交给 argparse（V0.2.3） |
| `scripts/sil_bridge_node` | 可执行入口（装到 `lib/sil_bridge_agent/`，**不依赖 setuptools 入口元数据**） |
| `scripts/sil-bridge.service` | systemd 单元（**默认不 enable**，仅 SIL 联调手工 start） |
| `config/sil_bridge_params.yaml` | 话题映射/限频/看门狗/`sim_id` 过滤（**不含任何凭据**） |
| `launch/sil_bridge.launch.py` | 只拉起桥接单进程 |
| `test/` | 229 项单测（V0.5.2；mock rclpy / ROS 消息 / confluent_kafka，无需 ROS 环境；假依赖逐用例 autouse 重注，防合跑污染） |

纯逻辑与 ROS 层分离是有意设计：**坐标反射**与**看门狗边界**这两处最易错的逻辑可在
Windows 开发机直接单测，不必等实机。

### 15.3 SIL 模式下的话题所有权（关键）

`hunter_sil.launch.py` **不启动**真实传感器驱动、CAN 底盘、LIO/EKF、NDT、Nav2、safety_guard、
health_monitor、rviz2。这些节点的输出话题由 `sil_bridge_agent` **独占**：

| 话题 | 实车发布者 | SIL 发布者 | 说明 |
|------|-----------|-----------|------|
| `/lidar_points` | `rslidar_sdk` | sil_bridge（`lidar` 流） | frame `rslidar`，Y 取反 |
| `/camera/camera/color/image_raw` | `realsense2_camera` | sil_bridge（`rgb` 流） | **双层 namespace**，写成 `/camera/color/image_raw` 会静默无消费者 |
| `/camera/camera/depth/image_rect_raw` | `realsense2_camera` | sil_bridge（`depth` 流） | 32FC1，尺寸不符即丢帧 |
| `/imu/data` | `ch10x_driver` | sil_bridge（`imu` 流） | accel 真向量 / gyro 伪向量分别翻转 |
| `/chassis/state` | `hunter_base`(CAN) | sil_bridge（`ego_state` 流） | **必需流**，缺它 `decision_making` 判 `chassis_stale` → ESTOP |
| `/localization/odom` | EKF | sil_bridge（`ego_state` 流） | 仿真真值定位 |
| `/Odometry` | FAST-LIO2 | sil_bridge（**同一对象**） | `auto_mission` mapping cruise 的巡航反馈源 |
| `odom→base_link` TF | EKF `publish_tf=true` | sil_bridge | 缺它 `pointcloud_to_laserscan`/costmap 全丢帧 |
| `map→odom` TF | NDT 重定位 | sil_bridge（**恒等**） | SIL 真值世界系即 map 系 |
| `/cmd_vel` | `auto_mission`（mapping） | `auto_mission`（**不变**） | sil_bridge 只**订阅**并回传仿真 |

> ⚠ **严禁双发布者**：实车模式不得启用 `hunter_sil.launch.py` 与 `sil-bridge.service`；
> SIL 模式不得同时起真实驱动。同名话题两个发布者会让点云/图像互相覆盖，感知结果不可信。

**不新增任何 ROS 话题/消息**（`.ai-rules`）：话题名与 `frame_id` 全部取自
`hunter_bringup/config/sensor_params.yaml`。`carla.*` 是 SIL 专用 **Kafka** 通道，
不走 `topic_name()` 8 Topic 契约（直接用 `confluent_kafka` + `hunter_kafka.config.load_conf`），
契约文件不受影响。

### 15.4 坐标系翻转（CARLA 左手系 → ROS 右手系）

CARLA：X 前 / Y **右** / Z 上；ROS REP-103：X 前 / Y **左** / Z 上。反射矩阵 `R = diag(1,-1,1)`，
`det = -1`，故**真向量与伪向量翻转规则不同**：

| 量 | 类别 | 转换 |
|----|------|------|
| 位置 / 速度 / 加速度 | 真向量 | `(x, -y, z)` |
| 角速度 / 陀螺 / 横摆角速度 | 伪向量 | `(-x, +y, -z)` |
| 四元数 | — | `(-qx, +qy, -qz, qw)` |
| 欧拉角 | — | `(-roll, +pitch, -yaw)` |

这是 HunterSim 侧 `steer = -atan(L·ω / max(|v|,0.5)) / MAX_STEER` 符号约定成立的前提。
把伪向量当真向量翻（或反之）会让转向**反向**，表现为车一打方向就偏离航点。

### 15.5 三条安全语义

1. **会话绑定 + 实例隔离**：正则订阅 `^carla\..+\.edge_sensor$` 会收到所有仿真实例的帧，
   按 `session` boot 帧绑定唯一 `sim_id`，之后只处理该实例数据；`sim_id_filter` 非空时进一步限定。
   boot 幂等（重连重发不重置计数与 `seq`）；异 `sim_id` 的 stop 帧不得终止本会话。
2. **传感器断流停发 ROS 帧**：上行断流 > `watchdog_ms`（默认 500ms）时**停发**，让车端
   `safety_guard` 的 `scan_timeout`/`cmd_timeout` 超时停车语义自然生效——**不伪造零速点云**
   （伪造会让感知以为"前方空旷"）。**控制回传不停**：继续转发全栈产出的 `/cmd_vel`
   （此时已是零速），仿真端由它自己的看门狗决定刹停，两侧语义不互相掩盖。
3. **stop / 进程退出补恰好一帧零速**：收到 stop 帧后停发并补一帧零速；**没收到 stop 帧就退出**
   （SIGINT / systemd 重启）同样补帧（`SessionState.close()`），否则仿真自车会沿用末帧指令
   滑行到看门狗超时（500ms × 3.5m/s ≈ **1.75m**）。`seq` 严格接续，重置会被仿真端按
   `seq<=last` 去重丢弃 → 自车滑行。

### 15.6 巡航启动门控链（排查「车不动」按此顺序查）

`auto_mission` 走 **mapping cruise**（`/auto_mission/start_mapping_cruise`），无需先验地图——
CARLA Town 地图与实车地图不匹配，这正是选 mapping 而非 nav 的原因。

| # | 门控 | 代码位置 | 不满足的后果 |
|---|------|---------|-------------|
| 1 | `/chassis/state` 新鲜 + `fault_code=0` + `vehicle_state=NORMAL` | `decision_making.cpp:135` | `chassis_stale`/`chassis_fault` → **ESTOP**，巡航被闸死 |
| 2 | `behavior.mode == "AUTO"` 且 health 非 CRITICAL | `auto_mission_node.cpp:1117` | `mapping_paused_` → 零速。**故 SIL 默认关闭 health_monitor**（无 CAN 会持续 CRITICAL） |
| 3 | `/Odometry` 新鲜（`cruise_odom_timeout_`） | `startCruiseCallback` | 服务调用直接失败 |
| 4 | `/perception/fused_objects` 新鲜（`isPerceptionAlive()`） | `cruiseControlStep` | 零速。**感知子栈必须启动** |
| 5 | 航点非空（`params_file` 热重载） | `startCruiseCallback` | 零速。**航点必须是 CARLA 场景坐标** |

> **已核实**：mapping cruise **不依赖** `/relocalization/pose`（NDT）。`isLocalizationValid()`
> 仅在 nav 模式状态机调用，故 SIL 无需启动 `hunter_relocalization`。

### 15.7 时钟纪律（V0.5.0 双档：默认墙钟 / `sil_clock_source:=sim` 统一注入）

**默认档 `wall`（V0.4.1 起；`config/sil_bridge_params.yaml` 与 `DEFAULT_CONFIG` 一致）**：
ROS 消息 `header.stamp` 用**墙钟 epoch**（`ros_node.get_clock()`），链路不发布 `/clock`，
下游各节点 `use_sim_time=false`。

**仿真时钟档 `sim`（V0.5.0 E-A 新增，一条开关贯通全链路）**：
`hunter_sil.launch.py sil_clock_source:=sim` 时——

- ① `sil_bridge_agent` 从上行信封 `sim_ts` 推进发布 `/clock`（`rosgraph_msgs/Clock`，
  best-effort + keep_last depth 1，20Hz 线程 `sil-clock`；相邻 sim_ts 差值驱动、
  信封停滞超 `watchdog_ms` 停发、单调不倒退、换会话 reset），且 `_stamp()` 改用信封
  `sim_ts`（等价 `use_sim_time=true`；信封无 `sim_ts` 仍自动回退墙钟）；
- ② launch 统一给 description/perception/decision_making/data_agent/command_agent/
  health_monitor 注入 `use_sim_time:=true`（各子 launch 均显式声明该参数）并打印
  时钟纪律横幅。`sil_bridge.launch.py` 的 `clock_source` 参数经环境变量
  `HUNTER_SIL_CLOCK_SOURCE` 覆盖 YAML 的 `sil_clock_source`（空串沿用 YAML）。

- ⚠ **只改 `sil_bridge_params.yaml` 的 `sil_clock_source`/`use_sim_time` 不会自动切
  下游 `use_sim_time`**——两档必须整条链路一起切（实车/混合域用默认 `wall`）。
  **V0.5.1 L4 启动自检**：绕过 `hunter_sil.launch.py` 直接改 YAML 为 `sil_clock_source: sim`
  或单起桥接时，`run()` 在 `init_ros()` 后打 WARN「时钟自检：sil_clock_source=sim 但
  use_sim_time=false 且非 hunter_sil.launch.py 注入（HUNTER_SIL_CLOCK_SOURCE!=sim）……请改用
  `ros2 launch hunter_bringup hunter_sil.launch.py sil_clock_source:=sim`」；只告警不改行为，
  正常 launch 注入路径（`HUNTER_SIL_CLOCK_SOURCE=sim`）与 `wall` 档不告警。
- ⚠ **2026-12-16 现场教训（V0.4.0 回归）**：只把桥接一端切成信封 `sim_ts`
  （CARLA 经过秒，如 `sec: 6.63`）而下飞节点仍墙钟时，`sensor_fusion.fuseAndPublish()`
  用 `this->now()`（墙钟 epoch ≈1.79e9）减消息 sim 秒戳**恒超时** → 非激光即视觉
  valid 均不成立 → `/perception/fused_objects` **零发布** → `auto_mission` 判
  `/perception/fused_objects 超时，停车等待` → `/cmd_vel` 20Hz 全零；TF 同根因被 tf2
  判「data from the past」。取证：`ros2 topic echo /lidar_points --once --field header.stamp`
  看 `sec` 量级（几十=仿真经过秒，~1.79e9=墙钟 epoch）。
- 控制回传帧的 `sim_ts/step_id`（及 V0.5.0 `quality` 字段）由会话缓存驱动，
  与 stamp 时钟选择无关。**V0.5.2 起缓存单调取大**：多流乱序到达或重发 boot 时
  旧帧不回退已见 `sim_ts`/`step_id`，控制回传帧透传值不倒退（仿真端帧屏障/时钟
  监测不再误判滞后）。
- **红线仍在**：不得手动给节点置 `use_sim_time=true` 而链路无 `/clock` 发布者——
  定时器会停摆（整栈静默不动且无报错，V0.1.38 教训）；`sim` 档由桥接中继 `/clock` 满足该前提。
- 墙钟诊断不受影响：`wall_ts_ns`/`sensor_age_ms` 与 `SIL 数据｜` 明细仍按墙钟对账。
- 历史教训（V0.1.x）：混合时钟域下把 CARLA 经过秒当 Unix epoch stamp 会被下游
  TF/消息滤波器判「远古消息」全量丢弃——故默认墙钟，全链路仿真时钟联调用
  `sil_clock_source:=sim` 整条切换。

### 15.8 关键参数（`config/sil_bridge_params.yaml`）

| 参数 | 默认 | 说明 |
|------|------|------|
| `watchdog_ms` | 500 | 与仿真端 `EdgeLinkSettings.watchdog_ms`、车端 `scan_timeout`/`cmd_timeout` 同口径；**V0.5.2 保持不变**（帧屏障容忍窗口在仿真端，默认 10 步/200ms；车端 `SIL 数据｜` 明细「超看门狗」阈值按各流空闲/实测到达频率自适应） |
| `use_sim_time` | **false** | **V0.4.1 默认回退墙钟**（V0.4.0 曾默认 true 致时钟域回归）：false 用墙钟（与全栈同轴）；仅当仿真端发 `/clock` 且全链路 `use_sim_time=true` 时才可显式置 true（stamp 取信封 sim_ts）。**V0.5.0 起 `sil_clock_source: sim` 时自动等价 true**，见 §15.7 |
| `sil_clock_source` | `"wall"` | **V0.5.0 E-A**：时钟源档位 `wall`（默认，不发布 `/clock`）/ `sim`（从信封 `sim_ts` 中继 `/clock` 且 stamp 走仿真时钟）；`hunter_sil.launch.py sil_clock_source:=sim` 经 `HUNTER_SIL_CLOCK_SOURCE` 覆盖本项（优先于 YAML）；只改本项不会自动切下游 `use_sim_time` |
| `clock_topic` | `"/clock"` | **V0.5.0 E-A**：`/clock` 发布话题名（仅 `sil_clock_source=sim` 生效；`rosgraph_msgs/Clock`，best-effort + keep_last depth 1，20Hz，信封停滞超 `watchdog_ms` 停发） |
| `sim_id_filter` | `""` | 非空 = 只接受该仿真实例（多车/多实例共用 broker 的隔离手段） |
| `round_max_age_s` | 900.0 | **V0.3.9**：最新轮 sim_id 时间戳年龄超过该值视为已停写的历史轮，启动/巡检都跳过不绑定（本地/UTC 双时区取年轻者）；`<=0` 关闭 |
| `auto_start_cruise` | true | **V0.3.9**：会话 boot 后自动调用 `auto_start_service`（默认 `/auto_mission/start_mapping_cruise`）；换新 sim_id 重新排队，stop 帧取消待办 |
| `auto_start_service` | `/auto_mission/start_mapping_cruise` | 自动巡航服务名（`std_srvs/srv/Trigger`） |
| `auto_start_delay_s` / `auto_start_retries` / `auto_start_retry_interval_s` / `auto_start_service_timeout_s` | 2.0 / 30 / 1.0 / 5.0 | 自动巡航延迟、最多尝试次数、重试间隔（**V0.4.1：从服务调用返回后起算**，含阻塞耗时）、单次服务应答等待上限；耗尽只 WARN 并退回人工（链路仍在线）。client 挂独立 `ReentrantCallbackGroup`（V0.4.1） |
| `standby_log_interval_s` | 30.0 | 无会话常驻待命心跳周期（秒，`<=0` 关闭） |
| `waypoints_map_dir` / `waypoints_active_file` | YAML 配 `/etc/hunter/sil_waypoints.d` / `/etc/hunter/sil_waypoints.yaml`（内置裸默认关闭） | **V0.2.0 boot 按地图自动装载航点**，见 §15.10；active 路径须与 launch 的 `auto_params_file` 一致 |
| `sensor_topic_regex` | `^carla\..+\.edge_sensor$` | librdkafka：以 `^` 开头即正则订阅 |
| `lidar_fps` / `rgb_fps` / `depth_fps` | 10.0 | **车端发布限频**（保护 Jetson CPU），与仿真端上行限频相互独立 |
| `imu_fps` / `ego_state_fps` | 50.0 / 20.0 | 同上；`<=0` 不限频 |
| `publish_tf` / `publish_map_tf` | true / true | 接管 `odom→base_link` 与 `map→odom`（恒等） |
| `wheelbase` | 0.46 | 把末帧 `/cmd_vel` 经阿克曼反解成 `ChassisState.steering_angle`（SIL 无真实转角反馈） |
| `battery_voltage` / `battery_soc` | 48.0 / 100.0 | **仿真占位**：置 0 会让 `data_agent` 持续误报 `battery_low`/`battery_critical` |
| `enable_event_report` | true | 链路事件经现有 `hunter.<vid>.event`，**只上报受控词表类型**（`communication_loss`=critical） |
| `enable_health_report` | **false** | `data_agent` 独占 health 1Hz 通道，避免双发布者 |

> **V0.5.0 E-B（链路质量遥测）**：`carla.{sim_id}.edge_control` 控制帧新增可选 `quality` 对象
> （严格对齐 HunterCore V1.30.0 `carla_edge_control.schema.json`）：`recv`（lidar/rgb/depth/imu/
> ego_state 每流 `recv/drop/seq_gaps`）、`last_sim_ts`、`clock_stalled_ms`；正常帧与 stop 零速帧
> 均携带，缺省不写键（旧键集兼容）。
>
> **V0.5.1 L2（1Hz 节流）**：`quality` 快照改按 `QUALITY_SEND_INTERVAL_S = 1.0` 节流携带——
> **首次控制帧与 stop 零速收尾帧必带**，其余帧距上次不足 1s **省略 `quality` 键**（快照为累计值，
> 仿真端 latest-wins 保留最近一次，降频不丢计数）；换会话重置计时；`SessionState(quality_interval_s<=0)`
> 退回逐帧携带（旧行为）。`quality_interval_s` 为 `SessionState` 构造参数，**不是 YAML 配置键**。
>
> ⚠ **凭据出仓**：Broker / SCRAM 口令 / mTLS 证书路径统一来自 `/etc/hunter/kafka/kafka.properties`
> （目录 0750 / properties 0640 / 私钥 0600），本 YAML **不写任何凭据**。

### 15.9 快速验证

```bash
# 编译（纯 Python，无需重编 C++）
colcon build --symlink-install --packages-select sil_bridge_agent hunter_bringup
chmod +x src/hunter_agents/sil_bridge_agent/scripts/sil_bridge_node

# SIL 航点：首选按地图自动生成/装载（§15.10，需先部署 /etc/hunter/sil_waypoints.d/）；
# 手工兜底：仓库模板标定（V0.1.39；坐标必须是实际 CARLA 场景坐标）
sudo mkdir -p /etc/hunter
sudo cp src/hunter_bringup/config/sil_waypoints.example.yaml /etc/hunter/sil_waypoints.yaml
sudo nano /etc/hunter/sil_waypoints.yaml

# 起 SIL 整栈（V0.2.0：auto_params_file 默认即 /etc/hunter/sil_waypoints.yaml，可不带参数）
ros2 launch hunter_bringup hunter_sil.launch.py

# 仿真侧会话 boot 后启动巡航
ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger

# 链路自检（应看到非零频率）
ros2 topic hz /lidar_points /chassis/state /Odometry /perception/fused_objects /cmd_vel
ros2 topic echo /planning/behavior_state --once     # mode 应为 AUTO
```

> **V0.2.13 推荐起栈方式（把两个「人工时机」都收掉）**：`bash src/hunter_bringup/scripts/hunter_sil_up.sh`
> 它按 ⓪→①→②→③→④ 自动串起来：等 broker 上出现**当轮** `carla.*.edge_sensor`（`⓪` 闸门，只查元数据不消费）→ 起 `hunter_sil.launch.py` → tail 日志等 `SIL 会话开始` → `ARM_DELAY`（默认 2s）后自动 `start_mapping_cruise`（失败重试 `ARM_RETRIES`）→ `ros2 topic hz /cmd_vel` 验收。仿真端「会话建立 30s 内必须收到一帧 `/cmd_vel`」这条硬规则（`EDGE_LINK_FIRST_CONTROL_TIMEOUT_S`）至此不再依赖手速。
> `--no-arm`（只想手动遥控建图）/ `--no-verify` / `--no-wait-round`（应急跳过 ⓪）/ `--allow-stale-round`（确知旧轮仍在写时应急放行超龄轮）/ `--boot-timeout` / `--round-timeout`；环境变量 `HUNTER_SIL_ROUND_TIMEOUT`（默认 300）、`HUNTER_SIL_ROUND_MAX_AGE`（默认 900，**V0.3.7 起超出默认阻断**，探针继续轮询到超时 rc=3，应急 `--allow-stale-round`）。
>
> **V0.3.7 判读要点（2026-12-15 现场）**：
> - **⓪ 超龄旧轮默认阻断**：探针只见到创建年龄 > `--max-age`（900s）的旧轮时**不再当就绪放行**，继续轮询等当轮主题；到时仍只有旧轮则 rc=3 并打「只见到超龄旧轮，未见当轮新主题」（上一轮遗留的旧轮被放行会让桥接空转 ≈250s，⑥ 事后才判白跑）。应急：`bash hunter_sil_up.sh --allow-stale-round`。
> - **⑥ 只统计最近一轮**：取日志中最后一个 `SIL 会话开始：` / `SIL 订阅收敛：` 行号，`tail -n +N` 切临时文件后再计数/取证，日志多打一行「统计范围：仅最近一轮」；旧轮空转的 `SIL 无会话` 不再算进当轮。
> - **心跳无帧 age 打 `-`**：`传感器 age=-`（不再 `传感器 age=Nones`），使 ⑥ 档 1 的 `age=[0-9.]+ms` 判据恢复正常。
> - **明细超看门狗按每流周期**：`_stream_age_limit_ms` = `max(1000ms, 3×1000/*_fps)`（`*_fps<=0` 回退 `watchdog_ms`），低频流（depth/rgb）不再每 10s 窗口必挂 ⚠。
> - **⑦ 纳入 `⚠` 与深度稀疏（V0.5.3 修正）**：明细块有 `⚠` 即打 △；「深度图」实测 `收=N(xHz)` `<1.0Hz` **且**明细有 `⚠` 或整场未收到帧时打 △（阻断 `✓`），指向仿真端 `EDGE_LINK_DEPTH_FPS`（0.1≈关闭，先提到 1）、录制/切片上传，并提醒改 `.env` 后必须重启 `huntersim up`；`收=发` 一致、无 `⚠`/无未收到帧的低频档（如 V0.5.2 自适应阈值后的 `0.5Hz`）只打温和提示、不阻断绿灯（`✓` 条件：无零发布/无未收/无订阅者0/下行有帧/无 ⚠/无真稀疏）。
> - **仿真端恢复配置**：`.env` `EDGE_LINK_DEPTH_FPS=1`（先 1 再按面板实测 Hz 调）、`EDGE_LINK_MAX_RECORD_BYTES=8388608`（broker `message.max.bytes` 本场 10485760 已够，换环境需两侧同步；多副本加 `replica.fetch.max.bytes`）；联调轮关录制/切片上传；验收＝面板实际 Hz≈标称、限流丢弃不持续累积、车端 ⑦ 无 ⚠/深度 ≥1Hz/`/cmd_vel 发布者≥1`。
> - **V0.3.8 ⓪ 时区修正**：日志报 `最新轮 … 创建于 ~28800s 前`（约 8h）却只见超龄旧轮时，先对账 `当前本地时间 − sim_id 时间`——sim_id 是 **UTC**，V0.3.7 按本地时解析会把仿真刚起的新轮多算 8h 而被 `--max-age 900` 阻断；V0.3.8 起 `_age_s` 双时区取年轻者，**不要**用 `--allow-stale-round` 掩盖。

> ⚠ **起栈自检（V0.1.39 三处修复 + V0.2.3 参数剥离）**：launch 编排已改经 `OpaqueFunction` 传 `sil_params_file`（旧版在 `_isolated()` 空作用域内求值 → 启动即抛 does not exist）；入口脚本与 `.service` 已由仓库根 `.gitattributes` 强制 LF（旧版 Windows CRLF → `/usr/bin/env: 'python3\r'` exit 127，**127 除查路径外还要查行尾**：`head -1 脚本 | cat -A`）；航点文件缺失只 WARN `Parameter file path is not a file` + `共加载 0 个航点`，不报错、极易被忽略，巡航前必须按上面模板建立并标定。
>
> ⚠ **V0.2.3：`sil_bridge_node: error: unrecognized arguments: --ros-args ...` → exit code 2**。`launch_ros.actions.Node(name=...)` 会无条件追加 `--ros-args -r __node:=sil_bridge_agent`，本节点不是声明式参数节点（YAML 走 `--config`），旧版 argparse 直接退出。已由 `strip_ros_args()` 修复（优先 `rclpy.utilities.remove_ros_args`），**不要**为此把 launch 改成 `ExecuteProcess` 或删掉 `name=`。桥接死亡的连带现象很好认：ROS 话题表全空、仿真端 `control_received=0` + `edge_control_watchdog 控制帧断流`、面板「SIL 等待车端」。
>
> ⚠ **Kafka 主题前置（非车端缺陷）**：`carla.{sim_id}.edge_sensor` / `.edge_control` 是**每轮仿真按 sim_id 新建的一次性主题**。broker 若 `auto.create.topics.enable=false`（或 mTLS 主体缺 CREATE/READ/WRITE），仿真端会报 `Topic carla.<sim_id>.edge_sensor not found in cluster metadata`、生产者报 `Failed to update metadata after 1.0 secs`。处置：测试环境开自动建主题，或由仿真端会话启动时用 AdminClient 预建两主题（sim_id 每轮变，手工建一次无效）；ACL 需覆盖 `carla.*` 的 CREATE/DESCRIBE/READ/WRITE。

> ⚠ **V0.2.5：桥接晚启动/中途重启 ⇒ 整场 `control_received=0`（偏移与 Topic 发现）**。仿真端每轮新建 `carla.{sim_id}.edge_sensor`，**boot 会话帧就是该 Topic 的 offset 0**，而仿真侧 `session.py` **只认 boot 帧**才把会话置 active。旧版传感器消费者用 `auto.offset.reset=latest`，桥接晚于 boot 启动（或中途重启）时消费者落在 Topic 尾部（boot 之后）→ 整场拿不到 boot → 车端不建会话、`/cmd_vel` 帧全被拒（`rejected_frames` 持续上涨）。另外正则订阅（`sensor_topic_regex`）发现新 sim_id 的 Topic 靠**元数据刷新**，librdkafka 默认 `topic.metadata.refresh.interval.ms=300000`（300 s），而首帧控制窗口只有 30 s。本版已改：`earliest` + `topic.metadata.refresh.interval.ms=5000`。
>
> **约束**：`earliest` 要求 `sil-bridge` **常驻**（`scripts/sil-bridge.service` 已 `Restart=on-failure`/`RestartSec=5`），**不要跑一轮起一次**——`earliest` 仅在该 group 对目标 Topic **无已提交 offset** 时生效（新 sim_id 的新 Topic 天然无提交）；若复用同一 `sim_id` 并清过 offset，会回放历史旧 boot（旧 `map_id` 装载错图、旧 `session_id` 判定错乱，症状与本次修复前几乎一样，极易误判为「没生效」）。也不要靠反复 restart 来「重放」：同 Topic 已自动提交的偏移会继续续用。
>
> **三锚点验收**：① 仿真端日志 `EdgeLink session boot` **只有 1 条 INFO**；② 车端 `journalctl` 中能搜到 `session active`；③ 仿真端 `control_received` **5~10 s 内 >0**（`boot_resends` 停在 `0~2`、`control_group_id` 带 sim_id 后缀）。三者缺一先查前一个锚点，不要直接怀疑算法。

> ⚠ **V0.2.6：桥接「一切正常但一帧都没有」 ⇒ 三个工作线程一创建就退出 + 订阅未收敛**。`init_kafka()` 在**末尾**启动三个工作线程，而三个循环条件都是 `while self.running`，`self.running = True` 却写在 `run()` 里 `init_kafka()` **返回之后**——`Thread.start()` 返回时新线程已判 `False` 秒退，**消费循环一次都没跑过**。这类失败在所有排查手段下**完全静默**，故本版同时补三条可观测性与一条收敛：① 传感器消费者挂 `error_cb`（ACL/集群/认证错误只在它里面可见）；② `subscribe(..., on_assign=...)` 打印 `SIL 分区已分配：carla.{sim_id}.edge_sensor[0]`（同组第二消费者会静默空转）；③ 新增 `sil-discovery` 线程，每 `topic_discovery_interval_s`（默认 5s）`list_topics()` 把订阅**收敛到最新一轮**（`sim_id` 内嵌 14 位时间戳，定宽字典序即时间序）——`carla.*` 常年堆积历史轮次，宽正则 + `earliest` 会整个回放（旧 boot 顶掉当轮会话、旧 `map_id` 覆盖航点）；④ 首帧打一条 `SIL 首帧到达：topic=… partition=0 offset=…`。
>
> **四行锚点按序看，缺哪行查哪段**：`SIL 分区已分配` → `SIL 订阅收敛` → `SIL 首帧到达` → `SIL 会话开始`（随后每 10s 一条 `SIL 链路：…`）。启动 30s 仍无会话时会打 `SIL 自检：…` 并按三口径点名根因：看不见任何 `carla.*` ⇒ ACL 缺 DESCRIBE/READ 或集群不对；可见但未分配到分区 ⇒ 同 group 第二个消费者独吞唯一分区（`systemd` 常驻与手工 `ros2 launch` 只能留一个）；已分配无帧 ⇒ 偏移或仿真端未写。`SIL Kafka 客户端错误：…` 一旦出现，先按原文判 ACL/认证/集群，不要先怀疑偏移。

> ⚠ **V0.2.7：`control_received=0` 而车端日志“一切正常” ⇒ 启动了历史轮次（先订阅后收敛）**。`carla.*` 是每轮仿真按 `sim_id` 新建的一次性主题，broker 上会长期堆积几十个历史轮次；V0.2.6 是「先按宽正则 `subscribe()`、再由发现线程收敛」，而 `earliest` 在收敛前的那几秒里已经把**全部**历史分区从 offset 0 回放了一遍（实测 9 个），旧轮次的 boot 帧先到就把会话绑死 → 控制帧发往**旧** `edge_control`，仿真端在听当轮主题 ⇒ `control_received=0` **必然**。本版启动时先 `list_topics` 收敛、再实名订阅最新一轮；换轮次还会 `SIL 会话切换：结束旧轮次 …` 并给旧主题补一帧零速。
>
> **启动顺序**：优先「先起仿真端、确认 `carla.*.edge_sensor` 已创建，再起车端栈」。反之则启动瞬间无主题可见，桥接仍走正则（日志为 `SIL 订阅：…（正则；启动时 broker 未返回任何 …）`），必须盯到 `SIL 订阅收敛：…` 或心跳里的 `订阅=` 变成实名为止。启栈时已收敛的日志是 `SIL Kafka 就绪：订阅 carla.{sim_id}.edge_sensor（实名）`。
>
> **新锚点（按序看五行）**：① `SIL Kafka 就绪：…（实名）`（若是「（正则）」看下一条）；② `SIL 订阅收敛：…（可见 N 轮：…）`（**启动即实名时没有此行是正常的**）；③ `SIL 首帧到达：topic=… offset=0`（topic 的 `sim_id` 必须等于当轮）；④ 仅 **1** 条 `SIL 会话开始` + 每 10 s `SIL 链路：…`；⑤ 每 60 s `SIL 发现心跳：巡检 #N（上次 X.Xs 前…），可见 N 轮，订阅=…，分区=…，会话=…`（**V0.2.8 起由看门狗线程输出**：`#N` 不增长或「上次」一直变大 ⇒ 发现线程卡在 `list_topics()`；`异常=…` 直接给最近一次巡检失败原因）。
>
> **航点属主**：`[Errno 13] Permission denied: '/etc/hunter/sil_waypoints.yaml'` 是属主问题（部署时 `sudo cp` 成 root 文件），不是路径写错；按日志行里的 `sudo chown $(id -un) … && sudo chmod 664 …` 处置后**重新发一次** `start_mapping_cruise`（航点只在热重载时生效）。不处置也能跑，但用的是旧图占位航点，速度与场景无关（会出现 9 m/s 这类无意义超速）。

> ⚠ **V0.2.8：`control_received=0` 且启动后 90 s 内「一条日志都没有」⇒ 先看巡检计数，不要先怀疑算法**。现场（2026-12-03 14:10:42–14:12:14）锚点全绿：`SIL 订阅收敛：carla.sim-20261203055039-56ac2b60`（可见 10 轮）→ `SIL 首帧到达：… offset=0` → `SIL 会话开始：map=Town04` → 唯一一条 `SIL 发现心跳` → 会话仅 2.9 s 就被 stop。但绑到的是**已停写的旧轮**（当轮主题 14:11:00 才创建，桥接 14:10:42 就选了它），控制帧发往旧 `edge_control` ⇒ `control_received=0`；而 V0.2.7 的心跳写在巡检线程循环体末尾，巡检卡在第二次 `list_topics()` 后**心跳与异常日志一起消失**，60 s 心跳位、30 s 自检位全空，进程却没退出。本版判据只有一条：`SIL 发现心跳：巡检 #N` 的 `N` 是否在涨。`N` 不涨或「上次巡检 X.Xs 前」的 X 一直变大 ⇒ 发现线程卡死（`list_topics` 硬截止会在超时后把原因写进下一次心跳的 `异常=…`）；`N` 在涨而无会话 ⇒ 会打 `SIL 链路：无会话（… 巡检 #N …）——等待仿真 session boot 帧`，那就是**仿真端当轮还没起**，按启动顺序处理；首轮几秒就结束则看 `SIL 旧轮警示`（绑定到了停写旧轮）。

> ⚠ **V0.2.9：心跳正常、巡检 #N 在涨，但每轮 `SIL 元数据查询失败` 且可见轮次不变 ⇒ AdminClient 句柄挂死（V0.2.8 硬截止救不活它）**。现场（2026-12-03 14:33–14:35）：桥接先于仿真建主题启动，收敛到已停写旧轮（可见 11 轮）；当轮主题 14:34:39 才创建，此后每轮 `list_topics` 都超时、可见轮次永久冻结在 11，订阅换不过去 ⇒ 控制帧发往旧 `edge_control`、仿真端首帧控制超时。根因：`admin_client` 只构建一次永不重建，librdkafka 默认 `socket.timeout.ms=60s` 把挂起的 broker 线程拖满，硬截止只能放弃结果、救不活句柄。本版判据与自愈：`SIL AdminClient 已重建（元数据连续失败达阈值）` 出现后，看心跳 `可见 N 轮` 是否恢复增长、`SIL 订阅收敛` 是否换到当轮；仍冻结 ⇒ broker 元数据持续不可达/ACL 不足。同场并存的两个纪律项不变：`SIL 分区已分配：-`（空分配）⇒ 同 group 双消费者二选一；`SIL 旧轮警示` ⇒ 先仿真后车端。

> ⚠ **V0.2.10：`SIL AdminClient 已重建` 出现了，但每轮仍 `SIL 元数据查询失败` 且可见轮次仍冻结 ⇒ 挂的是新建 admin 连接层，句柄重建救不到**。现场（2026-12-03 14:59–15:00）：两次重建后新句柄的 `list_topics` 仍每轮超 6s 硬截止、可见 12 轮不变；而同场消费者既有连接拿到分区并收帧、producer 既有连接整场投递正常 ⇒ 既有连接可用、新建连接挂起。本版判据与自愈：`SIL 元数据回退已启用：AdminClient 不可用，改借传感器消费者既有连接查询` 出现后，看心跳 `可见 N 轮` 是否恢复增长、`SIL 订阅收敛` 是否换当轮（降级态可长期运行，每 12 轮重试 admin，成功打 `SIL AdminClient 已恢复`）；若连 `SIL 元数据回退亦失败` 都出现 ⇒ 既有连接也不可用，按连接层取证查 broker/网络路径（release.md V0.2.10 §五）。会话期不借消费者句柄（防 poll 阻塞断流误判），那条路径仍走 V0.2.9 重建。**16:20 场跟进取证再定性**：openssl 新建 TLS 握手正常、`ss -tnp` Send-Q≈1 MSS 滞留、admin/消费者/producer 同挂而仿真机自身客户端正常 ⇒ 车端 NAT 路径上已建立流的传输层黑洞，软件层排除；`SIL 元数据回退亦失败` 是 V0.2.10 在该场景的正确报警，取证顺序见 release.md V0.2.10 §五跟进取证段。**16:32 二次跟进**：pcap 已自愈、上行实为 WiFi wlP1p1s0、三个 root 常驻服务同窗不受影响 ⇒ 整路径/NAT 假设降级，剩「进程内 vs 每流窗口事件」两分支，判别器＝py-spy dump + 桥接端口 pcap 对照（release.md V0.2.10 §五二次跟进）。**16:50 三次跟进**：py-spy 坐实约 230 条探针 daemon 线程堵死在 list_topics C 调用（自身 timeout 不生效）、ss 全 Send-Q=0 ⇒ 进程内元数据通道卡死＋线程泄漏，V0.2.9/V0.2.10 同进程自愈结构性无效；**四次跟进（16:58）**：新进程一次性探针 OK 0.20s / 319 主题 ⇒ 进程内毒化坐实，已出 V0.2.11 子进程隔离探针（见下块）。

> ⚠ **V0.2.11：元数据探针改子进程隔离——进程内 list_topics 挂死永久毒化，三套同进程机制整体退役**。判别器：桥接进程仍每轮失败的同时，同配置新进程一次性 `list_topics(timeout=5)` 0.20s 返回 319 主题（16:58）⇒ 毒化限定在 sil_bridge 进程内（进程内 C 调用一旦挂起永不返回，librdkafka 自身 timeout 不生效；16:50 py-spy 约 230 条泄漏的 sil-meta 线程全堵在那里）。本版每轮巡检 spawn 短命子进程（`meta_probe.py`）查元数据：conf 走 stdin JSON（凭据不进 argv），父进程 `subprocess.run(timeout=topic_discovery_timeout_s+1)` 到期硬 kill，子进程自身另收紧 socket/metadata 超时 3s；失败保持当前订阅，连续失败后恢复打 `SIL 元数据探针已恢复（子进程隔离，耗时 X.XXs，连续失败 N 轮后）`。**退役锚点**（出现 ⇒ 旧版仍在跑）：`SIL AdminClient 已重建` / `SIL AdminClient 已恢复` / `SIL 元数据回退已启用` / `SIL 元数据回退亦失败`；配置键 `admin_rebuild_after_failures`/`metadata_fallback_timeout_s`/`admin_degraded_retry_rounds` 已移除（旧 YAML 残留键被忽略）。验收：心跳 `可见 N 轮` 恢复增长 + `SIL 订阅收敛` 换当轮 + `py-spy dump` 无 sil-meta 线程 + 仿真端 `control_received` 5~10s 内 >0（别忘了补 `start_mapping_cruise`）。**五次跟进（2026-12-07）**：探针面全绿（每轮成功、零残留、零泄漏）但运行期换轮仍冻结——py-spy native 栈坐实新挂点＝跨线程 `subscribe()` 卡在 cimpl 句柄串行化锁自旋（从未进入 librdkafka），已出 V0.2.12 换轮订阅归位消费线程（见下块）。

> ⚠ **V0.2.12：换轮订阅只由消费线程执行——巡检判出新一轮后只排队，绝不触碰 consumer 句柄**。现场（2026-12-07，pid 6007）：子进程探针正常判出新一轮，但 `SIL 订阅收敛` 永不出现、巡检计数冻结；py-spy native 活体栈：sil-discovery 停在 `Consumer_subscribe → Handle_serialize_enter → usleep` 自旋（**从未进入 `rd_kafka_subscribe`**）——confluent_kafka Python 绑定层的消费者句柄串行化锁在 poll in-flight 期间被另一线程的 subscribe 撞上就永久互等。本版：运行期巡检（defer_subscribe）只置 `_pending_topic` 并打 `SIL 换轮已排队：旧 → 新（订阅由消费线程执行；可见 N 轮）`，由 `kafka_loop` 顶部 `_apply_pending_subscribe()` 在 ≤1 拍内落地订阅 + 收敛日志 + 旧会话收尾补零速；启动路径（init_kafka 同步收敛/退正则）逐字不变。**验收锚点成对看**：`SIL 换轮已排队` 后 ≤1 拍内必现 `SIL 订阅收敛`；**只排队不收敛** ⇒ 消费线程也挂了（py-spy 查 sil-sensor 栈，与历次「巡检冻结」异形，取证优先不盲改）。V0.2.11 退役锚点清单继续有效。

单测（无需 ROS 环境）：`cd src/hunter_agents/sil_bridge_agent && python3 -m pytest test -q` → 238 passed（V0.5.4 基线 229 + 9 新增：`test_v054_boot_waypoints.py` 7 条 boot 航点解析/校验/渲染 + `test_sil_bridge_node.py` 2 条节点级 boot 航点装载/回退；`hunter_bringup` 4 passed）。

> ⚠ **V0.5.0：SIL 三端闭环阶段 2（车端时钟中继 + 链路质量）**。`sil_bridge_agent` 新增 `/clock` 中继（`sil_clock_source: sim` 时 20Hz best-effort，信封 `sim_ts` 驱动、停滞超 `watchdog_ms` 停发、单调不倒退）与控制帧 `quality` 字段（`recv/drop/seq_gaps/last_sim_ts/clock_stalled_ms`）；`hunter_sil.launch.py sil_clock_source:=sim` 统一注入下游 `use_sim_time:=true`（子 launch 均声明该参数），默认 `wall` 与 V0.4.1 行为一致。**验收**：`ros2 topic hz /clock`（sim 档 ≈20Hz、wall 档无输出）；`ros2 topic echo /lidar_points --once --field header.stamp`（sim 档 sec 为仿真经过秒）；控制帧 payload 解码含 `quality`。**未闭环**：本机无 ROS2/colcon，launch 参数传递与 `/clock` 实机待车端验证。

> ⚠ **V0.5.1：三端审查整改（L2 `quality` 1Hz 节流 + L4 启动时钟纪律自检）**。`quality` 不再逐帧携带：首帧与 stop 零速帧必带、其余帧满 1s 才带（省略该键，快照累计不丢计数，仿真端 latest-wins）；启动时若 `sil_clock_source=sim` 但非 launch 注入（`use_sim_time=false` 且 `HUNTER_SIL_CLOCK_SOURCE!=sim`）打 WARN「时钟自检」并给正确起栈命令；`hunter_sil_up.sh` 退出兜底清 `/tmp/hunter_sil_round.$$.log`、`/tmp/hunter_sil_gate6.$$`、`/tmp/hunter_sil_detail.$$`。**验收**：控制帧解码 `quality` 约 1Hz 出现且 stop 帧必带；绕过 launch 改 YAML 为 sim 时应见「时钟自检」WARN，按提示整条起栈后消失。**未闭环**：`bash -n`、车端 colcon 重编与实机验证待执行。

> ⚠ **V0.5.2：现场真 SIL 三端闭环整改（时钟/步序单调 + 流到达阈值实测自适应）**。现场真 SIL 日志（HunterSim `huntersim up` + 车端 `hunter_sil_up.sh` + `/viz` 截图）暴露：① 仿真端帧屏障把 tick 拖到 ~10Hz、场景 elapsed 墙钟化、`/viz` 不展示 verdict/invalid_reasons（仿真端 V3.12.2 修复）；② 车端控制回传帧 `sim_ts`/`step_id` 被多流乱序到达的旧帧回退，仿真端帧屏障/时钟监测误判滞后。本版：`session.py` 的 `_last_sim_ts`/`_last_step_id` 在 boot 与 `note_sensor()` 改**单调取大**；`sil_bridge_agent.py` 的 `_stream_age_limit_ms(..., observed_hz)` 按窗口实测到达频率自适应（`min(标称, 实测)`，仅 ≥2 帧采信），`SIL 数据｜` 明细不再对深度等稀疏流每窗误报 ⚠；`sil_bridge_params.yaml` 仅注释更新（键集不变，`watchdog_ms` 仍 500ms）。**验收**：`pytest -q test` 229 passed；实机确认控制回传帧 `sim_ts/step_id` 不回退、`SIL 数据｜` 明细无 ❌ 误报。**未闭环**：本机 Windows 无 bash/ROS2，`bash -n src/hunter_bringup/scripts/hunter_sil_up.sh` 未跑、车端 colcon 重编与实机验证待执行。

> ⚠ **V0.5.3：现场真 SIL 脚本三处判读修复（`hunter_sil_up.sh`）**。2026-12-18 修复后真 SIL 现场（仿真端 V3.12.2 / 车端 V0.5.2）：② `sim_id=sim-20261218072940-03716f13`、③a 8 航点 1.2 m/s、④ `/cmd_vel 20.008`、⑤ 三层贯通、⑥ 三种 ESTOP 来源均 0、⑦ 各流收=发、丢=0、明细无 ⚠；但脚本仍有三处失准：① ②/⑦ 之后又打印「桥接先绑到了旧轮…继续待命」（实际会话已建立，启动期「SIL 旧轮警示」被全日志 grep 翻出）；② 会话运行期每 30s 仍打「⏳ SIL 待命」并 `tail -n 300` 贴出旧行（`SIL 链路：无会话 巡检 #19`）乱序；③ 明细 `深度图 收=5(0.5Hz) 发=6(0.6Hz) 丢=0` 且 `⚠` 0 行（V0.5.2 自适应阈值已不误报），⑦ 仍打「△ 深度图实测仅 0.5Hz（< 1Hz，稀疏）」并阻断 `✓`。本版：主循环按日志最后一条 `SIL 会话开始/结束` 标记判定会话态，旧轮警示只在 `last_arm_ln=0` 的待命态报一次；30s 心跳运行态改打 `⏳ SIL 运行中：已接入 sim_id=…` 且只 `tail -n +last_arm_ln` 取当轮 `SIL 链路：sim_id=` 行，待命态只取当轮锚点/近期窗口的 `SIL 待命：|SIL 链路：无会话`；⑦ 仅在 `n_warn>0 || n_unrecv>0` 且 `depth_hz<1.0` 时置 `depth_sparse` 告警阻断，`n_warn=0 && n_unrecv=0` 时只打温和提示不阻断 `✓`。**验证**：本机 Windows 无 bash/ROS2（WSL 未安装），`bash -n` 未跑；已用 Python 静态校验 LF（CRLF=0）、`if/fi`/循环/`case`/花括号平衡，Python 单测无改动（229 passed、hunter_bringup 4 passed 不变）。**未闭环**：实机重跑确认运行态心跳/无旧行回贴/深度低频提示与 `✓` 输出。

> ⚠ **V0.5.4：真 SIL 车辆一直不动——车端航点不再用「地图 spawn 列表前 8 点」静态文件，改为 boot 帧下发 ego 出生车道航点并翻系落盘**。2026-12-18 现场（HunterSim `huntersim up` + `hunter_sil_up.sh`，map=Town06、sim_id=sim-20261218084120-85de585e）：场景下发后车辆一直不动、日志 `ego_physical_stuck_edge` 持续。根因：仿真端 ego 按 `scene_key` 散列选出生点（如 (503.56, 41.73, yaw≈0)），而车端 mapping cruise 消费的静态 `sil_waypoints_<map>.yaml` 取自地图 spawn 列表前 8 点，与出生位姿无关 → 斜插首点冲出路外物理卡死（仿真端 V3.12.4 已随 boot 帧 `meta.waypoints` 下发沿实际出生车道链的航点，见 HunterSim release.md V3.12.4）。本版：`sil_waypoints.py` 解析/校验/翻系/渲染（CARLA→ROS `position=(x,-y,z)`、`yaw=-yaw`，首点距 ego >0.30m、相邻 ≥2m、≤32 点）；`sil_bridge_agent.py` boot 分支优先 `_apply_boot_waypoints()`，缺省/非法/写失败回退静态 `sil_waypoints_<map>.yaml`（旧仿真端无 `meta.waypoints` 行为不变）；`gen_sil_waypoints.py` 的 `CRUISE_PARAMS` 抽为单一事实源。**验证**：`pytest -q test` **238 passed**；配套 HunterSim 3.12.4（`pytest tests -q` 2104 passed）、HunterCore V1.30.4（`verify_data_layer.py` 37 项通过）。**部署**：`colcon build --symlink-install --packages-select sil_bridge_agent` 后重跑 `hunter_sil_up.sh`。**验收**：车端日志 `boot 航点已装载：沿 ego 出生车道 N 点…`、`/etc/hunter/sil_waypoints.yaml` 首点与 ego 出生位姿同车道；仿真端日志 `sil_waypoints_ready`。**未闭环**：本机 Windows 无 ROS2/colcon，实机复测待 Jetson。

> ⚠ **V0.4.1：SIL 车不动 + `/perception/fused_objects` 无帧 + 桥接自动巡航 30/30 超时 + 脚本却每轮打「③ 巡航已发起」**。现场（2026-12-16 四轮，同一批 09:47 长驻进程）：`/lidar_points` header `sec: 6.63`（仿真经过秒）⇒ 桥接 sim 戳与全栈墙钟不同轴 → `sensor_fusion` 恒超时 → `fused_objects` 零发 → 巡航发零速；同时桥接 `call_async` 累计 120/120 个 5s 超时（服务端实际每次已执行），脚本 ③ 因全日志 `grep "自动巡航已启动"` 恒真而从未走兜底。本版四处修复：桥接默认墙钟（§15.7）、巡航 client 独立 `ReentrantCallbackGroup` + 重试间隔从返回后起算、脚本 ③/③a/⑤b 改当轮日志切片（自最后 `SIL 会话开始：sim_id=<当轮>` 起）、`auto_mission` 重复 start 航点未变时保持进度。**验收**：`ros2 topic echo /lidar_points --once --field header.stamp` 变 ~1.79e9；`ros2 topic hz /perception/fused_objects` 非零；`/cmd_vel` 非零。另见 `/perception/vision_objects` 0 帧 ⇒ `vision_perception`（lifecycle 节点）未 activate/TensorRT 引擎加载失败，查 `grep -i 'vision_perception\|TensorRT' /tmp/hunter_sil_up.log`，非车不动必要条件。

> ⚠ **V0.2.13：首帧控制超时 / 模式横跳 / 深度不可用——三层要分开看，别混成一个锅**。现场（2026-12-07 16:14:39–16:17:34）：① **致命项在操作不在算法**——`auto_mission` 上电不自动巡航，现场没调 `start_mapping_cruise`，而 `cruiseControlStep()` 在 `!cruise_active_` 时是**静默**的（旧版只有「曾发过指令」才补一帧零速），于是 30s 内 `/cmd_vel` 一帧不产，仿真端判 `edge_control_unavailable` 并停写主题；**「被 ESTOP 卡住」不等于失败，「没调服务」才是失败**（巡航一旦激活，即使 `mapping_paused_` 也每拍发零速）。本版双保险：`hunter_sil_up.sh` 自动发服务 + `mapping_idle_cmd_hz`（SIL 5Hz）待命零速心跳。② **次生在参数口径**——SIL 下 `/chassis/state` 来自 Kafka `ego_state` 流（限频 20Hz，实测交付 ≈7.4Hz、周期 135ms > `chassis_timeout=100ms`，叠加消费停顿可达 500ms+），仲裁 10Hz 逐拍重算且无迟滞 → 一帧到就 AUTO、一超时就 ESTOP。本版 `mode_confirm_ticks` 只钝化「退出紧急模式」（进 ESTOP 始终当拍生效），SIL 覆盖为 `chassis_timeout 0.5` / `5 拍`；实车基线仍是 `0.1` / `3`，**不要**为了 SIL 去改 yaml。③ **深度三层断点**——记录上限（1280×720 32FC1 ≈4.9MB > 1MiB，仿真端直接丢该流）/ 编码（`32FC1` 旧版被感知判「转换失败」）/ 投影口径（检测框是彩色 640×360 像素，直接索引 1280×720 深度图会取到左上 1/4 象限的错像素，测距系统性偏小）。本版修了后两层；第一层口径已定为 **8 MiB**（仿真端 `.env` 加 `EDGE_LINK_MAX_RECORD_BYTES=8388608`，该值同时决定 kafka-python 的 `max_request_size`；broker 抬 `message.max.bytes=8388608` 后重启——**两处必须同步**，只改一侧仍丢/仍拒；`carla.*` 每轮新建，新主题自动继承 broker 默认值）。车端无需改动（librdkafka `fetch.max.bytes` 默认 50 MB 会自动放大单条消息），详见 release.md V0.2.13 四。

> ⚠ **V0.2.14：桥接 300s 空转 = 重复消费者抢单分区；“车不动”还要分清 吞吐 与 模式**。现场（2026-12-07 17:45–17:50）：脚本 ⓪/① 都过，② 等满 300s 无「SIL 会话开始」，桥接自检已点名 `已发现 carla.sim-….edge_sensor 但 271s 内未分配到分区…同 group 下的第二个消费者会把分区独吞`；而仿真端同一时刻是健康的（`control_hz 4.41→5.1`、`control_age_ms 8.8`、`watchdog_tripped=false`）⇒ 会话被**另一个** `sil_bridge` 接走。根因：旧版脚本只在 `INT/TERM` 挂 cleanup，② 超时走 `die` 直接退出，把 `ros2 launch` 与桥接留成孤儿，**每失败一次多一个**；而 `carla.*.edge_sensor` 固定单分区（`edge_link._create_topics` 的 `num_partitions=1`），同 group 的第二个消费者必然抢走分区（Kafka 语义，不是竞态）。本版 `hunter_sil_up.sh` 起栈前先按 `pgrep -af 'hunter_sil\.launch\.py|sil_bridge_node|sil_bridge_agent'` 查残留并清（可执行文件是 `sil_bridge_node`、ROS 节点名是 `sil_bridge_agent`，两个都要匹配；桥接优先 `SIGINT` 以补零速帧），若 `systemctl is-active sil-bridge` 则先 `systemctl stop sil-bridge`（单元 `Restart=on-failure`，被杀 5s 自愈会继续抢分区）；`--no-clean` 关闭自动清理，失败退出由 `EXIT` trap 收尾。**第二层口径（吞吐 ≠ 尺寸）**：`.env` 生效后（`record_limit_bytes=8388608`、`sensor_record_dropped=0`、`send_errors=0`）各流仍全线塌到 ~2Hz（`depth 0.99/3`、`rgb 2.6/10`、`imu 2.04/50`、`ego_state 6.88/20`）⇒ 4.9MB 单条的**可持续吞吐只有约 5MB/s**，`send()` 每次等满 `max_block_ms=1000`，而 `_publish_ego_state` 是持 `_lock` 调 `_send()` 的，把编码线程与控制消费一起拖住。面板“控制 5Hz 正常 + 无看门狗”但车不动，是因为下发的是 `behavior.mode=ESTOP` 下的 5Hz 零速待命心跳（ESTOP 期间不巡航）。降载：`EDGE_LINK_DEPTH_FPS=1`，**改 `.env` 后必须重启 `huntersim up`**（配置只在进程启动时读一次；面板「传感器标称」列就是 `sensor_nominal_fps`，是“生效未生效”的最快依据）。另外本场 broker `message.max.bytes=10485760`（`STATIC_BROKER_CONFIG`）已够用：核查用 `--entity-name` **1**、容器内连 `localhost:9092`，**不要重建生产 broker**。

### 15.10 分地图航点与 boot 自动装载（V0.2.0）

CARLA 各 Town 的可用航点**不应硬编码**（坐标随 CARLA 版本变），正确来源是运行中 server 的出生点池（全部位于可行车道，天然满足 auto_mission 的 ≥2m 间距与可直达约束）：

```bash
# ① 仿真机（Windows，server 运行中且不在进行 SIL 会话；carla 包与 server 同版本）
python src/hunter_agents/sil_bridge_agent/tools/gen_sil_waypoints.py \
    --maps all --out-dir ./sil_waypoints.d        # 逐图产出 sil_waypoints_Town01..15.yaml

# ② 整个目录部署到 Jetson
scp -r sil_waypoints.d hunter@<jetson>:/tmp/
ssh hunter@<jetson> 'sudo mv /tmp/sil_waypoints.d /etc/hunter/'   # → /etc/hunter/sil_waypoints.d/

# ③ 之后每轮仿真：起栈→boot→直接发起巡航，航点自动随地图切换
ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger
```

机制要点：
- **坐标系纪律**：生成器输出 ROS 侧坐标（`x_ros=x`、`y_ros=-y`、`yaw_ros=-yaw_carla`，§15.4 同源），与桥接发布的 `/Odometry` 真值严格同系；单测断言生成器转换≡`codec`，防双实现漂移。
- **时序契约**：拷贝发生在 boot 帧，`start_mapping_cruise` 才热重载 → **换地图后必须重新发起巡航**（stop→start）才切新一套航点。
- **降级安全**：该地图无文件 / boot 无 `map_id` / 拷贝异常 → 只 WARN，沿用现有活动文件；置空任一参数即关闭本机制（手工维护模式，`sil_waypoints.example.yaml` 模板仍可用）。

### 15.11 常驻待命与自动接入（V0.3.9）

车端 SIL 改为**常驻待命**：起栈即待命，**不做超时等待**，随时接收仿真端下发的场景；接通链路后自动进会话、自动巡航、自动验收，无需按仿真节奏重跑脚本。

| 环节 | 行为 |
|------|------|
| 场景发现（桥接） | 启动/巡检用 `round_max_age_s`（900s，本地/UTC 双时区取年轻者）跳过超龄旧轮且**不退回正则回放历史**；无当轮时打 `SIL 待命：车端已就绪…未订阅（等待新场景）`，新场景出现自动实名订阅并打 `SIL 订阅收敛`/`SIL 会话开始` |
| 自动巡航（桥接） | boot 帧触发 `auto_start_cruise`：延迟 `auto_start_delay_s` 调 `/auto_mission/start_mapping_cruise`，失败每 `auto_start_retry_interval_s` 重试至 `auto_start_retries` 次；换新 sim_id 重新排队；stop 帧取消待办；成功打 `SIL 自动巡航：调用 … 成功（sim_id=…，第 N 次尝试）`，耗尽只 WARN 并给出人工 `ros2 service call` 命令（链路保持在线） |
| 编排脚本（`hunter_sil_up.sh`） | 默认**不等 ⓪ 当轮主题、不等 ② 会话超时**；起栈后主循环监听新 `SIL 会话开始：sim_id=` 自动执行 ③~⑦（先等桥接自动巡航成功锚点避免双发，未成功再由脚本兜底调用）；**V0.5.3 心跳按会话态分支**：运行态每 30s 打 `⏳ SIL 运行中：已接入 sim_id=…` 并只回贴当轮 `SIL 链路：sim_id=` 行，待命态每 30s 回显 `SIL 待命`/`SIL 链路：无会话`（仅当轮锚点/近期窗口，不贴旧轮旧行）；旧轮警示只在首次会话前报一次；`wait` 返回后做终判。显式等轮才加 `--wait-round`（`--no-wait-round` 兼容；`--allow-stale-round` 仅显式等轮模式应急放行） |
| 可观测 / 平台对接 | 待命心跳 `SIL 待命：车端已就绪（不设超时等待）…`；`report_health` 的 sil_link 追加 `standby` / `visible_rounds` / `auto_start_cruise` / `arm_target_sim` / `cruise_started_sim`；数据通道与实车一致（`hunter.<vid>.telemetry/event/health` 契约不变） |
| 可选录包 | `ros2 launch hunter_bringup hunter_sil.launch.py record_bag:=true`：rosbag2 录制 `/cmd_vel /chassis/state /Odometry /perception/fused_objects /planning/behavior_state`，输出 `HUNTER_SIL_BAG_DIR/sil_<时间戳>`（默认 `/tmp/hunter_sil_bags`），供回归回放与取证 |

> **ROS2 环境下 SIL/VIL 的推荐架构（与实车同栈、只换输入源）**：① **被测栈不变**：感知/融合/决策/调度与实车同一套代码与参数，输入源做成适配层（实车驱动 / SIL Kafka 桥 / rosbag2 回放注入同一批话题），任何模式都不新增 ROS 接口；② **统一时钟（V0.4.0 起）**：仿真端发 `/clock` 且信封带 `sim_ts/step_id`，sil_bridge `use_sim_time=true` 时 stamp 用信封 sim_ts（无 sim_ts 回退墙钟）；栈节点定时器仍走墙钟，严禁无 `/clock` 时置 rclpy 全局 use_sim_time（§15.7）；③ **QoS 契约**：状态/控制类（`/chassis/state`、`/estop`、`/cmd_vel`）RELIABLE，传感器流 BEST_EFFORT KEEP_LAST；④ **门控链与自检**：保持 §15.6 启动门控链与 `SIL 数据｜` 明细/闸门（⑥/⑦），生命签名（心跳/待命）与数据面解耦（看门狗线程打心跳）；⑤ **多轮热切换与常驻**：每轮新 `sim_id` 线程隔离发现、只由消费线程切订阅、常驻待命不设超时；⑥ **回归与取证**：`record_bag:=true` 录关键话题做 rosbag2 回放/launch_testing 冒烟；VIL 用真实相机/LiDAR（或回放数据）注入同一栈做感知回归，HIL 可选挂底盘；⑦ **安全红线**：实车与 SIL 严格互斥（单发布者）、断流不伪造零速点云、退出必补零速帧。

### 15.12 VIL 虚拟约束链路（V0.4.0）

**链路**：仿真端场景事件/虚拟冲突区 → `carla.{sim_id}.vil_constraint`（10Hz latest-wins，带 sim_ts/step_id/calib_version/ttl_ms）→ **vil_guard_agent**（准入+守卫）→ `/safety/virtual_constraint`（String JSON）→ **safety_guard**（唯一仲裁点）→ `/safety/state` 与 telemetry `safety` 段 → 平台 vil-forwarder 回灌仿真端孪生体。**只产生约束，不产生指令**。

| 环节 | 关键语义 |
|------|---------|
| vil_guard 准入 | vehicle_id 匹配 + 会话 boot 绑定（信令复用 `edge_sensor` 的 boot/stop，只读不碰传感器）+ `sim_id_filter` 可显式指定实例 + seq 去重 latest-wins + ttl 过期自动失效；异车/异实例/未绑定约束静默丢弃但计数 |
| vil_guard 发布 | `/safety/virtual_constraint` **reliable + KEEP_LAST(1)**（约束丢帧 = 误判解除，不得 BEST_EFFORT）；ttl 过期/会话 stop/进程退出 → 发一次空约束 `{"active": false}`（fail-open） |
| safety_guard 仲裁 | 虚拟限速与既有 `max_linear_vel` 取 min（再封顶 `virtual_speed_limit_max`）；危险区按车到区边缘距离复用 `stop_dist/slow_dist` 滞环分级 `VIRTUAL_SLOWDOWN/VIRTUAL_STOP`；优先级 **ESTOP > 碰撞闸 > 虚拟约束 > 地图围栏**；**虚拟输入只走既有限速/零速平滑路径，严禁直接输出急动指令** |
| 失效语义 | 约束超时（`virtual_constraint_timeout` 默认 1.0s）/TTL 过期 → **fail-open**（虚拟限制解除，回到既有安全闸）并记 WARN——这是设计语义不是缺陷 |
| 坐标换算 | zone 为 CARLA 左手系（frame="carla"），换算到 map 系按 Y 取反 + 站点原点偏置（`virtual_zone_origin_x/y`，默认原点重合） |
| telemetry 回灌 | data_agent 订阅 `/safety/state`（2Hz `STATE\|detail`）与 `/safety/virtual_constraint`，随 `hunter.<vid>.telemetry` 上报可选 `safety` 段 `{state, virtual_constraint_active, estop, intervention, source_timestamp}`；**未收到 `/safety/state` 整段省略** |

**safety_guard 新参数（V0.1.19）**：`enable_virtual_constraint=false`（总开关）、`virtual_constraint_topic="/safety/virtual_constraint"`、`virtual_constraint_timeout=1.0`、`virtual_speed_limit_max=0.5`、`virtual_zone_origin_x/y=0.0`（≤0 的 timeout/limit 自动回默认并 WARN）。

**默认双开关，存量行为零变化**：车端 `enable_virtual_constraint=false` + 仿真端 `VIL_CONSTRAINT_ENABLED=false`，两者都显式开启才有虚拟约束链路；**实车模式未经评估严禁开启**。vil_guard 部署形态与 sil-bridge 相同（`scripts/vil-guard.service`，仅联调启用）；broker ACL 需给 vil_guard 主体对 `carla.*.vil_constraint` / `carla.*.edge_sensor`（信令）READ/DESCRIBE 与 GROUP `carla-vil-guard-*` READ/DESCRIBE。部署步骤与验收口径见 `Deployment_Guide.md`，现场读法与排障见 `User_Manual.md`。

---

*HunterEdge 开发指南 · 文档版本 V2.12 · 编制依据《自动驾驶车辆系统详细设计文档 V2.0》，并含 V0.0.67~V0.1.10 现场实测修正（**V0.1.10：投递证实改 `on_delivery` 包装 + rclpy 空数组参数容错 + 服务停止语义**——本库 confluent-kafka 2.16.0 **无 `dr_cb` 回调 kwarg**（本机同版本实测四种写法：构造 kwarg／conf 键／属性赋值全失败，`error_cb`/`stats_cb`/`throttle_cb`/`logger` 可用，仅 `produce(on_delivery=)` 可用）→ `_ProducerWithDeliveryReport` 包装类；rclpy 下 `extra_allowed_types: []` 落成"未初始化" → `_param_string_list()` 容错；unit 加 `KillSignal=SIGINT`+`TimeoutStopSec=20` 消除停止超时被 SIGKILL。附 11 项回归断言（含真实 API 冒烟），详见 §13.10 与 release.md V0.1.10；**V0.1.09：三处阻塞修复（`dr_cb` 传参 / rclpy 日志参数 / 消费者配置噪声）**——`dr_cb` 不是 librdkafka 配置项（必须 `Producer(conf, dr_cb=cb)`），旧写法致 `command_agent`/`ota_agent` 启动即崩 `_INVALID_ARG`；`command_agent` 17 处 `get_logger().X("...%s", args)` 属 printf 风格（本 rclpy 版本只收单 message）致 `TypeError`，且把真因盖在错误处理里；消费者 conf 混入生产者键致 CONFWARN；`websocket-client` 缺失的每 5s ERROR 改一次性提示并补进部署依赖。附 `dr_cb`/配置回归测试 14 项断言（§13.10、release.md V0.1.09）；**V0.1.08：systemd 可执行路径修复（隔离安装布局）**——`ota-agent`/`remote-agent` 的 unit 旧按 `--merge-install` 拼路径 → 实机 `status=127 No such file or directory` 且每 10s 重启；改为「隔离安装 → 合并安装 → 源码树」三候选探测，并新增"抽取 unit 内层 bash 跑 `bash -n`"自检（6 处全 PASS）。**排障口径：127 先看路径，不看业务**（§13.10、release.md V0.1.08）；**V0.1.07：车端 Agent「启动崩溃」修复 + 契约等级/字段/风暴对齐**——`command_agent` 四个订阅回调缺失致启动即崩（**自 V0.1.05 起从未成功运行**）、`ota_agent.main()` 漏 `args = parser.parse_args()` 致恒 `activating` 重启循环、事件等级 `over_speed`/`communication_loss` 校正为 `critical`、事件风暴与 `ros2 bag record` 泛滥加 `event_min_interval`（10s）抑制、`ota_status`/遥控事件/遥控帧三处契约字段对齐；新增 AST/ruff/降级冒烟三重防复发，详见 §13.10 与 release.md V0.1.07；**V0.1.06：上电自启链路 + Kafka 消息体契约对齐**——新增 `hunter_can_up.sh`/`hunter_edge_up.sh`/`hunter_edge.launch.py` 与 `hunter-can`/`hunter-edge` 两个 systemd 单元，实现“上电 → 底盘 CAN（抓帧验证）→ 整栈启动 → 自动驾驶准备状态 → 运营端上报 → 平台指令进入模式并回执”的全自动链路；`data_agent` 上行 telemetry/health/event 与 `command_agent` 上下行**逐字段对齐** HunterCore `contracts/kafka/schemas/*.schema.json`（旧版平铺字段被平台判非法 → DLQ，是运营端 0 行的直接原因）；详见 §7.8 / §7.9 / §13.10 与 release.md V0.1.06；V0.0.93：方案A 定位架构重构；V0.0.94：“原地不动”残余故障链修复；V0.0.95：“无法绕开障碍物”分层修复；V0.0.96：“行驶一小段立即停下”修复；V0.0.97：阿克曼绕障几何死锁 + 过期 goal 修复；V0.0.98：safety_guard 轨迹扫掠弧碰撞闸、MPPI 4.0s 预测时域与 critic 重标定、auto_mission 取消静置门控、/scan 链降载；V0.0.99：阿克曼几何参数一致性修正（轴距 0.65→0.46、调试 launch 与生产同步）；**V0.1.00：`auto_mission` 任务层「自愈四件套」——逐航点失败隔离与自动轮转（单点超时不再锁存整条任务）、车身四周/脚底假障碍自动诊断（局部代价地图 × 激光 × 相机）、航点可达性按静态地图可通行连通域判定、FAULT 由永久锁存改自愈态（接管后切回 AUTO 即自动复驶）；新增 23 个参数，`nav2_params.yaml` `local_costmap.always_send_full_costmap: true`；不新增任何话题/消息/服务；重编 `auto_mission hunter_bringup`）；**V0.1.01：health_monitor「相机崩溃/重启风暴」误报修复——频率看门狗将 15Hz 标称帧率在系统过载下的正常抖动误判为进程崩溃（`checkNodes` 不 respawn），`camera_min_rate` 10→5Hz + `checkNodes` 措辞去误导（“疑似崩溃/重启”→“频率异常/恢复”，逻辑与对外语义不变），仅重编 `hunter_monitor`）；**V0.1.02：按《HUNTER SE 低速自动驾驶避障解决方案》逐条对表落地——审计确认避障主链（扫掠弧闸/REEDS_SHEPP/MPPI 4.0s/自愈四件套/BT/五级预检）已全部在位，本轮只补 5 处量化参数：全局 `inflation_radius 0.55` + 全局 `update_frequency 1.0` + 局部 `6m×6m @5Hz`（局部图算力 ≈1/5.6）、`lidar_perception` 新增可配 `ground_max_slope 5.0°` 与 `outlier_mean_k 50`、`cluster_tolerance 0.15`、`sensor_fusion.vision_conf_min 0.50`、`safety_guard.max_linear_vel` 默认 `0.5`；6 项有意保留偏差写明理由（§10.10 与 Deployment_Guide §5.5.2）、避障 10 项验收见 Deployment_Guide §5.7；重编 `hunter_safety hunter_bringup lidar_perception`）；**V0.1.03：修复「自主导航刚起步即停下」——NDT 重定位 `alignOnce` 跟踪/置信度彻底解耦，位姿刷新只由跳变闸门 `step_ok` 决定、`fitness_hard_ceiling` 不再冻结位姿（仅调节置信度），`fitness_max 2.5→3.5`、`fitness_hard_ceiling 3.0→5.0`，仅重编 `hunter_relocalization`）；**V0.1.04：车端 Kafka 安全认证配置落地**——Broker `120.202.73.105:9093`（`SASL_SSL + SCRAM-SHA-512`），统一配置到 data_agent/remote_agent/ota_agent 三个模块（该版凭据仍写在 YAML，**V0.1.05 已改为接入包单一可信源**）；**V0.1.05：HunterCore 车端接入全链打通**——以平台下发的接入包为唯一可信源（`/etc/hunter/kafka/kafka.properties` + CA/客户端证书，SASL_SSL 上叠加 **mTLS**、主机名校验 `https`），补齐 8 Topic 契约中此前沿未打通的四条断链：`health`(1Hz)、`command`/`command_result`（**新增 `command_agent` 包**，白名单/TTL/幂等/超时/confirm 五道护栏）、`remote_control`（`remote_agent` 改为 Kafka 消费驱动，并修复“遥控超时后永不交还 AUTO”缺陷）；`acks` 按 Topic 分档（telemetry/health=1，event/command_result/ota_status=all）、SQLite 加 `topic` 列做三类消息统一断点续传（**投递证实才删行**）、消费端**手动提交 offset**、OTA 按 `task_id` **幂等**；四份 `*_params.yaml` **凭据出仓**；新增 `hunter_kafka` 公共库 + `hunter-kafka-check` 六层自检 CLI + `hunter_core_setup.sh` 一键部署（见 §7.7 / §11.3 / §13.9 与 Deployment_Guide §5.6）；重编 `hunter_msgs hunter_kafka command_agent data_agent ota_agent remote_agent hunter_bringup`）*

