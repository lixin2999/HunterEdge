"""数据采集 Agent 节点启动文件（文档第 14 章）。

现场改参不用重编：把参数文件放到 /etc/hunter/ 后用 params_file 指过去（
凭据仍只读 /etc/hunter/kafka/kafka.properties，不写进 YAML）。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    pkg_share = get_package_share_directory('data_agent')
    params_file = LaunchConfiguration('params_file')

    return LaunchDescription([
        DeclareLaunchArgument(
            'params_file',
            default_value=os.path.join(pkg_share, 'config', 'data_agent_params.yaml'),
            description='data_agent 参数文件路径',
        ),
        # V0.5.0 E-A：默认墙钟；SIL sil_clock_source:=sim 时注入 true
        DeclareLaunchArgument(
            'use_sim_time', default_value='false',
            description='使用 /clock 仿真时钟'),
        Node(
            package='data_agent',
            executable='data_agent_node',
            name='data_agent',
            output='screen',
            parameters=[params_file, {
                'use_sim_time': ParameterValue(
                    LaunchConfiguration('use_sim_time'), value_type=bool),
            }],
            # 崩溃自愈：ros2 launch 不会因子节点退出而退出，而 hunter-edge.service 的
            # Restart=on-failure 只覆盖 launch 父进程 → 旧配置下 data_agent 崩了以后
            # 服务仍是 active (running)，平台却永久 `offline`（2026-10-22 事故的另一半风险）。
            respawn=True,
            respawn_delay=2.0,
        ),
    ])
