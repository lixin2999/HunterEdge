"""系统监控健康管理节点启动文件（文档第 15 章）。"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    pkg_share = get_package_share_directory('health_monitor')
    params_file = os.path.join(pkg_share, 'config', 'health_monitor_params.yaml')

    health_monitor_node = Node(
        package='health_monitor',
        executable='health_monitor_node',
        name='health_monitor',
        output='screen',
        parameters=[params_file, {
            # V0.5.0 E-A：默认墙钟；SIL sil_clock_source:=sim 时注入 true
            'use_sim_time': ParameterValue(
                LaunchConfiguration('use_sim_time'), value_type=bool),
        }],
    )

    return LaunchDescription([
        DeclareLaunchArgument(
            'use_sim_time', default_value='false',
            description='使用 /clock 仿真时钟'),
        health_monitor_node,
    ])
