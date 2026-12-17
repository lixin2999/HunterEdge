"""模式仲裁决策节点启动文件（文档 13.5）。

V0.2.13：三个超时/去抖参数开放为 launch 参数（默认值与 decision_making_params.yaml
一致），供 SIL 等「/chassis/state 不是 100Hz CAN 反馈」的链路覆盖，避免为迁就仿真
而改掉实车基线。数值参数用 ParameterValue 显式指明类型——直接传 LaunchConfiguration
字符串会被 ROS 判为参数类型不符。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    pkg_share = get_package_share_directory('decision_making')
    params_file = os.path.join(pkg_share, 'config', 'decision_making_params.yaml')

    declares = [
        DeclareLaunchArgument('chassis_timeout', default_value='0.1',
                              description='底盘状态断流判 ESTOP 的阈值（秒）；SIL 建议 0.5'),
        DeclareLaunchArgument('remote_timeout', default_value='2.0',
                              description='远程指令失效判定（秒）'),
        DeclareLaunchArgument('mode_confirm_ticks', default_value='3',
                              description='退出紧急模式需连续一致的仲裁拍数（10Hz）；0=关闭去抖'),
        # V0.5.0 E-A：由 hunter_sil.launch.py 按 sil_clock_source 注入
        DeclareLaunchArgument('use_sim_time', default_value='false',
                              description='使用 /clock 仿真时钟'),
    ]

    decision_making_node = Node(
        package='decision_making',
        executable='decision_making_node',
        name='decision_making',
        output='screen',
        parameters=[
            params_file,
            {
                'chassis_timeout': ParameterValue(
                    LaunchConfiguration('chassis_timeout'), value_type=float),
                'remote_timeout': ParameterValue(
                    LaunchConfiguration('remote_timeout'), value_type=float),
                'mode_confirm_ticks': ParameterValue(
                    LaunchConfiguration('mode_confirm_ticks'), value_type=int),
                'use_sim_time': ParameterValue(
                    LaunchConfiguration('use_sim_time'), value_type=bool),
            },
        ],
    )

    return LaunchDescription(declares + [decision_making_node])
