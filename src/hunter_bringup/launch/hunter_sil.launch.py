r"""hunter_sil.launch.py — HunterEdge 真 SIL 模式整栈启动（V0.1.38）。

与 hunter_edge.launch.py（实车生产）的关系
------------------------------------------
**被测软件完全相同，只换输入来源**：SIL 模式下不启动任何真实硬件驱动与 LIO 定位，
改由 sil_bridge_agent 把 CARLA 仿真传感器经 Kafka 注入到**同一批 ROS 话题**，
全栈（感知 → 融合 → 决策 → auto_mission）照常运行，产出的 /cmd_vel 再经桥接回传仿真。

V0.1.39：车端常驻待命——本 launch 起栈即等仿真端下发场景（不设超时等待）：
sil_bridge 用 round_max_age_s 跳过超龄旧轮、新场景出现后自动实名接入；
会话 boot 后由桥接 auto_start_cruise 自动调 start_mapping_cruise，无需人工卡时机。
可选录包：`record_bag:=true` 用 rosbag2 录制关键话题（供回放回归 / 取证）。

    CARLA → HunterSim EdgeLinkRuntime → Kafka carla.{sim_id}.edge_sensor
      → sil_bridge_agent → /lidar_points /camera/camera/... /imu/data
                           /chassis/state /localization/odom /Odometry + TF
      → lidar/vision/fusion → decision_making → auto_mission(mapping cruise)
      → /cmd_vel → sil_bridge_agent → Kafka carla.{sim_id}.edge_control
      → HunterSim control_driver hook → 仿真自车

不启动的节点（逐项理由）
------------------------
* rslidar_sdk / realsense2_camera / ch10x_driver：真实传感器驱动。sil_bridge 独占
  它们的输出话题，同时启动会形成**双发布者**（点云/图像互相覆盖，感知结果不可信）。
* hunter_base（CAN 底盘）：SIL 无 CAN 硬件；/chassis/state 由 sil_bridge 用仿真真值
  发布，/cmd_vel 由桥接回传仿真而非下发底盘。
* localization.launch.py（fast_lio2 + EKF）：SIL 用**仿真真值定位**替代 LIO，
  排除定位误差这一变量（评估裁决的是全栈决策/控制表现，不是 LIO 精度）。
  odom→base_link TF 原由 EKF publish_tf=true 发布，现由 sil_bridge 接管。
* hunter_autonomous_nav.launch.py：其 mapping 分支会带起 fast_lio2_param_injector
  与 pcd_to_map（都依赖 fast_lio2 写 PCD），nav 分支还会起 Nav2 + NDT 重定位。
  SIL 两者都不需要，故本文件**直接编排 auto_mission_node(mapping)**，
  并自带 pointcloud_to_laserscan（原只在 nav 分支里）。
* hunter_relocalization（NDT，map→odom）：SIL 真值世界系即 map 系，由 sil_bridge
  发 map→odom 恒等 TF。**已核实 mapping cruise 不依赖 /relocalization/pose**：
  startCruiseCallback 只校验 mapping 模式 / 非急停 / 航点热重载 / /Odometry 新鲜；
  isLocalizationValid()（要求 NDT 收敛）仅在 nav 模式状态机里调用。
* safety_guard：mapping 模式下实车栈本就不启动它，auto_mission cruise 是 /cmd_vel
  的**唯一所有者**（见 hunter_autonomous_nav.launch.py 注释）。SIL 保持一致，
  避免双发布者；障碍制动由 auto_mission 自身的 stop/warn_obstacle_dist 阈值负责。
* rviz2：车端无头运行纪律（V0.1.30 防复发加固①），SIL 同样严禁默认起 GUI。

巡航启动门控链（**排查「车不动」按此顺序查**）
----------------------------------------------
1. decision_making 必须输出 AUTO：其仲裁为 ESTOP > REMOTE > AUTO，而
   `estop_ || chassis_fault || chassis_stale → ESTOP`。故 **/chassis/state 必须新鲜**
   —— 它由 sil_bridge 从 `ego_state` 流发布，**ego_state 是必需流**，缺它整条巡航
   被 ESTOP 闸死。同时 fault_code=0 / vehicle_state=NORMAL（桥接已保证）。
2. auto_mission mapping：`pause = (behavior.mode != "AUTO") || health==CRITICAL`。
   故默认**不启动 health_monitor**：SIL 无 CAN，它会持续报 CRITICAL → 巡航永久暂停。
3. `/Odometry` 新鲜（cruise_odom_timeout_）：sil_bridge 用仿真真值发布。
4. `/perception/fused_objects` 新鲜（isPerceptionAlive）：感知子栈必须启动。
5. 航点非空：startCruiseCallback 会热重载 params_file 里的 waypoints。
   **SIL 航点必须是 CARLA 场景坐标**（Town 地图与实车地图不匹配，这正是选
   mapping cruise 而非 nav 的原因）；用 auto_params_file 指向 SIL 专用 YAML。

时钟纪律（V0.5.0 起双档）
------------------------
`sil_clock_source`（默认 `wall`，可选 `sim`）统一控制整栈时钟轴：

* `wall`（默认）：**固定墙钟** —— 链路无 /clock 发布者，本文件给全部节点（含
  cloud_to_scan / auto_mission 与各子 launch）注入 `use_sim_time:=false`；
  sil_bridge 用**墙钟**打 stamp（CARLA 仿真经过秒不是 Unix epoch，当 stamp 会被
  TF/消息滤波器判为远古消息全量丢弃）。
* `sim`（V0.5.0 E-A）：sil_bridge 从上行信封 sim_ts 中继发布 `/clock`
  （rosgraph_msgs/Clock，best-effort 20Hz，信封停滞超 watchdog_ms 停发、单调不
  倒退），本文件统一给全部节点注入 `use_sim_time:=true`。⚠ 选了 `sim` 但 /clock
  未起（仿真端未上行）时，所有节点定时器会停摆（整栈静默不动且无报错），
  排查先 `ros2 topic hz /clock`。

用法
----
    # Jetson 上（先 source ROS2 与工作空间；凭据取 /etc/hunter/kafka）
    ros2 launch hunter_bringup hunter_sil.launch.py
    # auto_params_file 默认即 /etc/hunter/sil_waypoints.yaml（与 sil_bridge 的
    # waypoints_active_file 默认一致：部署 /etc/hunter/sil_waypoints.d/ 后，
    # boot 时按仿真地图自动装载，无需手工指定）

    # 仿真时钟档（V0.5.0 E-A）：整栈 use_sim_time:=true 且 sil_bridge 中继 /clock
    ros2 launch hunter_bringup hunter_sil.launch.py sil_clock_source:=sim

    # 仿真侧会话 boot 后，启动巡航（无需先验地图）
    ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger

    # 停止巡航（安全停车）
    ros2 service call /auto_mission/stop_mapping_cruise std_srvs/srv/Trigger

⚠ 实车模式严禁启用本 launch 与 sil-bridge.service（会与真实驱动/底盘抢话题）。
"""
import os
import time

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, GroupAction,
                            IncludeLaunchDescription, LogInfo, OpaqueFunction)
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def _isolated(source, *, condition=None, launch_arguments=None):
    """与 hunter_full.launch.py 同构：用 GroupAction 隔离父级 LaunchConfiguration。

    避免 use_perception 等参数被透传到不认识它们的子包。
    """
    kwargs = {}
    if condition is not None:
        kwargs['condition'] = condition
    include_kwargs = {}
    if launch_arguments is not None:
        include_kwargs['launch_arguments'] = launch_arguments.items()
    return GroupAction(
        scoped=True,
        forwarding=False,
        actions=[IncludeLaunchDescription(source, **include_kwargs)],
        **kwargs,
    )


def generate_launch_description():
    pkg_share = get_package_share_directory('hunter_bringup')
    sil_share = get_package_share_directory('sil_bridge_agent')

    use_perception = LaunchConfiguration('use_perception')
    use_data_agent = LaunchConfiguration('use_data_agent')
    use_command_agent = LaunchConfiguration('use_command_agent')
    use_health_monitor = LaunchConfiguration('use_health_monitor')

    declares = [
        DeclareLaunchArgument(
            'sil_params_file',
            default_value=os.environ.get(
                'HUNTER_SIL_CONFIG',
                os.path.join(sil_share, 'config', 'sil_bridge_params.yaml')),
            description='sil_bridge 参数 YAML（不含凭据；凭据取 /etc/hunter/kafka）'),
        DeclareLaunchArgument(
            'auto_params_file',
            default_value='/etc/hunter/sil_waypoints.yaml',
            description='auto_mission 参数 YAML（航点为 CARLA 场景坐标）；'
                        '默认与 sil_bridge waypoints_active_file 一致，'
                        'boot 时按地图从 sil_waypoints.d 自动装载'),
        DeclareLaunchArgument(
            'use_perception', default_value='true',
            description='激光/视觉感知与融合（cruise 的 isPerceptionAlive 门控依赖它）'),
        DeclareLaunchArgument(
            'use_data_agent', default_value='true',
            description='遥测/健康/事件上报（hunter.<vid>.telemetry|health|event）'),
        DeclareLaunchArgument(
            'use_command_agent', default_value='true',
            description='平台指令接入（hunter.<vid>.command → command_result）'),
        DeclareLaunchArgument(
            'use_health_monitor', default_value='false',
            description='默认关闭：SIL 无 CAN，health_monitor 会报 CRITICAL → '
                        'auto_mission mapping_paused_ 永久暂停巡航'),
        DeclareLaunchArgument(
            'record_bag', default_value='false',
            description='可选：rosbag2 录制关键话题（/cmd_vel /chassis/state /Odometry 等），'
                        '输出目录 HUNTER_SIL_BAG_DIR（默认 /tmp/hunter_sil_bags）'),
        # V0.5.0 E-A：整栈时钟轴唯一旋钮（开启时本文件统一注入 use_sim_time:=true）
        DeclareLaunchArgument(
            'sil_clock_source', default_value='wall', choices=['wall', 'sim'],
            description='时钟源档位：wall=固定墙钟（默认，无 /clock）；'
                        'sim=sil_bridge 从信封 sim_ts 中继 /clock 且整栈 use_sim_time:=true'),
    ]

    def local_src(*parts):
        return PythonLaunchDescriptionSource(os.path.join(pkg_share, 'launch', *parts))

    def pkg_src(pkg, *parts):
        return PythonLaunchDescriptionSource(
            os.path.join(get_package_share_directory(pkg), *parts))

    def _launch_stack(context, *args, **kwargs):
        """按 sil_clock_source 构建并返回整栈节点（V0.5.0 E-A）。

        与 sil_bridge 同一理由：GroupAction(scoped=True, forwarding=False) 建立空
        作用域后才对 launch_arguments 里的 LaunchConfiguration 求值，父作用域不可读
        → 故在 execute 阶段读声明值，再以**字面量**（布尔 / 'true'|'false' 串）传给
        各节点与子 launch。
        """
        raw = str(context.launch_configurations.get('sil_clock_source', 'wall'))
        source = raw.strip().lower()
        if source not in ('wall', 'sim'):
            source = 'wall'
        sim_time = source == 'sim'
        sim_time_str = 'true' if sim_time else 'false'
        sim_time_args = {'use_sim_time': sim_time_str}

        # ---- 1. URDF 静态 TF（base_link → rslidar/camera_color_optical_frame/imu）----
        # 必须保留：pointcloud_to_laserscan 的 target_frame=base_link 与感知的外参换算
        # 全靠它；缺它则 /scan 全丢帧。动态 TF（odom→base_link、map→odom）由 sil_bridge 发。
        description = _isolated(local_src('description.launch.py'),
                                launch_arguments=sim_time_args)

        # ---- 2. SIL 桥接（替代传感器驱动 + CAN + LIO/EKF + 全局定位）----
        # 与 hunter_full.launch.py §6b 同一坑：GroupAction(scoped=True, forwarding=False)
        # 建立空作用域后才对 launch_arguments 里的 LaunchConfiguration 求值，父作用域
        # 的 sil_params_file 已被清空 → "launch configuration does not exist"。
        # 故用 OpaqueFunction 在 execute 阶段（Declare 已完成）读父作用域的值，
        # 再以字面量传入 _isolated，保留作用域隔离语义。
        params_file = context.launch_configurations.get(
            'sil_params_file',
            os.path.join(sil_share, 'config', 'sil_bridge_params.yaml'))
        sil_bridge = _isolated(
            pkg_src('sil_bridge_agent', 'launch', 'sil_bridge.launch.py'),
            launch_arguments={
                'params_file': params_file,
                # V0.5.0 E-A：经 HUNTER_SIL_CLOCK_SOURCE 覆盖 sil_clock_source
                'clock_source': source,
            })

        # ---- 3. 点云 → 激光扫描（原只在 hunter_autonomous_nav 的 nav 分支）----
        # 参数与 nav 分支同源（range_min 0.70 / 1° 束 / transform_tolerance 0.3），
        # 保证 SIL 与实车的 /scan 几何一致，评估结论才可迁移。
        cloud_to_scan = Node(
            package='pointcloud_to_laserscan',
            executable='pointcloud_to_laserscan_node',
            name='pointcloud_to_laserscan',
            output='screen',
            remappings=[('cloud_in', '/lidar_points'), ('scan', '/scan')],
            parameters=[{
                'target_frame': 'base_link',
                'transform_tolerance': 0.3,
                'min_height': -0.2,
                'max_height': 0.8,
                'angle_min': -3.14159,
                'angle_max': 3.14159,
                'angle_increment': 0.017453293,
                'scan_time': 0.1,
                'range_min': 0.70,
                'range_max': 50.0,
                'use_inf': True,
                # V0.5.0 E-A：跟随 sil_clock_source（见模块 docstring「时钟纪律」）
                'use_sim_time': sim_time,
            }],
        )

        # ---- 4. 感知 + 融合（被测对象，与实车完全同一套参数）----
        perception = _isolated(local_src('perception.launch.py'),
                               condition=IfCondition(use_perception),
                               launch_arguments=sim_time_args)

        # ---- 5. 决策仲裁（输出 AUTO 是 cruise 的前置门控）----
        # V0.2.13：SIL 专用口径。实车 /chassis/state 是 100Hz CAN 反馈，100ms 断流制动语义
        #   成立；但 SIL 下它由 sil_bridge 从 Kafka ego_state 流发布（限频 20Hz，实测到车
        #   周期 135ms 级，叠加消费停顿可达 500ms+），沿用 0.1s 会让仲裁在 ESTOP↔AUTO 间
        #   每秒横跳 7~10 次（2026-12-07 现场 28s 内约 200 次）。
        # V0.2.18：0.5s 仍然不够。2026-12-08 实测 `ros2 topic hz /chassis/state`：
        #   average 5.4~8.4Hz、min 51ms、**max 2.371s**；decision_making 日志是严格 10s 周期
        #   （AUTO 保持 7.8s → ESTOP 2.3s → AUTO…），ESTOP 段宽度与 hz 的 max 完全一致。
        #   0.5s < 2.371s ⇒ 每轮必进 ESTOP，auto_mission 的 mapping_paused_ 被打成 132 次，
        #   表现就是「/cmd_vel 20Hz 但全零、位移 0.03m、评估零速」。故放宽到 4.0s（≈1.7×
        #   实测 max）；进 ESTOP 仍是当拍生效，只放宽「底盘多久没反馈才算断」这一条线。
        #   实车路径不经本文件，100ms CAN 制动语义不受影响。
        #   mode_confirm_ticks 保持 5 拍（500ms）——离开 ESTOP 需连续一致。
        #   两个值都以字面量传入（经 _isolated 传 LaunchConfiguration 会在空作用域报错）。
        decision_making = _isolated(
            pkg_src('decision_making', 'launch', 'decision_making.launch.py'),
            launch_arguments={
                'chassis_timeout': '4.0',
                'mode_confirm_ticks': '5',
                'use_sim_time': sim_time_str,
            })

        # ---- 6. auto_mission（mapping cruise，/cmd_vel 唯一所有者）----
        # 参数与 hunter_autonomous_nav.launch.py 的 _mapping_nodes 逐项对齐，
        # 只去掉 fast_lio2_param_injector / pcd_to_map / waypoint_recorder（依赖 LIO 写盘）。
        auto_mission = Node(
            package='auto_mission',
            executable='auto_mission_node',
            name='auto_mission_node',
            output='screen',
            parameters=[
                LaunchConfiguration('auto_params_file'),
                {'mission_mode': 'mapping'},
                # start_mapping_cruise 服务触发时从此文件热重载航点
                {'params_file': LaunchConfiguration('auto_params_file')},
                {'enable_mapping_remote_bridge': True},
                {'remote_cmd_topic': '/remote/command'},
                {'mapping_remote_timeout': 2.0},
                {'mapping_wheelbase': 0.46},
                {'mapping_remote_max_vel': 2.0},
                # V0.2.13：未启动巡航时也按 5Hz 发零速 /cmd_vel，让仿真端
                #   EDGE_LINK_FIRST_CONTROL_TIMEOUT_S（默认 30s）不再依赖「人工及时调服务」；
                #   实车该参数默认 0.0（不发），本行仅 SIL 生效。
                {'mapping_idle_cmd_hz': 5.0},
                # V0.2.18：/Odometry 与 /chassis/state 同源（sil_bridge 同一回调里一起发布），
                #   同样会撞上那 2.3s 空洞（实测 max 2.371s）。实车默认 1.0s 会让巡航每轮都判
                #   「FAST-LIO2 /Odometry 超时」停车，故与 chassis_timeout 同口径放宽。
                {'cruise_odom_timeout': 4.0},
                # 同理：/perception/fused_objects 走同一条 Kafka 链路，默认 2.0s 也偏紧。
                {'perception_timeout': 4.0},
                # V0.5.0 E-A：跟随 sil_clock_source（见模块 docstring「时钟纪律」）
                {'use_sim_time': sim_time},
            ],
        )

        # ---- 7. 平台互联 Agent（车端→平台契约不变）----
        data_agent = _isolated(pkg_src('data_agent', 'launch', 'data_agent.launch.py'),
                               condition=IfCondition(use_data_agent),
                               launch_arguments=sim_time_args)
        command_agent = _isolated(
            pkg_src('command_agent', 'launch', 'command_agent.launch.py'),
            condition=IfCondition(use_command_agent),
            launch_arguments=sim_time_args)

        # ---- 8. health_monitor（默认关闭，见 use_health_monitor 说明）----
        health_monitor = _isolated(
            pkg_src('health_monitor', 'launch', 'health_monitor.launch.py'),
            condition=IfCondition(use_health_monitor),
            launch_arguments=sim_time_args)

        stack = [description, sil_bridge, cloud_to_scan, perception,
                 decision_making, auto_mission, data_agent,
                 command_agent, health_monitor]
        if sim_time:
            stack.append(LogInfo(msg=(
                '[时钟纪律] sil_clock_source=sim：/clock 由 sil_bridge_agent 从上行信封 '
                'sim_ts 中继（best-effort 20Hz，信封停滞超 watchdog_ms 停发、单调不倒退）；'
                '整栈节点已注入 use_sim_time:=true。若 /clock 未起整栈定时器会静默停摆，'
                '排查先 ros2 topic hz /clock。')))
        return stack

    stack = OpaqueFunction(function=_launch_stack)

    def _optional_rosbag(context, *args, **kwargs):
        enabled = str(context.launch_configurations.get('record_bag', 'false')).strip().lower()
        if enabled not in ('1', 'true', 'yes', 'on'):
            return []
        bag_root = os.environ.get('HUNTER_SIL_BAG_DIR', '/tmp/hunter_sil_bags')
        bag_dir = os.path.join(bag_root, 'sil_' + time.strftime('%Y%m%d_%H%M%S'))
        return [ExecuteProcess(
            cmd=['ros2', 'bag', 'record', '-o', bag_dir,
                 '/cmd_vel', '/chassis/state', '/Odometry',
                 '/perception/fused_objects', '/planning/behavior_state'],
            output='screen',
        )]

    rosbag_record = OpaqueFunction(function=_optional_rosbag)

    banner = LogInfo(msg=(
        '\n'
        '════════════ HunterEdge 真 SIL 模式（被测全栈 = 实车同一套） ════════════\n'
        '  · 输入：sil_bridge_agent ← Kafka carla.{sim_id}.edge_sensor（CARLA 传感器）\n'
        '  · 定位：仿真真值（/localization/odom + /Odometry + odom/map TF），不启 LIO/EKF\n'
        '  · 输出：/cmd_vel → Kafka carla.{sim_id}.edge_control → 仿真自车\n'
        '  · 常驻待命：随时接收下发场景，不设超时等待；会话 boot 后自动巡航\n'
        '  · 不启动：传感器驱动 / CAN / fast_lio2 / EKF / NDT / Nav2 / safety_guard / rviz2\n'
        '  启动巡航：ros2 service call /auto_mission/start_mapping_cruise std_srvs/srv/Trigger\n'
        '  车不动排查：/chassis/state 新鲜? → behavior.mode=AUTO? → /Odometry 新鲜?\n'
        '              → /perception/fused_objects 新鲜? → 航点非空(CARLA 坐标)?\n'
        '══════════════════════════════════════════════════════════════════════'
    ))

    return LaunchDescription(declares + [
        banner,
        stack,
        rosbag_record,
    ])
