// test_virtual_constraint.cpp — VIL 虚拟约束仲裁纯逻辑单测（V0.1.19）
//
// 覆盖：JSON 解析/契约校验、新鲜度（超时+TTL）、CARLA→map 坐标换算、
// 限速/危险区仲裁、stop/slow 滞环、fail-open 语义。
// 不依赖 ROS/rclcpp，colcon test（ament_cmake_gtest）或任意 host 编译器可跑。
#include <cmath>
#include <limits>
#include <string>

#include "gtest/gtest.h"
#include "hunter_safety/virtual_constraint.hpp"

namespace vg = hunter_safety::virtual_guard;

namespace
{

// 与 vil_guard_agent 发布口径一致的活跃帧样例
const char * kSpeedFrame =
  R"({"active":true,"schema_version":"1.0.0","sim_id":"sim-1","vehicle_id":"HUNTER-001",)"
  R"("seq":7,"sim_ts":12.5,"step_id":250,"constraint_type":"speed_limit",)"
  R"("speed_limit_ms":0.3,"level":"warn","issued_at":12.5,"ttl_ms":1000})";

const char * kZoneFrame =
  R"({"active":true,"constraint_type":"danger_zone",)"
  R"("zone":{"x":10.0,"y":4.0,"radius_m":2.0,"frame":"carla"},)"
  R"("level":"stop","ttl_ms":1000})";

vg::ArbitrationConfig defaultCfg()
{
  vg::ArbitrationConfig cfg;
  cfg.speed_limit_max = 0.5;
  cfg.stop_dist = 0.90;
  cfg.slow_dist = 1.40;
  cfg.stop_hysteresis = 0.25;
  cfg.slow_hysteresis = 0.20;
  return cfg;
}

}  // namespace

// ---------------------------------------------------------------------------
// JSON 解析与契约校验
// ---------------------------------------------------------------------------
TEST(VirtualConstraintParse, EmptyConstraintValid)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(R"({"active":false})", c));
  EXPECT_FALSE(c.active);
}

TEST(VirtualConstraintParse, SpeedLimitFrame)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(kSpeedFrame, c));
  EXPECT_TRUE(c.active);
  EXPECT_EQ(c.type, "speed_limit");
  EXPECT_DOUBLE_EQ(c.speed_limit_ms, 0.3);
  EXPECT_EQ(c.level, "warn");
  EXPECT_DOUBLE_EQ(c.ttl_ms, 1000.0);
}

TEST(VirtualConstraintParse, DangerZoneFrame)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(kZoneFrame, c));
  EXPECT_TRUE(c.active);
  EXPECT_TRUE(c.has_zone);
  EXPECT_DOUBLE_EQ(c.zone_x, 10.0);
  EXPECT_DOUBLE_EQ(c.zone_y, 4.0);
  EXPECT_DOUBLE_EQ(c.zone_radius_m, 2.0);
}

TEST(VirtualConstraintParse, ZoneFrameDefaultsToCarla)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"danger_zone",)"
      R"("zone":{"x":1,"y":2,"radius_m":1},"level":"info","ttl_ms":500})", c));
  EXPECT_TRUE(c.has_zone);
}

TEST(VirtualConstraintParse, UnknownFieldsDroppedIncludingCommands)
{
  vg::VirtualConstraint c;
  // 指令类字段（linear_x/angular_z/cmd）与未知字段一律忽略，不影响解析
  ASSERT_TRUE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"speed_limit","speed_limit_ms":0.2,)"
      R"("level":"info","ttl_ms":500,"linear_x":9.9,"angular_z":9.9,"cmd":"full_stop"})",
      c));
  EXPECT_TRUE(c.active);
  EXPECT_DOUBLE_EQ(c.speed_limit_ms, 0.2);
}

TEST(VirtualConstraintParse, BadJsonRejected)
{
  vg::VirtualConstraint c;
  EXPECT_FALSE(vg::parseVirtualConstraint("", c));
  EXPECT_FALSE(vg::parseVirtualConstraint("not json", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(R"({"active":true,})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(R"([1,2])", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(R"({"active":true} trailing)", c));
}

TEST(VirtualConstraintParse, MissingOrNonBoolActiveRejected)
{
  vg::VirtualConstraint c;
  EXPECT_FALSE(vg::parseVirtualConstraint(R"({"seq":1})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(R"({"active":"yes"})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(R"({"active":1})", c));
}

TEST(VirtualConstraintParse, ActiveFrameMissingRequiredRejected)
{
  vg::VirtualConstraint c;
  // 缺 constraint_type / level / ttl_ms 任一均非法
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"level":"info","ttl_ms":500})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"speed_limit","ttl_ms":500})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"speed_limit","level":"info"})", c));
}

TEST(VirtualConstraintParse, TtlBounds)
{
  vg::VirtualConstraint c;
  const std::string base =
    R"({"active":true,"constraint_type":"speed_limit","speed_limit_ms":0.2,"level":"info",)";
  EXPECT_FALSE(vg::parseVirtualConstraint(base + R"("ttl_ms":99})", c));
  EXPECT_TRUE(vg::parseVirtualConstraint(base + R"("ttl_ms":100})", c));
  EXPECT_TRUE(vg::parseVirtualConstraint(base + R"("ttl_ms":10000})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(base + R"("ttl_ms":10001})", c));
}

TEST(VirtualConstraintParse, SpeedLimitBoundsAndRequired)
{
  vg::VirtualConstraint c;
  const std::string base =
    R"({"active":true,"constraint_type":"speed_limit","level":"info","ttl_ms":500,)";
  EXPECT_FALSE(vg::parseVirtualConstraint(base + R"("speed_limit_ms":-0.1})", c));
  EXPECT_TRUE(vg::parseVirtualConstraint(base + R"("speed_limit_ms":0})", c));
  EXPECT_TRUE(vg::parseVirtualConstraint(base + R"("speed_limit_ms":30})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(base + R"("speed_limit_ms":30.1})", c));
  // speed_limit 帧缺 speed_limit_ms 非法
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"speed_limit","level":"info","ttl_ms":500})", c));
}

TEST(VirtualConstraintParse, ZoneValidation)
{
  vg::VirtualConstraint c;
  const std::string base =
    R"({"active":true,"constraint_type":"danger_zone","level":"stop","ttl_ms":500,)";
  // 缺 zone / 缺 radius / 负半径 / 非 carla 帧均非法
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"danger_zone","level":"stop","ttl_ms":500})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      base + R"("zone":{"x":1,"y":2}})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      base + R"("zone":{"x":1,"y":2,"radius_m":-1}})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      base + R"("zone":{"x":1,"y":2,"radius_m":1,"frame":"map"}})", c));
}

TEST(VirtualConstraintParse, UnknownTypeAndLevelRejected)
{
  vg::VirtualConstraint c;
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"steer","level":"info","ttl_ms":500})", c));
  EXPECT_FALSE(vg::parseVirtualConstraint(
      R"({"active":true,"constraint_type":"speed_limit","speed_limit_ms":0.2,)"
      R"("level":"critical","ttl_ms":500})", c));
}

TEST(VirtualConstraintParse, JsonNumberGrammar)
{
  vg::JsonValue v;
  EXPECT_TRUE(vg::parseJson(R"({"a":-1.5e2,"b":0,"c":true,"d":null,"e":[1,"x"]})", v));
  EXPECT_FALSE(vg::parseJson(R"({"a":01})", v));      // 前导零
  EXPECT_FALSE(vg::parseJson(R"({"a":+1})", v));      // 显式正号
  EXPECT_FALSE(vg::parseJson(R"({"a":1.})", v));      // 小数点无尾数
  EXPECT_FALSE(vg::parseJson(R"({"a":1e})", v));      // 指数无数字
  EXPECT_FALSE(vg::parseJson(R"({"a":1e999})", v));   // 非有限
}

TEST(VirtualConstraintParse, JsonStringEscapes)
{
  vg::JsonValue v;
  ASSERT_TRUE(vg::parseJson(R"({"s":"a\"b\\c\n\u4e2d"})", v));
  const auto * s = v.find("s");
  ASSERT_NE(s, nullptr);
  EXPECT_EQ(s->text, std::string("a\"b\\c\n") + "\xe4\xb8\xad");
}

// ---------------------------------------------------------------------------
// 新鲜度（本地超时 + 帧内 TTL 双判据）
// ---------------------------------------------------------------------------
TEST(ConstraintFresh, WithinTimeoutAndTtl)
{
  EXPECT_TRUE(vg::constraintFresh(0.5, 1.0, 1000.0));
  EXPECT_TRUE(vg::constraintFresh(1.0, 1.0, 1000.0));   // 边界含等号
}

TEST(ConstraintFresh, LocalTimeoutWins)
{
  EXPECT_FALSE(vg::constraintFresh(1.01, 1.0, 5000.0));
}

TEST(ConstraintFresh, TtlWins)
{
  EXPECT_FALSE(vg::constraintFresh(0.6, 2.0, 500.0));
  EXPECT_TRUE(vg::constraintFresh(0.5, 2.0, 500.0));
}

TEST(ConstraintFresh, NegativeAgeTreatedFresh)
{
  EXPECT_TRUE(vg::constraintFresh(-0.2, 1.0, 1000.0));  // 时钟抖动
}

// ---------------------------------------------------------------------------
// CARLA→map 坐标换算（Y 取反 + 原点偏置）
// ---------------------------------------------------------------------------
TEST(CarlaZoneToMap, FlipYWithOriginOffset)
{
  const auto p = vg::carlaZoneToMap(10.0, 4.0, 1.5, -2.0);
  EXPECT_DOUBLE_EQ(p.first, 11.5);
  EXPECT_DOUBLE_EQ(p.second, -6.0);
}

// ---------------------------------------------------------------------------
// 仲裁：限速类
// ---------------------------------------------------------------------------
TEST(Arbitrate, InactiveIsFailOpen)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(R"({"active":false})", c));
  const auto r = vg::arbitrateVirtual(
    c, defaultCfg(), 0.5, true, 0, 0, 0, 0, false, false);
  EXPECT_EQ(r.verdict, vg::Verdict::NONE);
  EXPECT_TRUE(std::isinf(r.v_cap));
}

TEST(Arbitrate, SpeedLimitCappedByConfigMax)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(kSpeedFrame, c));   // 0.3 m/s
  auto r = vg::arbitrateVirtual(c, defaultCfg(), 0.5, false, 0, 0, 0, 0, false, false);
  EXPECT_EQ(r.verdict, vg::Verdict::SLOWDOWN);
  EXPECT_DOUBLE_EQ(r.v_cap, 0.3);
  // 帧内限速高于封顶 → 取封顶（与既有 max_linear_vel 取 min 由调用方完成）
  c.speed_limit_ms = 2.0;
  r = vg::arbitrateVirtual(c, defaultCfg(), 0.5, false, 0, 0, 0, 0, false, false);
  EXPECT_DOUBLE_EQ(r.v_cap, 0.5);
}

TEST(Arbitrate, SpeedLimitZeroIsValidStopLikeCap)
{
  vg::VirtualConstraint c;
  ASSERT_TRUE(vg::parseVirtualConstraint(kSpeedFrame, c));
  c.speed_limit_ms = 0.0;
  const auto r = vg::arbitrateVirtual(c, defaultCfg(), 0.5, false, 0, 0, 0, 0, false, false);
  EXPECT_EQ(r.verdict, vg::Verdict::SLOWDOWN);
  EXPECT_DOUBLE_EQ(r.v_cap, 0.0);   // 零限速走既有限速路径，非急动指令
}

// ---------------------------------------------------------------------------
// 仲裁：危险区分级与滞环（zone 中心 (10,-4) r=2，车在原点系评估）
// ---------------------------------------------------------------------------
namespace
{

// 距区边缘 edge_d 的车位（沿 +x 方向布置，zone 中心取 (0,0) 简化）
vg::ArbitrationResult zoneArb(
  double edge_d, bool stop_engaged = false, bool slow_engaged = false,
  bool pose_valid = true)
{
  vg::VirtualConstraint c;
  c.active = true;
  c.type = "danger_zone";
  c.has_zone = true;
  c.zone_x = 0.0;
  c.zone_y = 0.0;
  c.zone_radius_m = 2.0;
  c.level = "stop";
  c.ttl_ms = 1000.0;
  return vg::arbitrateVirtual(
    c, defaultCfg(), 0.5, pose_valid, 2.0 + edge_d, 0.0, 0.0, 0.0,
    stop_engaged, slow_engaged);
}

}  // namespace

TEST(ArbitrateZone, InsideZoneStops)
{
  const auto r = zoneArb(0.0);
  EXPECT_EQ(r.verdict, vg::Verdict::STOP);
}

TEST(ArbitrateZone, BelowStopDistStops)
{
  EXPECT_EQ(zoneArb(0.5).verdict, vg::Verdict::STOP);
  EXPECT_EQ(zoneArb(0.89).verdict, vg::Verdict::STOP);
}

TEST(ArbitrateZone, BetweenStopAndSlowLinearCap)
{
  const auto r = zoneArb(1.15);   // stop=0.9 slow=1.4 → 中点
  EXPECT_EQ(r.verdict, vg::Verdict::SLOWDOWN);
  EXPECT_NEAR(r.v_cap, 0.5 * (1.15 - 0.90) / (1.40 - 0.90), 1e-9);
}

TEST(ArbitrateZone, BeyondSlowDistNone)
{
  EXPECT_EQ(zoneArb(1.5).verdict, vg::Verdict::NONE);
  EXPECT_EQ(zoneArb(10.0).verdict, vg::Verdict::NONE);
}

TEST(ArbitrateZone, StopHysteresisHoldsUntilRelease)
{
  // 已 STOP：净空恢复到 0.95（> stop 0.9 但 < 释放阈值 1.15）仍保持 STOP
  EXPECT_EQ(zoneArb(0.95, true, false).verdict, vg::Verdict::STOP);
  // 恢复到 1.2（> 1.15）退出 STOP，落入 SLOWDOWN 带
  EXPECT_EQ(zoneArb(1.2, true, false).verdict, vg::Verdict::SLOWDOWN);
}

TEST(ArbitrateZone, SlowHysteresisHoldsUntilRelease)
{
  // 已 SLOWDOWN：1.5（> slow 1.4 但 < 释放阈值 1.6）仍保持 SLOWDOWN
  EXPECT_EQ(zoneArb(1.5, false, true).verdict, vg::Verdict::SLOWDOWN);
  // 1.61（> 1.6）完全放行
  EXPECT_EQ(zoneArb(1.61, false, true).verdict, vg::Verdict::NONE);
}

TEST(ArbitrateZone, InvalidPoseFailOpen)
{
  const auto r = zoneArb(0.1, false, false, false);
  EXPECT_EQ(r.verdict, vg::Verdict::NONE);
  EXPECT_FALSE(r.detail.empty());   // 诊断注明不可评估
}

TEST(ArbitrateZone, CapNeverExceedsConfigMax)
{
  // v_base 调大（如遥控 2.0），危险区线性限速仍封顶 virtual_speed_limit_max
  vg::VirtualConstraint c;
  c.active = true;
  c.type = "danger_zone";
  c.has_zone = true;
  c.zone_radius_m = 0.0;
  c.level = "warn";
  c.ttl_ms = 1000.0;
  const auto r = vg::arbitrateVirtual(
    c, defaultCfg(), 2.0, true, 1.3, 0.0, 0.0, 0.0, false, false);
  EXPECT_EQ(r.verdict, vg::Verdict::SLOWDOWN);
  EXPECT_LE(r.v_cap, 0.5);
}

TEST(ArbitrateZone, LevelIsDiagnosticNotGrading)
{
  // level=info 与 level=stop 同距离同裁决（分级按距离，level 仅入诊断）
  vg::VirtualConstraint c;
  c.active = true;
  c.type = "danger_zone";
  c.has_zone = true;
  c.zone_radius_m = 0.0;
  c.ttl_ms = 1000.0;
  c.level = "info";
  const auto r_info = vg::arbitrateVirtual(
    c, defaultCfg(), 0.5, true, 0.5, 0.0, 0.0, 0.0, false, false);
  c.level = "stop";
  const auto r_stop = vg::arbitrateVirtual(
    c, defaultCfg(), 0.5, true, 0.5, 0.0, 0.0, 0.0, false, false);
  EXPECT_EQ(r_info.verdict, r_stop.verdict);
  EXPECT_DOUBLE_EQ(r_info.v_cap, r_stop.v_cap);
}
