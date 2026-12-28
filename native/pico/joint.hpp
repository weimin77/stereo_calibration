#pragma once

#include "detail/stereo/stereo.hpp"
#include <opencv2/core/mat.hpp>

namespace pico {

stereo::Params accuracy(int count);

// All four inputs are rectified CV_8UC1. The high pair uses the same field of
// view, with pixel centres aligned to the output grid. fb is in output px*m.
// Returns CV_32FC1 disparity in output pixels, with zero for invalid points.
cv::Mat joint(const cv::Mat &left, const cv::Mat &right, const cv::Mat &highLeft, const cv::Mat &highRight,
              int count, double fb, double &reference_ms, double &sgbm_ms);

} // namespace pico
