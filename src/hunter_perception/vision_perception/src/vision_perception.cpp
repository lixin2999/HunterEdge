// Copyright 2026 HUNTER Development Team
// 视觉感知节点实现（文档 5.2：OpenCV-CUDA 预处理 + TensorRT 推理 + 深度投影）
#include "vision_perception/vision_perception.hpp"

#include <algorithm>
#include <cmath>
#include <exception>
#include <mutex>
#include <utility>

namespace vision_perception
{

namespace
{
// COCO 类名 → 文档 4.3.1 粗分类
std::string classifyName(int class_id)
{
  switch (class_id) {
    case 0: return "pedestrian";            // person
    case 2: case 5: case 7: return "car";   // car, bus, truck
    case 1: case 3: return "cyclist";       // bicycle, motorcycle
    default: return "obstacle";
  }
}

// sensor_msgs::Image → cv::Mat 转换（V0.0.68：替代 cv_bridge::toCvCopy）。
// 背景：系统 cv_bridge（/opt/ros/humble/lib/libcv_bridge.so）是预编译库，
// 其 ELF 依赖 libopencv_core.so.4.5d；而本节点按 /usr/local OpenCV 4.10.0（CUDA）
// 编译链接。只要继续链接 cv_bridge，进程内必然混链 4.10 与 4.5d 两套 OpenCV，
// cv::Mat 跨库传递会破坏不变量（matrix.cpp:246 setSize 断言，V0.0.67 已定位根因）。
// 本实现与 toCvCopy 语义等价（深拷贝、输出连续存储、rgb8→bgr8 走 cvtColor、
// step 行距正确处理），但全部符号落在 4.10 一套内；
// 不支持的目标/源编码组合返回空 Mat，由调用方走告警路径。
// msg->data 在回调生命周期内有效：先建零拷贝视图，再 clone/cvtColor 产出深拷贝。
cv::Mat imageMsgToMat(
  const sensor_msgs::msg::Image::SharedPtr & msg, const std::string & desired_encoding)
{
  // 元数据自洽兜底（回调入口的校验器已拦截异常帧，此处防御性复查）
  if (msg->data.size() < static_cast<uint64_t>(msg->step) * msg->height) {
    return {};
  }

  // 目标 BGR8：rgb8/bgr8 源（与 toCvCopy(msg, "bgr8") 语义一致）
  if (desired_encoding == "bgr8") {
    cv::Mat view(msg->height, msg->width, CV_8UC3, msg->data.data(), msg->step);
    if (msg->encoding == "bgr8") {
      return view.clone();
    }
    if (msg->encoding == "rgb8") {
      cv::Mat bgr;
      cv::cvtColor(view, bgr, cv::COLOR_RGB2BGR);
      return bgr;
    }
    return {};
  }

  // 目标 16UC1：16UC1/mono16 源内存布局等价，直接深拷贝（与 toCvCopy(msg, "16UC1") 一致）
  if (desired_encoding == "16UC1") {
    if (msg->encoding == "16UC1" || msg->encoding == "mono16") {
      cv::Mat view(msg->height, msg->width, CV_16UC1, msg->data.data(), msg->step);
      return view.clone();
    }
    // V0.2.13：真 SIL 下 sil_bridge 上行的是 CARLA 原始深度 32FC1（米制浮点），
    //   而本节点与实车 RealSense 一致只认 16UC1（毫米）。原实现遇到 32FC1 直接返回
    //   空 Mat → 日志只会反复刷「深度图未就绪/失效」，视觉 3D 定位全程不可用。
    //   这里就地换算（米→毫米）：NaN 置 0（否则会饱和成 65.535m 的假障碍），
    //   Inf 则由 convertTo 饱和到 65535 后被 max_depth（默认 10m）过滤。
    if (msg->encoding == "32FC1") {
      cv::Mat view(msg->height, msg->width, CV_32FC1, msg->data.data(), msg->step);
      cv::Mat clean = view.clone();
      cv::patchNaNs(clean, 0.0);
      cv::Mat mm;
      clean.convertTo(mm, CV_16UC1, 1000.0);   // convertTo 自带上限饱和
      return mm;
    }
    return {};
  }

  return {};
}
}  // namespace

VisionPerception::VisionPerception(const rclcpp::NodeOptions & options)
: rclcpp_lifecycle::LifecycleNode("vision_perception", options),
  depth_received_(false),
  last_color_time_(std::chrono::steady_clock::now()),
  last_publish_time_(0, 0, RCL_ROS_TIME)
{
  // 参数（模型路径、推理参数全部 yaml 化，文档 5.2.2）
  declare_parameter("color_topic", "/camera/camera/color/image_raw");
  declare_parameter("depth_topic", "/camera/camera/depth/image_rect_raw");
  declare_parameter("target_frame", "camera_color_optical_frame");
  declare_parameter("engine_path", "/data/models/yolov8n.engine");
  declare_parameter("input_width", 640);
  declare_parameter("input_height", 640);
  declare_parameter("conf_threshold", 0.25);
  declare_parameter("nms_threshold", 0.45);
  declare_parameter("fx", 615.0);   // D435 RGB 内参（默认，需标定）
  declare_parameter("fy", 615.0);
  declare_parameter("cx", 320.0);
  declare_parameter("cy", 240.0);
  declare_parameter("publish_rate", 15.0);
  declare_parameter("timeout", 0.5);
  declare_parameter("min_depth", 0.1);
  declare_parameter("max_depth", 10.0);
  declare_parameter("freespace_topic", "/perception/vision_freespace");
  declare_parameter("freespace_resolution", 0.2);
  declare_parameter("freespace_length", 40.0);
  declare_parameter("freespace_width", 30.0);
  declare_parameter("free_depth", 5.0);
}

VisionPerception::CallbackReturn
VisionPerception::on_configure(const rclcpp_lifecycle::State &)
{
  color_topic_ = get_parameter("color_topic").as_string();
  depth_topic_ = get_parameter("depth_topic").as_string();
  target_frame_ = get_parameter("target_frame").as_string();
  engine_path_ = get_parameter("engine_path").as_string();
  input_width_ = static_cast<int>(get_parameter("input_width").as_int());
  input_height_ = static_cast<int>(get_parameter("input_height").as_int());
  conf_threshold_ = static_cast<float>(get_parameter("conf_threshold").as_double());
  nms_threshold_ = static_cast<float>(get_parameter("nms_threshold").as_double());
  fx_ = get_parameter("fx").as_double();
  fy_ = get_parameter("fy").as_double();
  cx_ = get_parameter("cx").as_double();
  cy_ = get_parameter("cy").as_double();
  publish_rate_ = get_parameter("publish_rate").as_double();
  timeout_ = get_parameter("timeout").as_double();
  min_depth_ = get_parameter("min_depth").as_double();
  max_depth_ = get_parameter("max_depth").as_double();
  freespace_topic_ = get_parameter("freespace_topic").as_string();
  freespace_resolution_ = get_parameter("freespace_resolution").as_double();
  freespace_length_ = get_parameter("freespace_length").as_double();
  freespace_width_ = get_parameter("freespace_width").as_double();
  free_depth_ = get_parameter("free_depth").as_double();

  trt_.setThresholds(conf_threshold_, nms_threshold_);

  // 加载 TensorRT 引擎（文档 5.2.3：FP16）
  if (!trt_.loadEngine(engine_path_)) {
    RCLCPP_ERROR(get_logger(), "TensorRT 引擎加载失败: %s", engine_path_.c_str());
    return CallbackReturn::FAILURE;
  }

  objects_pub_ =
    create_publisher<hunter_msgs::msg::DetectedObjectArray>("/perception/vision_objects", 10);
  freespace_pub_ =
    create_publisher<nav_msgs::msg::OccupancyGrid>(freespace_topic_, 10);

  color_sub_ = create_subscription<sensor_msgs::msg::Image>(
    color_topic_, rclcpp::SensorDataQoS(),
    std::bind(&VisionPerception::colorCallback, this, std::placeholders::_1));
  depth_sub_ = create_subscription<sensor_msgs::msg::Image>(
    depth_topic_, rclcpp::SensorDataQoS(),
    std::bind(&VisionPerception::depthCallback, this, std::placeholders::_1));

  RCLCPP_INFO(get_logger(), "vision_perception 已配置：引擎=%s, 阈值=%.2f/%.2f",
    engine_path_.c_str(), conf_threshold_, nms_threshold_);
  return CallbackReturn::SUCCESS;
}

VisionPerception::CallbackReturn
VisionPerception::on_activate(const rclcpp_lifecycle::State &)
{
  objects_pub_->on_activate();
  freespace_pub_->on_activate();
  timeout_timer_ = create_wall_timer(
    std::chrono::milliseconds(1000),
    std::bind(&VisionPerception::checkTimeout, this));
  RCLCPP_INFO(get_logger(), "vision_perception 已激活，发布 /perception/vision_objects @ 15Hz");
  return CallbackReturn::SUCCESS;
}

VisionPerception::CallbackReturn
VisionPerception::on_deactivate(const rclcpp_lifecycle::State &)
{
  timeout_timer_.reset();
  objects_pub_->on_deactivate();
  freespace_pub_->on_deactivate();
  return CallbackReturn::SUCCESS;
}

VisionPerception::CallbackReturn
VisionPerception::on_cleanup(const rclcpp_lifecycle::State &)
{
  color_sub_.reset();
  depth_sub_.reset();
  objects_pub_.reset();
  freespace_pub_.reset();
  return CallbackReturn::SUCCESS;
}

VisionPerception::CallbackReturn
VisionPerception::on_shutdown(const rclcpp_lifecycle::State &)
{
  timeout_timer_.reset();
  return CallbackReturn::SUCCESS;
}

void VisionPerception::depthCallback(const sensor_msgs::msg::Image::SharedPtr msg)
{
  // 消息元数据校验：驱动切换 profile / USB 链路抖动瞬间可能发出损坏帧，
  // 直接转换会让 OpenCV 以非法（负）尺寸创建 Mat 并抛 cv::Exception。
  // width/height 必须设上限，且乘法用 64 位：uint32 乘法会回绕，
  // 超大损坏宽度（≥2^31）会把 step < width*3 判成 false 从而绕过校验，
  // 随后转换层以负 int 宽度构造 cv::Mat（原 cv_bridge 路径），触发
  // matrix.cpp:246 "(-215) s >= 0 in function 'setSize'"（现场日志已复现）
  constexpr uint32_t kMaxImageDim = 8192;
  if (!msg || msg->width == 0 || msg->height == 0 ||
    msg->width > kMaxImageDim || msg->height > kMaxImageDim ||
    msg->step < static_cast<uint64_t>(msg->width) * 2 ||
    msg->data.size() < static_cast<uint64_t>(msg->step) * msg->height)
  {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000,
      "深度图消息无效（width=%u height=%u step=%u data=%zu），跳过",
      msg ? msg->width : 0, msg ? msg->height : 0,
      msg ? msg->step : 0, msg ? msg->data.size() : 0);
    return;
  }

  std::lock_guard<std::mutex> lock(depth_mutex_);
  try {
    // 替代 cv_bridge::toCvCopy（进程内只保留一套 OpenCV 4.10.0，见 imageMsgToMat 注释）
    cv::Mat converted = imageMsgToMat(msg, "16UC1");
    if (converted.empty()) {
      // 编码不支持等转换失败：保留上一帧有效深度，不更新 depth_received_
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 5000, "深度图转换失败: %s", msg->encoding.c_str());
      return;
    }
    depth_img_ = std::move(converted);
    depth_received_ = true;
  } catch (const cv::Exception & e) {
    // OpenCV 异常只丢帧，不允许逃出回调导致节点 abort
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000, "深度图 OpenCV 异常（已跳过本帧）: %s", e.what());
  }
}

void VisionPerception::checkTimeout()
{
  const double elapsed =
    std::chrono::duration<double>(std::chrono::steady_clock::now() - last_color_time_).count();
  if (elapsed > timeout_) {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 2000,
      "彩色图像超时：%.2fs 未收到 %s（阈值 %.2fs）", elapsed, color_topic_.c_str(), timeout_);
  }
}

void VisionPerception::colorCallback(const sensor_msgs::msg::Image::SharedPtr msg)
{
  last_color_time_ = std::chrono::steady_clock::now();

  // 降采样到 publish_rate（彩色 30Hz → 15Hz）
  const rclcpp::Time now = msg->header.stamp;
  if ((now - last_publish_time_).seconds() < (1.0 / publish_rate_)) {
    return;
  }

  // 消息元数据校验：损坏帧（width/height/step/data 不自洽）直接转换会让
  // OpenCV 以非法（负）尺寸创建 Mat 并抛 cv::Exception。
  // 与深度回调相同：维度上限 + 64 位乘法，堵住 uint32 乘法回绕漏洞
  constexpr uint32_t kMaxImageDim = 8192;
  if (msg->width == 0 || msg->height == 0 ||
    msg->width > kMaxImageDim || msg->height > kMaxImageDim ||
    msg->step < static_cast<uint64_t>(msg->width) * 3 ||
    msg->data.size() < static_cast<uint64_t>(msg->step) * msg->height)
  {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000,
      "彩色图像消息无效（width=%u height=%u step=%u data=%zu encoding=%s），跳过",
      msg->width, msg->height, msg->step, msg->data.size(), msg->encoding.c_str());
    return;
  }

  // 帧处理全流程兜底：任何 OpenCV/标准异常都只丢弃当前帧，
  // 不允许异常逃出回调导致节点 abort（感知崩溃会连带触发整车故障降级）
  try {
    processColorFrame(msg, now);
  } catch (const cv::Exception & e) {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000,
      "OpenCV 异常，已跳过本帧（节点继续运行）: %s", e.what());
  } catch (const std::exception & e) {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000,
      "帧处理异常，已跳过本帧（节点继续运行）: %s", e.what());
  }
}

void VisionPerception::processColorFrame(
  const sensor_msgs::msg::Image::SharedPtr msg, const rclcpp::Time & now)
{
  // 1. Image → cv::Mat（替代 cv_bridge::toCvCopy，保证进程内单一 OpenCV 4.10.0）
  cv::Mat color;
  try {
    color = imageMsgToMat(msg, "bgr8");
  } catch (const cv::Exception & e) {
    RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 5000, "彩色图像转换失败: %s", e.what());
    return;
  }
  if (color.empty() || color.cols <= 0 || color.rows <= 0 || color.type() != CV_8UC3) {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000,
      "彩色图像无效，跳过本帧（width=%u height=%u encoding=%s）",
      msg->width, msg->height, msg->encoding.c_str());
    return;
  }

  // 2. TensorRT YOLOv8 推理（含预处理）
  std::vector<BBox2D> boxes;
  if (!trt_.infer(color, boxes)) {
    RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 5000, "TensorRT 推理失败");
    return;
  }

  // 3. 取深度图（线程安全）
  cv::Mat depth;
  {
    std::lock_guard<std::mutex> lock(depth_mutex_);
    if (!depth_received_ || depth_img_.empty() || depth_img_.cols <= 0 ||
      depth_img_.rows <= 0 || depth_img_.type() != CV_16UC1) {
      // 深度失效：降级告警，跳过本帧
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 5000, "深度图未就绪/失效，跳过本帧");
      return;
    }
    depth = depth_img_;
  }

  // 4. 2D→3D 投影（相机内参 + 深度图）
  std::vector<Detection3D> dets;
  dets.reserve(boxes.size());
  for (const auto & box : boxes) {
    Detection3D det;
    if (projectTo3D(box, depth, det, static_cast<int>(msg->width),
        static_cast<int>(msg->height)))
    {
      dets.push_back(det);
    }
  }

  // 5. 发布结果
  publishObjects(dets, msg->header.stamp);

  // 6. 发布视觉可行驶区域（文档 5.2.1 输出 freespace）
  nav_msgs::msg::OccupancyGrid grid;
  buildFreespace(dets, grid);
  grid.header.stamp = msg->header.stamp;
  freespace_pub_->publish(grid);

  last_publish_time_ = now;
}

bool VisionPerception::projectTo3D(
  const BBox2D & box, const cv::Mat & depth, Detection3D & det,
  int color_w, int color_h)
{
  if (depth.empty() || depth.type() != CV_16UC1 ||
    !std::isfinite(box.x1) || !std::isfinite(box.y1) ||
    !std::isfinite(box.x2) || !std::isfinite(box.y2) ||
    box.x2 <= box.x1 || box.y2 <= box.y1) {
    return false;
  }

  // 框中心像素坐标（**彩色图像口径**，与 fx_/fy_/cx_/cy_ 内参同一分辨率）
  const float u_c = (box.x1 + box.x2) / 2.0f;
  const float v_c = (box.y1 + box.y2) / 2.0f;

  // V0.2.13 深度图分辨率缩放：真 SIL 下 rgb 640×360 与 depth 1280×720 不同，
  //   直接拿彩色像素坐标索引深度图会取到左上四分之一象限的错像素（测距系统性偏小）。
  //   同分辨率时 sx=sy=1.0，实车路径零变化。
  const double sx = (color_w > 0) ? static_cast<double>(depth.cols) / color_w : 1.0;
  const double sy = (color_h > 0) ? static_cast<double>(depth.rows) / color_h : 1.0;
  const float u_d = static_cast<float>(u_c * sx);
  const float v_d = static_cast<float>(v_c * sy);

  // 边界检查（按深度图尺寸）
  if (u_d < 0 || u_d >= depth.cols || v_d < 0 || v_d >= depth.rows) {
    return false;
  }

  // 取深度（mm → m），16UC1
  const float d = static_cast<float>(depth.at<uint16_t>(
    static_cast<int>(v_d), static_cast<int>(u_d))) / 1000.0f;

  // 深度失效（超出有效范围）
  if (d < min_depth_ || d > max_depth_) {
    return false;
  }

  // 2D→3D 投影（针孔模型，光学坐标系：X右/Y下/Z前）——内参与像素坐标同为彩色口径
  det.x = static_cast<float>((u_c - cx_) * d / fx_);
  det.y = static_cast<float>((v_c - cy_) * d / fy_);
  det.z = d;

  // 尺寸近似（基于框像素尺寸 + 深度；框尺寸也是彩色像素，与内参同口径）
  const float w_pix = box.x2 - box.x1;
  const float h_pix = box.y2 - box.y1;
  det.width = static_cast<float>(w_pix * d / fx_);
  det.height = static_cast<float>(h_pix * d / fy_);
  det.length = det.width;  // 近似

  det.confidence = box.confidence;
  det.class_id = box.class_id;
  return true;
}

void VisionPerception::publishObjects(
  const std::vector<Detection3D> & dets, const rclcpp::Time & stamp)
{
  hunter_msgs::msg::DetectedObjectArray arr;
  arr.header.stamp = stamp;
  arr.header.frame_id = target_frame_;  // camera_color_optical_frame

  for (const auto & det : dets) {
    hunter_msgs::msg::DetectedObject obj;
    obj.header = arr.header;
    obj.class_name = classifyName(det.class_id);
    obj.confidence = det.confidence;
    obj.pose.position.x = det.x;
    obj.pose.position.y = det.y;
    obj.pose.position.z = det.z;
    obj.dimensions.x = det.length;
    obj.dimensions.y = det.width;
    obj.dimensions.z = det.height;
    arr.objects.push_back(obj);
  }

  objects_pub_->publish(arr);
}

void VisionPerception::buildFreespace(
  const std::vector<Detection3D> & dets, nav_msgs::msg::OccupancyGrid & grid)
{
  // 视觉可行驶区域（光学坐标系：Z前/X右），车前 z∈[0,length]，左右 x∈[-width/2, width/2]
  const int width = static_cast<int>(freespace_length_ / freespace_resolution_);
  const int height = static_cast<int>(freespace_width_ / freespace_resolution_);

  grid.header.frame_id = target_frame_;  // camera_color_optical_frame
  grid.info.resolution = freespace_resolution_;
  grid.info.width = width;
  grid.info.height = height;
  grid.info.origin.position.x = -freespace_width_ / 2.0;
  grid.info.origin.position.y = 0.0;
  grid.info.origin.position.z = 0.0;
  grid.info.origin.orientation.w = 1.0;

  // 初始化：自由空间 0（文档 6.5）
  grid.data.assign(static_cast<size_t>(width) * height, 0);

  // 检测目标投影为占用 100（膨胀由参数 free_depth 示意，此处以目标包围盒标记）
  for (const auto & det : dets) {
    if (det.z <= 0.0f || det.z > free_depth_) {
      continue;
    }
    const double half_l = det.length / 2.0;
    const double half_w = det.width / 2.0;
    const int gz_min = std::max(0, static_cast<int>((det.z - half_l) / freespace_resolution_));
    const int gz_max =
      std::min(width - 1, static_cast<int>((det.z + half_l) / freespace_resolution_));
    const int gx_min = std::max(0, static_cast<int>(
      (det.x - half_w + freespace_width_ / 2.0) / freespace_resolution_));
    const int gx_max = std::min(height - 1, static_cast<int>(
      (det.x + half_w + freespace_width_ / 2.0) / freespace_resolution_));
    for (int gx = gx_min; gx <= gx_max; ++gx) {
      for (int gz = gz_min; gz <= gz_max; ++gz) {
        grid.data[static_cast<size_t>(gx) * width + gz] = 100;
      }
    }
  }
}

}  // namespace vision_perception


