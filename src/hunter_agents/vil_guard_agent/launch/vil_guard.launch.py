r"""vil_guard.launch.py — VIL 虚拟约束守卫启动入口（HunterEdge V0.4.0）。

与 sil_bridge.launch.py 同形态：只拉起一个独立进程（进程内自建 ROS 节点），
参数经 --config 传入 YAML，不用 ros__parameters 声明式参数。

用法::

    ros2 launch vil_guard_agent vil_guard.launch.py
    ros2 launch vil_guard_agent vil_guard.launch.py \
        params_file:=/etc/hunter/vil_guard_params.yaml

⚠ 仅 VIL 联调时启用；safety_guard 侧 enable_virtual_constraint 默认关闭，
本 Agent 输出不被消费时实车安全语义不变。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def generate_launch_description():
    pkg_share = get_package_share_directory('vil_guard_agent')
    default_params = os.path.join(pkg_share, 'config', 'vil_guard_params.yaml')

    params_file = LaunchConfiguration('params_file')
    declare_params = DeclareLaunchArgument(
        'params_file',
        default_value=os.environ.get('HUNTER_VIL_GUARD_CONFIG', default_params),
        description='VIL 守卫参数 YAML（不含任何 Kafka 凭据；凭据取 /etc/hunter/kafka）',
    )

    # executable 用 scripts/vil_guard_node（装到 lib/<pkg>/），**不用 console_scripts**：
    # --symlink-install 下入口包装会因找不到发行版元数据抛 PackageNotFoundError。
    guard = Node(
        package='vil_guard_agent',
        executable='vil_guard_node',
        name='vil_guard_agent',
        output='screen',
        arguments=['--config', params_file],
        # 与 hunter-edge 主栈同一 RMW，否则跨进程话题不可见（remote-agent V0.1.19 教训）
        additional_env={
            'RMW_IMPLEMENTATION': os.environ.get('HUNTER_RMW_IMPLEMENTATION', ''),
            'PYTHONUNBUFFERED': '1',
        },
        # SIGINT 让 Python 抛 KeyboardInterrupt → run() 的 finally 发收尾空约束 + 关节点
        sigterm_timeout='20',
        sigkill_timeout='10',
    )

    return LaunchDescription([declare_params, guard])
