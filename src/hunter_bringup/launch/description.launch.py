"""加载 HUNTER SE URDF/Xacro 并发布静态 TF（base_link → rslidar/camera_color_optical_frame/imu）。

依据文档 7.4 坐标系定义、附录 D 传感器安装示意。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import Command, LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    pkg_share = get_package_share_directory('hunter_bringup')
    xacro_file = os.path.join(pkg_share, 'urdf', 'hunter_se.urdf.xacro')

    # robot_state_publisher：解析 xacro → robot_description，发布静态 TF
    # V0.5.0 E-A：use_sim_time 由 launch 参数注入（默认 false；SIL sim 档为 true）
    robot_state_publisher = Node(
        package='robot_state_publisher',
        executable='robot_state_publisher',
        name='robot_state_publisher',
        output='screen',
        parameters=[{
            'robot_description': Command(['xacro', ' ', xacro_file]),
            'use_sim_time': ParameterValue(
                LaunchConfiguration('use_sim_time'), value_type=bool),
        }],
    )

    return LaunchDescription([
        DeclareLaunchArgument(
            'use_sim_time', default_value='false',
            description='使用 /clock 仿真时钟'),
        robot_state_publisher,
    ])
