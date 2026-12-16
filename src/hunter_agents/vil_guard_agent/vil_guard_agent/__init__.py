"""vil_guard_agent — VIL 下行虚拟约束车端守卫（V0.1.0，HunterEdge V0.4.0）。

消费 carla.{sim_id}.vil_constraint（会话绑定 + vehicle_id 过滤 + latest-wins +
ttl fail-open），转 /safety/virtual_constraint（std_msgs/String JSON），
由 safety_guard 统一仲裁。只产生约束，不产生指令。
"""
