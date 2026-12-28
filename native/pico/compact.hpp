#pragma once
#include <opencv2/core.hpp>

namespace pico {
// Inputs are synchronized, rectified Y8. count and output disparity use full resolution pixels.
// Returns CV_32FC1 disparity, invalid = 0. reference_ms measures four-path SGM.
cv::Mat compact(const cv::Mat &left, const cv::Mat &right, int count, double fb, double &reference_ms);
} // namespace pico
