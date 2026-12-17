"""感知模块启动：lidar_perception + vision_perception + sensor_fusion（文档 5/6 章）。

V0.5.0 E-A：新增 use_sim_time launch 参数（默认 false），由 hunter_sil.launch.py
按 sil_clock_source 统一注入；单独启动的其他模式保持默认墙钟。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    lidar_params = os.path.join(
        get_package_share_directory('lidar_perception'),
        'config', 'lidar_perception_params.yaml')
    vision_params = os.path.join(
        get_package_share_directory('vision_perception'),
        'config', 'vision_perception_params.yaml')
    fusion_params = os.path.join(
        get_package_share_directory('sensor_fusion'),
        'config', 'sensor_fusion_params.yaml')

    use_sim_time = ParameterValue(
        LaunchConfiguration('use_sim_time'), value_type=bool)

    # 激光感知（文档 5.1）
    lidar_perception = Node(
        package='lidar_perception', executable='lidar_perception_node',
        name='lidar_perception', output='screen',
        parameters=[lidar_params, {'use_sim_time': use_sim_time}])

    # 视觉感知（文档 5.2）
    vision_perception = Node(
        package='vision_perception', executable='vision_perception_node',
        name='vision_perception', output='screen',
        parameters=[vision_params, {'use_sim_time': use_sim_time}])

    # 目标级数据融合（文档第 6 章）
    sensor_fusion = Node(
        package='sensor_fusion', executable='sensor_fusion_node',
        name='sensor_fusion', output='screen',
        parameters=[fusion_params, {'use_sim_time': use_sim_time}])

    return LaunchDescription([
        DeclareLaunchArgument(
            'use_sim_time', default_value='false',
            description='使用 /clock 仿真时钟（SIL sil_clock_source:=sim 时注入 true）'),
        lidar_perception,
        vision_perception,
        sensor_fusion,
    ])
