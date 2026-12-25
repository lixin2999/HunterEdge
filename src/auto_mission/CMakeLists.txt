cmake_minimum_required(VERSION 3.8)
project(auto_mission)

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

# ---- 依赖包 ----
find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_action REQUIRED)
find_package(rclcpp_components REQUIRED)
find_package(std_msgs REQUIRED)
find_package(geometry_msgs REQUIRED)
find_package(nav_msgs REQUIRED)
find_package(sensor_msgs REQUIRED)
find_package(std_srvs REQUIRED)
find_package(nav2_msgs REQUIRED)
find_package(lifecycle_msgs REQUIRED)
find_package(hunter_msgs REQUIRED)
find_package(tf2 REQUIRED)
find_package(tf2_ros REQUIRED)
find_package(tf2_geometry_msgs REQUIRED)

set(DEPS
  rclcpp
  rclcpp_action
  rclcpp_components
  std_msgs
  geometry_msgs
  nav_msgs
  sensor_msgs
  std_srvs
  nav2_msgs
  lifecycle_msgs
  hunter_msgs
  tf2
  tf2_ros
  tf2_geometry_msgs
)

# ============================================================
# C++ 可执行文件：auto_mission_node
# ============================================================
add_executable(auto_mission_node
  src/auto_mission_node.cpp
  src/main.cpp
)
target_include_directories(auto_mission_node PRIVATE include)
target_compile_features(auto_mission_node PUBLIC cxx_std_17)
ament_target_dependencies(auto_mission_node ${DEPS})

install(TARGETS auto_mission_node
  DESTINATION lib/${PROJECT_NAME}
)

# ============================================================
# Python 工具节点：waypoint_recorder / pcd_to_map / fast_lio2_param_injector
#
# 安装为 lib/<pkg>/<name>（无 .py 后缀），
# 使 ros2 run auto_mission waypoint_recorder 等命令可用。
# ============================================================
install(PROGRAMS
  scripts/waypoint_recorder.py
  RENAME waypoint_recorder
  DESTINATION lib/${PROJECT_NAME}
)

install(PROGRAMS
  scripts/pcd_to_map.py
  RENAME pcd_to_map
  DESTINATION lib/${PROJECT_NAME}
)

install(PROGRAMS
  scripts/fast_lio2_param_injector.py
  RENAME fast_lio2_param_injector
  DESTINATION lib/${PROJECT_NAME}
)

# ============================================================
# 资源目录
# ============================================================
# V0.5.7：launch 目录从未纳入仓库跟踪（auto_mission 无自带 launch，启动编排在 hunter_bringup/launch），
# 无条件下 install(DIRECTORY launch ...) 会在 colcon build --symlink-install 的 install 阶段报
# "ament_cmake_symlink_install_directory() can't find .../auto_mission/launch" 失败。
# 改为 config 必装 + launch 仅在本地存在时安装（兼容现场自建未跟踪 launch）。
install(DIRECTORY config
  DESTINATION share/${PROJECT_NAME}
)
if(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/launch)
  install(DIRECTORY launch
    DESTINATION share/${PROJECT_NAME}
  )
endif()
install(DIRECTORY include/
  DESTINATION include
)

if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  ament_lint_auto_find_test_dependencies()
endif()

ament_package()
