// test_safety_segment.cpp — telemetry safety 段纯逻辑单测（V0.4.0）
//
// 覆盖：/safety/state 状态名解析（词表/截断/非法）、虚拟约束 active 提取
// （词边界/缺失/非法）、estop/intervention 判定、safety 段 JSON 构造与省略语义。
// 不依赖 ROS/rclcpp，colcon test（ament_cmake_gtest）或任意 host 编译器可跑。
#include <string>

#include "gtest/gtest.h"
#include "data_agent/safety_segment.hpp"

namespace da = data_agent;

// ---------------------------------------------------------------------------
// /safety/state 状态名解析
// ---------------------------------------------------------------------------
TEST(SafetyStateName, PlainAndDetailed)
{
  EXPECT_EQ(da::parseSafetyStateName("OK"), "OK");
  EXPECT_EQ(da::parseSafetyStateName("OK|正常放行"), "OK");
  EXPECT_EQ(da::parseSafetyStateName("VIRTUAL_STOP|虚拟危险区边缘距离 0.50m"), "VIRTUAL_STOP");
  EXPECT_EQ(da::parseSafetyStateName("ESTOP_PASS|/estop=true"), "ESTOP_PASS");
}

TEST(SafetyStateName, WhitespaceTrimmed)
{
  EXPECT_EQ(da::parseSafetyStateName("  SLOWDOWN | detail "), "SLOWDOWN");
}

TEST(SafetyStateName, InvalidRejected)
{
  EXPECT_EQ(da::parseSafetyStateName(""), "");
  EXPECT_EQ(da::parseSafetyStateName("|detail"), "");
  EXPECT_EQ(da::parseSafetyStateName("ok|lower"), "");        // 小写非词表
  EXPECT_EQ(da::parseSafetyStateName("OK\";drop"), "");       // 引号注入
  EXPECT_EQ(da::parseSafetyStateName("OK\\x"), "");           // 反斜杠
  EXPECT_EQ(da::parseSafetyStateName("OK-1"), "");            // 连字符
}

TEST(SafetyStateName, TruncatedToContractMaxLength)
{
  const std::string long_name(40, 'A');
  EXPECT_EQ(da::parseSafetyStateName(long_name).size(), 32u);
}

// ---------------------------------------------------------------------------
// /safety/virtual_constraint active 提取
// ---------------------------------------------------------------------------
TEST(VirtualActive, ActiveTrueFalse)
{
  bool active = false;
  ASSERT_TRUE(da::parseVirtualConstraintActive(R"({"active":true,"seq":1})", active));
  EXPECT_TRUE(active);
  ASSERT_TRUE(da::parseVirtualConstraintActive(R"({"active":false})", active));
  EXPECT_FALSE(active);
}

TEST(VirtualActive, WhitespaceTolerated)
{
  bool active = false;
  ASSERT_TRUE(da::parseVirtualConstraintActive("{ \"active\" : true }", active));
  EXPECT_TRUE(active);
}

TEST(VirtualActive, FullGuardFrame)
{
  bool active = false;
  ASSERT_TRUE(da::parseVirtualConstraintActive(
      R"({"active":true,"schema_version":"1.0.0","sim_id":"sim-1",)"
      R"("vehicle_id":"HUNTER-001","seq":7,"constraint_type":"speed_limit",)"
      R"("speed_limit_ms":0.3,"level":"warn","ttl_ms":1000,"received_at":12.5})",
      active));
  EXPECT_TRUE(active);
}

TEST(VirtualActive, MissingOrMalformedKeepsPrevious)
{
  bool active = true;
  EXPECT_FALSE(da::parseVirtualConstraintActive("not json", active));
  EXPECT_TRUE(active);                                  // 出参不被污染
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"seq":1})", active));
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"active":"yes"})", active));
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"active":1})", active));
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"active":)", active));
}

TEST(VirtualActive, TokenBoundaryGuard)
{
  bool active = false;
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"active":truex})", active));
  EXPECT_FALSE(da::parseVirtualConstraintActive(R"({"active":falsehood})", active));
}

TEST(VirtualActive, SubstringKeyNotMatched)
{
  bool active = false;
  // "virtual_constraint_active" 含 active 子串但前导引号不匹配，不误命中
  EXPECT_FALSE(da::parseVirtualConstraintActive(
      R"({"virtual_constraint_active":true})", active));
}

// ---------------------------------------------------------------------------
// estop / intervention 判定
// ---------------------------------------------------------------------------
TEST(SafetyFlags, EstopOnlyForEstopPass)
{
  EXPECT_TRUE(da::safetyStateIsEstop("ESTOP_PASS"));
  EXPECT_FALSE(da::safetyStateIsEstop("OK"));
  EXPECT_FALSE(da::safetyStateIsEstop("COLLISION_STOP"));
  EXPECT_FALSE(da::safetyStateIsEstop(""));
}

TEST(SafetyFlags, InterventionForAnyNonOk)
{
  EXPECT_FALSE(da::safetyStateIsIntervention("OK"));
  EXPECT_FALSE(da::safetyStateIsIntervention(""));
  EXPECT_TRUE(da::safetyStateIsIntervention("SLOWDOWN"));
  EXPECT_TRUE(da::safetyStateIsIntervention("COLLISION_STOP"));
  EXPECT_TRUE(da::safetyStateIsIntervention("SCAN_TIMEOUT"));
  EXPECT_TRUE(da::safetyStateIsIntervention("CMD_TIMEOUT"));
  EXPECT_TRUE(da::safetyStateIsIntervention("ESTOP_PASS"));
  EXPECT_TRUE(da::safetyStateIsIntervention("TEST_ABORTED"));
  EXPECT_TRUE(da::safetyStateIsIntervention("MAP_EDGE_SLOWDOWN"));
  EXPECT_TRUE(da::safetyStateIsIntervention("VIRTUAL_SLOWDOWN"));
  EXPECT_TRUE(da::safetyStateIsIntervention("VIRTUAL_STOP"));
}

// ---------------------------------------------------------------------------
// safety 段 JSON 构造
// ---------------------------------------------------------------------------
TEST(SafetySegmentJson, EmptyStateOmitsSegment)
{
  da::SafetySegmentInput in;
  EXPECT_EQ(da::buildSafetySegmentJson(in), "");
}

TEST(SafetySegmentJson, OkStateAllFalse)
{
  da::SafetySegmentInput in;
  in.state = "OK";
  in.virtual_constraint_active = false;
  in.source_timestamp = 1724035200.123;
  EXPECT_EQ(da::buildSafetySegmentJson(in),
    "\"safety\":{\"state\":\"OK\",\"virtual_constraint_active\":false,\"estop\":false,"
    "\"intervention\":false,\"source_timestamp\":1724035200.123}");
}

TEST(SafetySegmentJson, VirtualStopWithActiveConstraint)
{
  da::SafetySegmentInput in;
  in.state = "VIRTUAL_STOP";
  in.virtual_constraint_active = true;
  in.source_timestamp = 100.0;
  EXPECT_EQ(da::buildSafetySegmentJson(in),
    "\"safety\":{\"state\":\"VIRTUAL_STOP\",\"virtual_constraint_active\":true,"
    "\"estop\":false,\"intervention\":true,\"source_timestamp\":100.000}");
}

TEST(SafetySegmentJson, EstopPassSetsEstopTrue)
{
  da::SafetySegmentInput in;
  in.state = "ESTOP_PASS";
  in.source_timestamp = 1.0;
  const std::string json = da::buildSafetySegmentJson(in);
  EXPECT_NE(json.find("\"estop\":true"), std::string::npos);
  EXPECT_NE(json.find("\"intervention\":true"), std::string::npos);
}
