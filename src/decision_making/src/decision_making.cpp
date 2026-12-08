// Copyright 2026 HUNTER Development Team
// 模式仲裁决策节点实现（文档 13.5：ESTOP > REMOTE > AUTO）
#include "decision_making/decision_making.hpp"

#include <algorithm>
#include <cmath>
#include <utility>

namespace decision_making
{

DecisionMaking::DecisionMaking(const rclcpp::NodeOptions & options)
: rclcpp_lifecycle::LifecycleNode("decision_making", options),
  mode_("ESTOP"),   // 初始急停，安全起见
  estop_(false),
  remote_received_(false),
  chassis_received_(false)
{
  // 参数（文档 13.5/10.5/3.1）
  declare_parameter("remote_topic", "/remote/command");
  declare_parameter("chassis_topic", "/chassis/state");
  declare_parameter("estop_topic", "/estop");
  declare_parameter("behavior_state_topic", "/planning/behavior_state");
  declare_parameter("remote_timeout", 2.0);    // V0.1.28：0.5→2.0，与 safety_guard/remote_agent 全链路对齐（Kafka 到车 ~2s/帧）
  declare_parameter("chassis_timeout", 0.1);   // 文档 10.5：CAN 丢失 100ms 制动
  // V0.2.13 模式切换去抖：退出紧急模式（如 ESTOP→AUTO）需连续一致的仲裁拍数。
  //   10Hz 下 3 拍 = 300ms。SIL 模式由 launch 传更大值（/chassis/state 由 Kafka
  //   ego_state 流驱动，实测到车周期可逼近/超过 chassis_timeout，无迟滞会横跳）。
  declare_parameter("mode_confirm_ticks", 3);
}

DecisionMaking::CallbackReturn
DecisionMaking::on_configure(const rclcpp_lifecycle::State &)
{
  remote_topic_ = get_parameter("remote_topic").as_string();
  chassis_topic_ = get_parameter("chassis_topic").as_string();
  estop_topic_ = get_parameter("estop_topic").as_string();
  behavior_state_topic_ = get_parameter("behavior_state_topic").as_string();
  remote_timeout_ = get_parameter("remote_timeout").as_double();
  chassis_timeout_ = get_parameter("chassis_timeout").as_double();
  mode_confirm_ticks_ = static_cast<int>(get_parameter("mode_confirm_ticks").as_int());
  pending_mode_.clear();
  pending_ticks_ = 0;

  // 订阅：只订阅所需状态，不订阅 /cmd_vel
  remote_sub_ = create_subscription<hunter_msgs::msg::ChassisCommand>(
    remote_topic_, rclcpp::SensorDataQoS(),
    std::bind(&DecisionMaking::remoteCallback, this, std::placeholders::_1));
  // V0.3.0：chassis / estop 两个订阅从 BEST_EFFORT 改 RELIABLE，与发布端对齐。
  //   2026-12-08 现场定案：sil_bridge 发 /chassis/state 是 RELIABLE+KEEP_LAST(1)，
  //   而本节点用 SensorDataQoS()（BEST_EFFORT）订阅 —— DDS 语义下 BEST_EFFORT reader
  //   **不请求重传**，丢了就永久丢。同一段断流两个订阅者看到的长度不同：
  //   `ros2 topic hz`（默认 RELIABLE）max 2.686s，本节点实测 age 达 4.016s，
  //   刚好撞穿 chassis_timeout=4.0s（V0.2.18 放宽值）→ 判 ESTOP → auto_mission 的
  //   mapping_paused_ 置位 → 巡航发零速。ESTOP 段 571s+1034s=1605s，与 532 次
  //   「[巡航] 已暂停」×3s 节流完全吻合（车 78% 的时间被掐死）。
  //   改 RELIABLE 后能收到重传，断流长度向 2.686s 收敛，离 4.0s 阈值有余量；
  //   实车 CAN 100Hz 同样受益，100ms 制动语义一字不动。
  //   ⚠ 继续放宽 chassis_timeout 属于掩盖问题，本次刻意不动阈值。
  chassis_sub_ = create_subscription<hunter_msgs::msg::ChassisState>(
    chassis_topic_, rclcpp::QoS(10).reliable(),
    std::bind(&DecisionMaking::chassisCallback, this, std::placeholders::_1));
  // 同理 /estop：command_agent 与 auto_mission 都以 RELIABLE 发布急停信号，
  //   BEST_EFFORT 订阅等于允许急停信号丢包 —— 这是安全语义上的漏洞，一并修。
  estop_sub_ = create_subscription<std_msgs::msg::Bool>(
    estop_topic_, rclcpp::QoS(10).reliable(),
    std::bind(&DecisionMaking::estopCallback, this, std::placeholders::_1));

  // 发布：仅发布行为状态给 planning/control，不越权发布最终指令
  behavior_state_pub_ =
    create_publisher<hunter_msgs::msg::BehaviorState>(behavior_state_topic_, 10);

  RCLCPP_INFO(get_logger(), "decision_making 已配置");
  return CallbackReturn::SUCCESS;
}

DecisionMaking::CallbackReturn
DecisionMaking::on_activate(const rclcpp_lifecycle::State &)
{
  behavior_state_pub_->on_activate();

  // 仲裁定时器 10Hz（文档 17.1：/planning/behavior_state 频率）
  arbitrate_timer_ = create_wall_timer(
    std::chrono::milliseconds(100),
    std::bind(&DecisionMaking::arbitrate, this));

  RCLCPP_INFO(get_logger(), "decision_making 已激活，模式仲裁 10Hz");
  return CallbackReturn::SUCCESS;
}

DecisionMaking::CallbackReturn
DecisionMaking::on_deactivate(const rclcpp_lifecycle::State &)
{
  arbitrate_timer_.reset();
  behavior_state_pub_->on_deactivate();
  return CallbackReturn::SUCCESS;
}

DecisionMaking::CallbackReturn
DecisionMaking::on_cleanup(const rclcpp_lifecycle::State &)
{
  remote_sub_.reset();
  chassis_sub_.reset();
  estop_sub_.reset();
  behavior_state_pub_.reset();
  return CallbackReturn::SUCCESS;
}

DecisionMaking::CallbackReturn
DecisionMaking::on_shutdown(const rclcpp_lifecycle::State &)
{
  arbitrate_timer_.reset();
  return CallbackReturn::SUCCESS;
}

void DecisionMaking::remoteCallback(
  const hunter_msgs::msg::ChassisCommand::SharedPtr msg)
{
  remote_cmd_ = *msg;
  remote_stamp_ = this->now();
  remote_received_ = true;
}

void DecisionMaking::chassisCallback(
  const hunter_msgs::msg::ChassisState::SharedPtr msg)
{
  chassis_state_ = *msg;
  chassis_stamp_ = this->now();
  chassis_received_ = true;
}

void DecisionMaking::estopCallback(const std_msgs::msg::Bool::SharedPtr msg)
{
  estop_ = msg->data;
}

int DecisionMaking::urgency(const std::string & mode)
{
  if (mode == "ESTOP") {
    return 2;
  }
  if (mode == "REMOTE") {
    return 1;
  }
  return 0;   // AUTO（及其它未知值按最宽松处理）
}

void DecisionMaking::arbitrate()
{
  const rclcpp::Time now = this->now();

  // 超时判断
  const bool remote_stale =
    !remote_received_ || (now - remote_stamp_).seconds() > remote_timeout_;
  const bool chassis_stale =
    !chassis_received_ || (now - chassis_stamp_).seconds() > chassis_timeout_;

  // 底盘故障（文档 16.2：急停触发条件）
  const bool chassis_fault = chassis_received_ &&
    (chassis_state_.fault_code != 0 ||
     chassis_state_.vehicle_state == "FAULT" ||
     chassis_state_.vehicle_state == "ESTOP");

  // 模式仲裁（优先级 ESTOP > REMOTE > AUTO，文档 13.5）
  std::string new_mode;
  if (estop_ || chassis_fault || chassis_stale) {
    new_mode = "ESTOP";
  } else if (!remote_stale) {
    new_mode = "REMOTE";
  } else {
    new_mode = "AUTO";
  }

  // ---- V0.2.13 去抖：进入更紧急模式立即生效，退出必需连续确认 ----
  // 背景：SIL 下 /chassis/state 由 sil_bridge 从 Kafka ego_state 流发布，
  //   到达周期受限频与消费停顿影响（实测 135ms 级，超过 chassis_timeout=100ms），
  //   原实现“一拍一判、无迟滞”地按 10Hz 重算 → ESTOP↔AUTO 每秒横跳 7~10 次，
  //   auto_mission 的 mapping_paused_ 随之反复置位，日志也被刷屏淹没真因。
  // 安全语义不变：任何条件一旦判出 ESTOP 就是**当拍生效**，只是离开 ESTOP
  //   （以及 REMOTE→AUTO 这类交还自主驾驶）需要 mode_confirm_ticks 拍一致。
  const std::string prev_mode = mode_;
  if (new_mode == mode_) {
    pending_mode_.clear();
    pending_ticks_ = 0;
  } else if (mode_confirm_ticks_ <= 0 || urgency(new_mode) > urgency(mode_)) {
    // 更紧急（或显式关闭去抖）：立即切换，并丢弃待确认的宽松候选
    mode_ = new_mode;
    pending_mode_.clear();
    pending_ticks_ = 0;
  } else if (new_mode != pending_mode_) {
    pending_mode_ = new_mode;
    pending_ticks_ = 1;
  } else {
    ++pending_ticks_;
  }
  // 确认拍数达成就采纳（mode_confirm_ticks_=1 时等价于下一拍切换；=0 走上面的立即分支）
  if (pending_ticks_ >= mode_confirm_ticks_ && !pending_mode_.empty()) {
    mode_ = pending_mode_;
    pending_mode_.clear();
    pending_ticks_ = 0;
  }

  if (mode_ != prev_mode) {
    // 真实切换只落一条（去抖后频率降到「物理事件」级别，不再刷屏）
    // V0.2.18：带出触发原因与实测 age。此前只有一句「AUTO → ESTOP」，现场无法区分
    //   是急停、底盘故障还是 /chassis/state 断流，只能靠 ros2 topic hz 反推；
    //   2026-12-08 那一轮就为这一条多花了一整轮仿真。现在一条日志即定位。
    if (mode_ == "ESTOP") {
      const double chassis_age = chassis_received_ ?
        (now - chassis_stamp_).seconds() : -1.0;
      if (estop_) {
        RCLCPP_WARN(get_logger(), "模式切换：%s → ESTOP（/emergency_stop 收到急停信号）",
                    prev_mode.c_str());
      } else if (chassis_fault) {
        RCLCPP_WARN(get_logger(),
                    "模式切换：%s → ESTOP（底盘故障：fault_code=%d vehicle_state=%s）",
                    prev_mode.c_str(), static_cast<int>(chassis_state_.fault_code),
                    chassis_state_.vehicle_state.c_str());
      } else {
        RCLCPP_WARN(get_logger(),
                    "模式切换：%s → ESTOP（/chassis/state 断流：age=%.3fs > %.3fs）",
                    prev_mode.c_str(), chassis_age, chassis_timeout_);
      }
    } else {
      RCLCPP_WARN(get_logger(), "模式切换：%s → %s", prev_mode.c_str(), mode_.c_str());
    }
  } else if (new_mode != mode_) {
    // 未达确认拍数：限频输出候选，既能看出「正在抖」又不淹没日志
    RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000,
      "模式候选：%s → %s（已连续 %d/%d 拍，未达确认拍数不切换）",
      mode_.c_str(), pending_mode_.c_str(), pending_ticks_, mode_confirm_ticks_);
  }

  // 修正：不再组装和发布 ChassisCommand 到 /control/command
  // 而是仅输出当前 BehaviorState 供下游规划/控制模块消费执行停车或避障逻辑
  hunter_msgs::msg::BehaviorState state;
  state.header.stamp = now;
  state.mode = mode_;
  behavior_state_pub_->publish(state);
}

}  // namespace decision_making

