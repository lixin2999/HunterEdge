// safety_segment.hpp — telemetry safety 段纯逻辑（V0.4.0，无 ROS 依赖，可 host 单测）
//
// 契约：HunterCore contracts/kafka/schemas/telemetry.schema.json 可选 safety 段
// （V1.29.0，字段口径与 carla_vil_state.safety 完全一致）：
//   {state, virtual_constraint_active, estop, intervention, source_timestamp}
// 数据源：/safety/state（safety_guard "STATE|detail" 心跳）与
//   /safety/virtual_constraint（vil_guard_agent String JSON，只含约束不含指令）。
// 用途：随 hunter.{vehicle_id}.telemetry 上报，vil-forwarder 透传回灌仿真端
//   孪生体显示与虚实一致性评估。未收到 /safety/state 时整段省略（旧版兼容）。
#ifndef DATA_AGENT__SAFETY_SEGMENT_HPP_
#define DATA_AGENT__SAFETY_SEGMENT_HPP_

#include <cstddef>
#include <cstdio>
#include <string>

namespace data_agent
{

// 解析 /safety/state "STATE|detail" → 状态名。只接受大写字母/数字/下划线
// （safety_guard stateName 词表），非法字符/空串 → 返回 ""（调用方不更新缓存）；
// 契约 maxLength=32，超长截断。
inline std::string parseSafetyStateName(const std::string & raw)
{
  const auto bar = raw.find('|');
  std::string name = (bar == std::string::npos) ? raw : raw.substr(0, bar);
  // 去首尾空白
  const auto begin = name.find_first_not_of(" \t\r\n");
  if (begin == std::string::npos) {
    return "";
  }
  const auto end = name.find_last_not_of(" \t\r\n");
  name = name.substr(begin, end - begin + 1);
  for (const char c : name) {
    const bool upper = c >= 'A' && c <= 'Z';
    const bool digit = c >= '0' && c <= '9';
    if (!upper && !digit && c != '_') {
      return "";
    }
  }
  if (name.size() > 32) {
    name.resize(32);
  }
  return name;
}

// 最小提取 /safety/virtual_constraint JSON 的 active 布尔标志。
// 返回 false = 无法解析（调用方保留上一帧值；约束失效的 fail-open 语义由
// safety_guard 自身超时参数兜底，遥测只如实反映最近一帧）。
// 注：vil_guard 发布帧的 "active" 为顶层键；"virtual_constraint_active" 等
// 含 active 子串的键因前导引号不匹配而不会误命中。
inline bool parseVirtualConstraintActive(const std::string & json, bool & active_out)
{
  const std::string key = "\"active\"";
  auto pos = json.find(key);
  if (pos == std::string::npos) {
    return false;
  }
  pos += key.size();
  const auto skip_ws = [&json, &pos]() {
      while (pos < json.size() &&
        (json[pos] == ' ' || json[pos] == '\t' || json[pos] == '\n' || json[pos] == '\r'))
      {
        ++pos;
      }
    };
  skip_ws();
  if (pos >= json.size() || json[pos] != ':') {
    return false;
  }
  ++pos;
  skip_ws();
  // 词边界：true/false 后必须是结束/分隔符，防 "truex"/"falsehood" 误匹配
  const auto token_end_ok = [&json](size_t end) {
      if (end >= json.size()) {
        return true;
      }
      const char c = json[end];
      const bool alnum = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
        (c >= '0' && c <= '9') || c == '_';
      return !alnum;
    };
  if (json.compare(pos, 4, "true") == 0 && token_end_ok(pos + 4)) {
    active_out = true;
    return true;
  }
  if (json.compare(pos, 5, "false") == 0 && token_end_ok(pos + 5)) {
    active_out = false;
    return true;
  }
  return false;
}

// estop：safety_guard 急停透传态（stateName(ESTOP) == "ESTOP_PASS"）
inline bool safetyStateIsEstop(const std::string & name)
{
  return name == "ESTOP_PASS";
}

// intervention：safety_guard 正在干预上游指令（限速/刹停/超时零速），
// 即状态非 OK 且非空（OK = 正常放行）。
inline bool safetyStateIsIntervention(const std::string & name)
{
  return !name.empty() && name != "OK";
}

struct SafetySegmentInput
{
  std::string state;                       // parseSafetyStateName 产物（已校验词表）
  bool virtual_constraint_active{false};
  double source_timestamp{0.0};            // /safety/state 帧采集时刻（Unix epoch 秒）
};

// 构造 telemetry safety 段 JSON（含前导键名，供 ostringstream 直接拼接）。
// state 为空 → 返回 ""（整段省略，旧版平台/未跑 safety_guard 场景兼容）。
// state 已经 parseSafetyStateName 词表校验（无引号/反斜杠），无需转义。
inline std::string buildSafetySegmentJson(const SafetySegmentInput & in)
{
  if (in.state.empty()) {
    return "";
  }
  char buf[256];
  std::snprintf(buf, sizeof(buf),
    "\"safety\":{\"state\":\"%s\",\"virtual_constraint_active\":%s,\"estop\":%s,"
    "\"intervention\":%s,\"source_timestamp\":%.3f}",
    in.state.c_str(),
    in.virtual_constraint_active ? "true" : "false",
    safetyStateIsEstop(in.state) ? "true" : "false",
    safetyStateIsIntervention(in.state) ? "true" : "false",
    in.source_timestamp);
  return std::string(buf);
}

}  // namespace data_agent

#endif  // DATA_AGENT__SAFETY_SEGMENT_HPP_
