#include <opencv2/calib3d.hpp>
#include <opencv2/core.hpp>

#include <cstdint>

// This is an optional acceleration for the tested pair of OpenCV runtimes.
// Other builds omit the symbol and retain the Python matcher in both directions.
#if defined(__linux__) && defined(__x86_64__) && CV_VERSION_MAJOR == 4 && CV_VERSION_MINOR == 6
extern "C" int imaging_sgbm_reverse(const uint8_t* left, const uint8_t* right, int width, int height,
                                    int start, int span, int block, int p1_factor, int p2_factor,
                                    int uniqueness_ratio, int16_t* output) {
    if (!left || !right || !output || width < 1 || height < 1 || start < 0 || span < 16 ||
        span % 16 || uniqueness_ratio < 0 || uniqueness_ratio >= 100)
        return 0;
    try {
        const int pad = start + span;
        auto mirror_and_pad = [&](const uint8_t* data) {
            cv::Mat source(height, width, CV_8UC1, const_cast<uint8_t*>(data));
            cv::Mat flipped, padded;
            cv::flip(source, flipped, 1);
            cv::copyMakeBorder(flipped, padded, 0, 0, pad, 0, cv::BORDER_REPLICATE);
            return padded;
        };
        // Keep these parameters in sync with _bidirectional in precision_stereo.py.
        auto matcher = cv::StereoSGBM::create(start, span, block, p1_factor * block * block,
            p2_factor * block * block, 1, 31, uniqueness_ratio, 48, 2, cv::StereoSGBM::MODE_SGBM_3WAY);
        cv::Mat disp, result(height, width, CV_16SC1, output);
        matcher->compute(mirror_and_pad(right), mirror_and_pad(left), disp);
        cv::flip(disp.colRange(pad, disp.cols), result, 1);
        return 1;
    } catch (const std::exception&) {
        return 0;
    }
}
#endif
