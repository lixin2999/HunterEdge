// virtual_constraint.hpp — VIL 虚拟约束仲裁纯逻辑（V0.1.19，无 ROS 依赖，可 host 单测）
//
// 输入为 vil_guard_agent 发布到 /safety/virtual_constraint 的 String JSON
// （契约见 HunterCore contracts/kafka/schemas/carla_vil_constraint.schema.json）：
//   活跃：{"active":true,"constraint_type":"speed_limit"|"danger_zone",
//          "speed_limit_ms"?:num,"zone"?:{"x","y","radius_m","frame":"carla"},
//          "level":"info"|"warn"|"stop","ttl_ms":num, ...}
//   失效：{"active":false}（vil_guard 在 ttl 过期/会话 stop/退出时发布，fail-open）
//
// 设计边界（与实施计划一致）：
//   · 只产生【限速/停车裁决】，绝不产生速度指令——调用方（safety_guard tick）
//     只把裁决并入既有 v_allow 限速与零速路径，虚拟输入不可能直接输出急动指令；
//   · 仲裁优先级由调用方 tick 顺序保证：ESTOP > 碰撞闸 > 虚拟约束 > 地图围栏；
//   · 约束超时/TTL 过期 → fail-open（不介入），由调用方记 WARN；
//   · 未知字段一律忽略（含任何指令类字段），与 vil_guard codec 同口径。
#ifndef HUNTER_SAFETY_VIRTUAL_CONSTRAINT_HPP_
#define HUNTER_SAFETY_VIRTUAL_CONSTRAINT_HPP_

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <limits>
#include <string>
#include <utility>
#include <vector>

namespace hunter_safety
{
namespace virtual_guard
{

// ---------------------------------------------------------------------------
// 极简 JSON 值解析（自包含，不引入第三方库；深度上限防恶意嵌套栈溢出）
// ---------------------------------------------------------------------------
struct JsonValue
{
  enum class Kind { Null, Bool, Number, String, Object, Array };
  Kind kind{Kind::Null};
  bool boolean{false};
  double number{0.0};
  std::string text;
  std::vector<std::pair<std::string, JsonValue>> members;   // Object
  std::vector<JsonValue> elements;                          // Array

  const JsonValue * find(const std::string & key) const
  {
    if (kind != Kind::Object) {
      return nullptr;
    }
    for (const auto & kv : members) {
      if (kv.first == key) {
        return &kv.second;
      }
    }
    return nullptr;
  }
};

namespace json_detail
{

class Parser
{
public:
  explicit Parser(const std::string & text)
  : s_(text) {}

  bool parse(JsonValue & out)
  {
    if (!value(out, 0)) {
      return false;
    }
    ws();
    return pos_ == s_.size();   // 尾部残留视为非法
  }

private:
  static constexpr int kMaxDepth = 16;

  void ws()
  {
    while (pos_ < s_.size() &&
      (s_[pos_] == ' ' || s_[pos_] == '\t' || s_[pos_] == '\n' || s_[pos_] == '\r'))
    {
      ++pos_;
    }
  }

  bool value(JsonValue & out, int depth)
  {
    if (depth > kMaxDepth) {
      return false;
    }
    ws();
    if (pos_ >= s_.size()) {
      return false;
    }
    const char c = s_[pos_];
    switch (c) {
      case '{': return object(out, depth);
      case '[': return array(out, depth);
      case '"': out.kind = JsonValue::Kind::String; return string(out.text);
      case 't': return literal("true", out, JsonValue::Kind::Bool, true);
      case 'f': return literal("false", out, JsonValue::Kind::Bool, false);
      case 'n': return literal("null", out, JsonValue::Kind::Null, false);
      default: return number(out);
    }
  }

  bool literal(const char * lit, JsonValue & out, JsonValue::Kind kind, bool b)
  {
    const std::string token(lit);
    if (s_.compare(pos_, token.size(), token) != 0) {
      return false;
    }
    pos_ += token.size();
    out.kind = kind;
    out.boolean = b;
    return true;
  }

  bool object(JsonValue & out, int depth)
  {
    out.kind = JsonValue::Kind::Object;
    ++pos_;                                  // '{'
    ws();
    if (pos_ < s_.size() && s_[pos_] == '}') {
      ++pos_;
      return true;
    }
    while (true) {
      ws();
      if (pos_ >= s_.size() || s_[pos_] != '"') {
        return false;
      }
      std::string key;
      if (!string(key)) {
        return false;
      }
      ws();
      if (pos_ >= s_.size() || s_[pos_] != ':') {
        return false;
      }
      ++pos_;
      JsonValue child;
      if (!value(child, depth + 1)) {
        return false;
      }
      out.members.emplace_back(std::move(key), std::move(child));
      ws();
      if (pos_ >= s_.size()) {
        return false;
      }
      if (s_[pos_] == '}') {
        ++pos_;
        return true;
      }
      if (s_[pos_] != ',') {
        return false;
      }
      ++pos_;
    }
  }

  bool array(JsonValue & out, int depth)
  {
    out.kind = JsonValue::Kind::Array;
    ++pos_;                                  // '['
    ws();
    if (pos_ < s_.size() && s_[pos_] == ']') {
      ++pos_;
      return true;
    }
    while (true) {
      JsonValue child;
      if (!value(child, depth + 1)) {
        return false;
      }
      out.elements.push_back(std::move(child));
      ws();
      if (pos_ >= s_.size()) {
        return false;
      }
      if (s_[pos_] == ']') {
        ++pos_;
        return true;
      }
      if (s_[pos_] != ',') {
        return false;
      }
      ++pos_;
    }
  }

  bool string(std::string & out)
  {
    ++pos_;                                  // 开引号
    out.clear();
    while (pos_ < s_.size()) {
      const char c = s_[pos_++];
      if (c == '"') {
        return true;
      }
      if (c != '\\') {
        out.push_back(c);
        continue;
      }
      if (pos_ >= s_.size()) {
        return false;
      }
      const char e = s_[pos_++];
      switch (e) {
        case '"': out.push_back('"'); break;
        case '\\': out.push_back('\\'); break;
        case '/': out.push_back('/'); break;
        case 'b': out.push_back('\b'); break;
        case 'f': out.push_back('\f'); break;
        case 'n': out.push_back('\n'); break;
        case 'r': out.push_back('\r'); break;
        case 't': out.push_back('\t'); break;
        case 'u':
          if (!unicodeEscape(out)) {
            return false;
          }
          break;
        default: return false;
      }
    }
    return false;                            // 未闭合
  }

  bool hex4(unsigned & cp)
  {
    if (pos_ + 4 > s_.size()) {
      return false;
    }
    cp = 0;
    for (int k = 0; k < 4; ++k) {
      const char c = s_[pos_++];
      unsigned d = 0;
      if (c >= '0' && c <= '9') {
        d = static_cast<unsigned>(c - '0');
      } else if (c >= 'a' && c <= 'f') {
        d = static_cast<unsigned>(c - 'a' + 10);
      } else if (c >= 'A' && c <= 'F') {
        d = static_cast<unsigned>(c - 'A' + 10);
      } else {
        return false;
      }
      cp = (cp << 4) | d;
    }
    return true;
  }

  static void appendUtf8(std::string & out, unsigned cp)
  {
    if (cp < 0x80) {
      out.push_back(static_cast<char>(cp));
    } else if (cp < 0x800) {
      out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    } else {
      out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    }
  }

  bool unicodeEscape(std::string & out)
  {
    unsigned cp = 0;
    if (!hex4(cp)) {
      return false;
    }
    if (cp >= 0xD800 && cp <= 0xDBFF) {      // 高代理：须跟低代理
      if (pos_ + 2 > s_.size() || s_[pos_] != '\\' || s_[pos_ + 1] != 'u') {
        return false;
      }
      pos_ += 2;
      unsigned lo = 0;
      if (!hex4(lo) || lo < 0xDC00 || lo > 0xDFFF) {
        return false;
      }
      cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
      // 增补平面按 4 字节 UTF-8 输出
      out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
      return true;
    }
    if (cp >= 0xDC00 && cp <= 0xDFFF) {      // 孤立低代理非法
      return false;
    }
    appendUtf8(out, cp);
    return true;
  }

  bool number(JsonValue & out)
  {
    const size_t start = pos_;
    if (pos_ < s_.size() && s_[pos_] == '-') {
      ++pos_;
    }
    // 整数部分：0 | [1-9][0-9]*（禁止前导零）
    if (pos_ >= s_.size()) {
      return false;
    }
    if (s_[pos_] == '0') {
      ++pos_;
    } else if (s_[pos_] >= '1' && s_[pos_] <= '9') {
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
    } else {
      return false;
    }
    if (pos_ < s_.size() && s_[pos_] == '.') {
      ++pos_;
      const size_t frac_start = pos_;
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
      if (pos_ == frac_start) {
        return false;
      }
    }
    if (pos_ < s_.size() && (s_[pos_] == 'e' || s_[pos_] == 'E')) {
      ++pos_;
      if (pos_ < s_.size() && (s_[pos_] == '+' || s_[pos_] == '-')) {
        ++pos_;
      }
      const size_t exp_start = pos_;
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
      if (pos_ == exp_start) {
        return false;
      }
    }
    const std::string token = s_.substr(start, pos_ - start);
    char * end = nullptr;
    const double v = std::strtod(token.c_str(), &end);
    if (end == nullptr || *end != '\0' || !std::isfinite(v)) {
      return false;
    }
    out.kind = JsonValue::Kind::Number;
    out.number = v;
    return true;
  }

  const std::string & s_;
  size_t pos_{0};
};

}  // namespace json_detail

inline bool parseJson(const std::string & text, JsonValue & out)
{
  json_detail::Parser p(text);
  return p.parse(out);
}

// ---------------------------------------------------------------------------
// 虚拟约束视图（只保留仲裁所需字段，未知字段一律丢弃）
// ---------------------------------------------------------------------------
struct VirtualConstraint
{
  bool active{false};
  std::string type;                 // "speed_limit" | "danger_zone"
  double speed_limit_ms{0.0};
  bool has_zone{false};
  double zone_x{0.0};               // CARLA 左手系（frame=="carla"）
  double zone_y{0.0};
  double zone_radius_m{0.0};
  std::string level;                // "info" | "warn" | "stop"（诊断语义，分级按距离）
  double ttl_ms{0.0};
};

// 解析并校验 /safety/virtual_constraint 帧。返回 false = 非法帧（调用方按
// fail-open 处理：视为无约束并限频 WARN）。校验口径与 vil_guard codec 对齐：
// ttl_ms ∈ [100,10000]；speed_limit_ms ∈ [0,30]；zone.radius_m ≥ 0 且有限。
inline bool parseVirtualConstraint(const std::string & text, VirtualConstraint & out)
{
  out = VirtualConstraint{};
  JsonValue root;
  if (!parseJson(text, root) || root.kind != JsonValue::Kind::Object) {
    return false;
  }
  const JsonValue * active = root.find("active");
  if (active == nullptr || active->kind != JsonValue::Kind::Bool) {
    return false;
  }
  if (!active->boolean) {
    return true;                             // {"active":false} 合法空约束
  }
  const JsonValue * type = root.find("constraint_type");
  const JsonValue * level = root.find("level");
  const JsonValue * ttl = root.find("ttl_ms");
  if (type == nullptr || type->kind != JsonValue::Kind::String ||
    level == nullptr || level->kind != JsonValue::Kind::String ||
    ttl == nullptr || ttl->kind != JsonValue::Kind::Number)
  {
    return false;
  }
  if (ttl->number < 100.0 || ttl->number > 10000.0) {
    return false;
  }
  if (level->text != "info" && level->text != "warn" && level->text != "stop") {
    return false;
  }
  out.active = true;
  out.type = type->text;
  out.level = level->text;
  out.ttl_ms = ttl->number;
  if (out.type == "speed_limit") {
    const JsonValue * v = root.find("speed_limit_ms");
    if (v == nullptr || v->kind != JsonValue::Kind::Number ||
      !std::isfinite(v->number) || v->number < 0.0 || v->number > 30.0)
    {
      out.active = false;
      return false;
    }
    out.speed_limit_ms = v->number;
    return true;
  }
  if (out.type == "danger_zone") {
    const JsonValue * zone = root.find("zone");
    if (zone == nullptr || zone->kind != JsonValue::Kind::Object) {
      out.active = false;
      return false;
    }
    const JsonValue * x = zone->find("x");
    const JsonValue * y = zone->find("y");
    const JsonValue * r = zone->find("radius_m");
    if (x == nullptr || x->kind != JsonValue::Kind::Number || !std::isfinite(x->number) ||
      y == nullptr || y->kind != JsonValue::Kind::Number || !std::isfinite(y->number) ||
      r == nullptr || r->kind != JsonValue::Kind::Number ||
      !std::isfinite(r->number) || r->number < 0.0)
    {
      out.active = false;
      return false;
    }
    const JsonValue * frame = zone->find("frame");
    if (frame != nullptr &&
      (frame->kind != JsonValue::Kind::String || frame->text != "carla"))
    {
      out.active = false;
      return false;
    }
    out.has_zone = true;
    out.zone_x = x->number;
    out.zone_y = y->number;
    out.zone_radius_m = r->number;
    return true;
  }
  out.active = false;
  return false;                              // 未知 constraint_type
}

// ---------------------------------------------------------------------------
// 新鲜度：接收龄期同时受本地超时与帧内 TTL 约束，任一越限 → fail-open
// ---------------------------------------------------------------------------
inline bool constraintFresh(double age_s, double timeout_s, double ttl_ms)
{
  if (age_s < 0.0) {
    age_s = 0.0;                             // 时钟抖动按最新处理
  }
  if (age_s > timeout_s) {
    return false;
  }
  if (ttl_ms > 0.0 && age_s * 1000.0 > ttl_ms) {
    return false;
  }
  return true;
}

// CARLA 左手系 zone 中心 → ROS map 右手系：Y 取反 + 站点原点偏置。
// 原点偏置由部署按孪生标定注入（virtual_zone_origin_x/y），默认 0 即
// “CARLA 原点与 map 原点重合、仅 Y 翻转”的约定对齐。
inline std::pair<double, double> carlaZoneToMap(
  double x, double y, double origin_x, double origin_y)
{
  return {origin_x + x, origin_y - y};
}

// ---------------------------------------------------------------------------
// 仲裁（纯函数）：只输出裁决与限速上限，不输出任何速度指令
// ---------------------------------------------------------------------------
enum class Verdict { NONE, SLOWDOWN, STOP };

struct ArbitrationConfig
{
  double speed_limit_max{0.5};      // 虚拟限速封顶（virtual_speed_limit_max）
  double stop_dist{0.90};           // 危险区停车距离（复用碰撞闸阈值）
  double slow_dist{1.40};           // 危险区减速距离
  double stop_hysteresis{0.25};     // 退出 STOP 滞环（复用碰撞闸滞环）
  double slow_hysteresis{0.20};     // 退出 SLOWDOWN 滞环
};

struct ArbitrationResult
{
  Verdict verdict{Verdict::NONE};
  double v_cap{std::numeric_limits<double>::infinity()};
  std::string detail;
};

// c.active=false → NONE（fail-open）。speed_limit → 限速裁决（与既有
// max_linear_vel 由调用方取 min）；danger_zone → 按“车到区边缘距离”复用
// stop_dist/slow_dist 滞环分级 STOP/SLOWDOWN。位姿无效时危险区不可评估 →
// NONE（fail-open，detail 注明），限速类不依赖位姿照常生效。
// level（info/warn/stop）为仿真端严重度标注，仅入诊断文案；分级判据统一
// 按距离，避免“level=stop 但车在区外远处”被一票急停。
inline ArbitrationResult arbitrateVirtual(
  const VirtualConstraint & c, const ArbitrationConfig & cfg,
  double v_base, bool pose_valid, double pose_x, double pose_y,
  double zone_cx, double zone_cy, bool stop_engaged, bool slow_engaged)
{
  ArbitrationResult r;
  if (!c.active) {
    return r;
  }
  char buf[192];
  if (c.type == "speed_limit") {
    r.v_cap = std::min(c.speed_limit_ms, cfg.speed_limit_max);
    r.verdict = Verdict::SLOWDOWN;
    std::snprintf(buf, sizeof(buf),
      "虚拟限速 %.2fm/s（level=%s，封顶 %.2fm/s）",
      r.v_cap, c.level.c_str(), cfg.speed_limit_max);
    r.detail = buf;
    return r;
  }
  if (c.type == "danger_zone" && c.has_zone) {
    if (!pose_valid) {
      r.detail = "虚拟危险区不可评估：定位无效/未就绪（fail-open 不介入）";
      return r;
    }
    const double dx = pose_x - zone_cx;
    const double dy = pose_y - zone_cy;
    const double edge_d = std::max(0.0, std::hypot(dx, dy) - c.zone_radius_m);
    const double stop_release = cfg.stop_dist + cfg.stop_hysteresis;
    const double slow_release = cfg.slow_dist + cfg.slow_hysteresis;
    if (edge_d < cfg.stop_dist || (stop_engaged && edge_d < stop_release)) {
      r.verdict = Verdict::STOP;
      std::snprintf(buf, sizeof(buf),
        "虚拟危险区边缘距离 %.2fm < 停车距离 %.2fm（level=%s）",
        edge_d, cfg.stop_dist, c.level.c_str());
      r.detail = buf;
      return r;
    }
    if (edge_d < cfg.slow_dist || (slow_engaged && edge_d < slow_release)) {
      const double span = std::max(cfg.slow_dist - cfg.stop_dist, 1e-6);
      double cap = v_base * (edge_d - cfg.stop_dist) / span;
      cap = std::max(cap, 0.0);
      cap = std::min(cap, cfg.speed_limit_max);
      r.verdict = Verdict::SLOWDOWN;
      r.v_cap = cap;
      std::snprintf(buf, sizeof(buf),
        "虚拟危险区边缘距离 %.2fm，限速 %.2fm/s（level=%s）",
        edge_d, cap, c.level.c_str());
      r.detail = buf;
      return r;
    }
  }
  return r;
}

}  // namespace virtual_guard
}  // namespace hunter_safety

#endif  // HUNTER_SAFETY_VIRTUAL_CONSTRAINT_HPP_
