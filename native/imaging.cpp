// C ABI for the stereo_vision operators. One rectifier is reused per calibration and output size.
#include "sv_calibration.hpp"
#include "sv_config.hpp"
#include "sv_depth.hpp"
#include "sv_pointcloud.hpp"
#include "sv_rectify.hpp"
#include "sv_sgbm.hpp"
#include "sv_stereo.hpp"
#ifdef SV_HAS_RGB_NEAR
#include "sv_rgb_near.hpp"
#endif
#include <opencv2/calib3d.hpp>
#include <opencv2/imgproc.hpp>
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <limits>
#include <memory>
#include <stdexcept>

namespace {
struct Imaging {
    sv::Config accuracy;
    std::unique_ptr<sv::Config> sgbm_detail;
    std::unique_ptr<sv::Config> tuned;
    sv::Rectifier rectifier;
    sv::Calibration calib;
    cv::Mat maps[2][2];
    sv::Image left, right;
    sv::Image gray_left, gray_right;
    sv::RectifiedPair pair;
    sv::DisparityImage disparity;
    sv::DepthImage depth;
    sv::PointCloud cloud;
#ifdef SV_HAS_RGB_NEAR
    sv::RgbNearHistory history;
    bool live = false;
#endif
};

void check(bool ok, const std::string& message) {
    if (!ok) throw std::runtime_error(message);
}

// Only the matching inputs are modified. Keep the rectified BGR pair for RGB reprojection.
void prepare_matching_pair(Imaging& ctx, bool local_contrast) {
    const auto& pair = ctx.pair;
    sv::image_to_gray(pair.left, ctx.gray_left);
    sv::image_to_gray(pair.right, ctx.gray_right);
    const cv::Size size(pair.left.width, pair.left.height);
    cv::Mat left(size, CV_8U, ctx.gray_left.data.data());
    cv::Mat right(size, CV_8U, ctx.gray_right.data.data());
    cv::Mat mask(size, CV_8U, ctx.pair.valid_mask.data());
    // Limit the influence of highlights and the gain difference caused by occlusion.
    auto level = [&](const cv::Mat& gray) {
        return std::max(1.0, cv::mean(cv::min(gray, 180), mask)[0]);
    };
    const double l = level(left), r = level(right);
    const double gain = std::clamp(std::sqrt(r / l), 1.0 / 1.12, 1.12);
    const double gamma = std::clamp(std::log(std::sqrt(l * r) / 255.0) / std::log(90.0 / 255.0), 1.0, 1.12);
    auto enhance = [&](cv::Mat gray, double balance) {
        cv::Mat lut(1, 256, CV_8U), smooth;
        for (int i = 0; i < 256; ++i) {
            const double value = std::min(1.0, i * balance / 255.0);
            lut.at<uint8_t>(i) = cv::saturate_cast<uint8_t>(255.0 * std::pow(value, 1.0 / gamma));
        }
        cv::bilateralFilter(gray, smooth, 5, 9, 1.5);
        cv::LUT(smooth, lut, gray);
        // The real-time SGBM preset already applies CLAHE internally.
        if (local_contrast) {
            cv::GaussianBlur(gray, smooth, cv::Size(9, 9), 2.0);
            cv::addWeighted(gray, 1.08, smooth, -0.08, 0, gray);
        }
        gray.setTo(0, mask == 0);
    };
    enhance(left, gain);
    enhance(right, 1.0 / gain);
}

void rectify(Imaging* ctx, const uint8_t* left, const uint8_t* right) {
    const size_t bytes = size_t(ctx->left.width) * ctx->left.height * 3;
    ctx->left.data.assign(left, left + bytes);
    ctx->right.data.assign(right, right + bytes);
    auto& pair = ctx->pair;
    std::string reason;
    check(ctx->rectifier.apply(ctx->left, ctx->right, pair, &reason), reason);
}

void project(Imaging* ctx, double min_m, double max_m, float* xyz, uint8_t* bgr) {
    const auto& g = ctx->rectifier.geometry();
    const auto& pair = ctx->pair;
    std::string reason;
    check(sv::depth_from_disparity(ctx->disparity, g, min_m, max_m, ctx->depth, &reason), reason);
    // Keep invalid pixels so XYZ and rectified colour share exactly the same pixel indices.
    check(sv::pointcloud_from_depth(ctx->depth, g, true, ctx->cloud, &reason), reason);
    const size_t pixels = size_t(g.width) * g.height;
    check(ctx->cloud.points.size() == pixels && pair.left.data.size() == pixels * 3,
          "unexpected output layout");
    std::memcpy(bgr, pair.left.data.data(), pixels * 3);
    for (size_t i = 0; i < pixels; ++i) {
        const auto& p = ctx->cloud.points[i];
        if (p.z > 0 && std::isfinite(p.x) && std::isfinite(p.y) && std::isfinite(p.z)) {
            xyz[3*i] = p.x;
            xyz[3*i+1] = p.y;
            xyz[3*i+2] = p.z;
        } else {
            xyz[3*i] = xyz[3*i+1] = xyz[3*i+2] = 0;
        }
    }
}
}

extern "C" void* imaging_open_profile(const char* path, const char* profile, int width, int height,
                                      int out_width, int out_height, double alpha, char* error) {
    try {
        auto ctx = std::make_unique<Imaging>();
        auto& calib = ctx->calib;
        std::string reason;
        check(sv::config_load(profile, ctx->accuracy, &reason), reason);
        // The longer baseline here requires a larger matching workspace than the D405.
        ctx->accuracy.stereo.memory_limit_mib = 256;
        check(sv::calibration_load_stereo(path, calib, &reason), reason);
        sv::RectifyOptions options;
        options.alpha = alpha;
        options.crop_to_common_roi = false;
        options.new_width = out_width;
        options.new_height = out_height;
        check(ctx->rectifier.prepare(calib, width, height, options, &reason), reason);
        ctx->left = {width, height, 3, {}};
        ctx->right = ctx->left;
        return ctx.release();
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return nullptr;
    }
}

extern "C" void imaging_close(Imaging* ctx) { delete ctx; }

// Match parameters can change without rebuilding the camera rectification maps.
// A null path restores the built-in preset, including fast SGBM's image-based window.
extern "C" int imaging_set_profile(Imaging* ctx, const char* path, char* error) {
    try {
        if (!path) {
            ctx->tuned.reset();
            return 1;
        }
        auto config = std::make_unique<sv::Config>();
        std::string reason;
        check(sv::config_load(path, *config, &reason), reason);
        if (!config->warnings.empty()) throw std::runtime_error(config->warnings.front());
        config->stereo.memory_limit_mib = ctx->accuracy.stereo.memory_limit_mib;
        ctx->tuned = std::move(config);
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

// Load the optional preset once per rectifier, without changing the other matchers.
extern "C" int imaging_load_sgbm_detail(Imaging* ctx, const char* profile, char* error) {
    try {
        if (ctx->sgbm_detail) return 1;
        auto config = std::make_unique<sv::Config>();
        std::string reason;
        check(sv::config_load(profile, *config, &reason), reason);
        check(config->matcher_backend == "sgbm" && config->profile == "detail" &&
              config->matcher.mode == sv::SgbmMode::Hh && config->warnings.empty(),
              "expected SGBM detail (HH) profile");
        ctx->sgbm_detail = std::move(config);
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

#ifdef SV_HAS_RGB_NEAR
extern "C" void imaging_rgb_near_stream(Imaging* ctx, int live, int continuous) {
    ctx->live = live != 0;
    if (!ctx->live || !continuous) ctx->history = {};
}
#endif

// Distinct ABI symbol: callers using the old int16 buffer must never bind to this function.
extern "C" int imaging_run_isp_f32_m(Imaging* ctx, const uint8_t* left, const uint8_t* right, int matcher,
                                     int match_isp, float* xyz, uint8_t* bgr, char* error) {
    try {
        // ABI values: SGBM fast (0), Stereo (1), RGB near (2), SGBM detail (3).
        check(matcher >= 0 && matcher <= 3, "unsupported matcher");
        check(matcher != 3 || ctx->sgbm_detail, "SGBM detail profile not loaded");
        const bool use_profile = matcher != 0;
        rectify(ctx, left, right);
        auto& pair = ctx->pair;
        std::string reason;
        const auto& g = ctx->rectifier.geometry();
        const auto& cfg = ctx->tuned ? *ctx->tuned : (matcher == 3 ? *ctx->sgbm_detail : ctx->accuracy);
        if (match_isp) prepare_matching_pair(*ctx, use_profile);
        const auto& match_left = match_isp ? ctx->gray_left : pair.left;
        const auto& match_right = match_isp ? ctx->gray_right : pair.right;
        if (use_profile) {
            sv::SgbmParams window;
            check(sv::config_resolve_window(g, cfg, window, &reason), reason);
            check(window.num_disparities < g.width && window.min_disparity <= g.width - window.num_disparities,
                  "视差搜索范围超过输出宽度，请增大匹配近限或减小视差范围");
            if (matcher == 1) {
                sv::Image confidence;
                check(sv::stereo_compute(match_left, match_right, pair.valid_mask, window.min_disparity,
                                         window.num_disparities, cfg.stereo, ctx->disparity, confidence, &reason), reason);
            } else if (matcher == 3) {
                check(sv::sgbm_compute(match_left, match_right, pair.valid_mask, window,
                                       ctx->disparity, &reason), reason);
            } else {
#ifdef SV_HAS_RGB_NEAR
                check(sv::rgb_near_compute(match_left, match_right, pair.valid_mask, window.min_disparity,
                                           window.num_disparities, ctx->disparity, &reason,
                                           ctx->live ? &ctx->history : nullptr), reason);
#else
                throw std::runtime_error("RGB near-field matching is unavailable in this build");
#endif
            }
        } else {
            sv::SgbmParams params;
            if (ctx->tuned) {
                params = cfg.matcher;
            } else {
                params.mode = sv::SgbmMode::ThreeWay;
                params.clahe = true;
            }
            if (!params.num_disparities)
                params.num_disparities = std::min(g.width / 2, g.height - params.block_size - 1) / 16 * 16;
            check(sv::sgbm_compute(match_left, match_right, pair.valid_mask, params,
                                   ctx->disparity, &reason), reason);
        }
        const bool fast_default = !use_profile && !ctx->tuned;
        project(ctx, fast_default ? 0.01 : cfg.depth_min_m, fast_default ? 30.0 : cfg.depth_max_m, xyz, bgr);
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

// Return the matching inputs while preserving the unmodified BGR pair for project().
extern "C" int imaging_rectify_gray(Imaging* ctx, const uint8_t* left, const uint8_t* right,
                                    int match_isp, uint8_t* first, uint8_t* second, double* fb, char* error) {
    try {
        rectify(ctx, left, right);
        const auto& g = ctx->rectifier.geometry();
        *fb = g.focal_baseline;
        if (match_isp) {
            prepare_matching_pair(*ctx, true);
        } else {
            sv::image_to_gray(ctx->pair.left, ctx->gray_left);
            sv::image_to_gray(ctx->pair.right, ctx->gray_right);
        }
        const size_t bytes = size_t(g.width)*g.height;
        check(ctx->gray_left.data.size() == bytes && ctx->gray_right.data.size() == bytes,
              "unexpected gray input layout");
        std::memcpy(first, ctx->gray_left.data.data(), bytes);
        std::memcpy(second, ctx->gray_right.data.data(), bytes);
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

#ifndef STEREO_CLASSIC_ONLY
// The caller holds the imaging lock across both steps so the geometry and RGB pair stay in sync.
extern "C" int imaging_rectify_ffs(Imaging* ctx, const uint8_t* left, const uint8_t* right,
                                   int match_isp, uint8_t* first, uint8_t* second, char* error) {
    try {
        rectify(ctx, left, right);
        const auto& g = ctx->rectifier.geometry();
        const size_t bytes = size_t(g.width) * g.height * 3;
        const auto& pair = ctx->pair;
        check(pair.left.data.size() == bytes && pair.right.data.size() == bytes, "unexpected input layout");
        if (match_isp) {
            prepare_matching_pair(*ctx, true);
            const cv::Size size(g.width, g.height);
            cv::cvtColor(cv::Mat(size, CV_8U, ctx->gray_left.data.data()),
                         cv::Mat(size, CV_8UC3, first), cv::COLOR_GRAY2BGR);
            cv::cvtColor(cv::Mat(size, CV_8U, ctx->gray_right.data.data()),
                         cv::Mat(size, CV_8UC3, second), cv::COLOR_GRAY2BGR);
        } else {
            std::memcpy(first, pair.left.data.data(), bytes);
            std::memcpy(second, pair.right.data.data(), bytes);
        }
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

#endif

// Resample the original sensor pixels onto a denser grid of the SAME rectified camera.
// Running stereoRectify at a different output size would change the field of view.
extern "C" int imaging_rectify_precision(Imaging* ctx, const uint8_t* left, const uint8_t* right,
                                          int width, int height, uint8_t* first, uint8_t* second,
                                          double* geometry, char* error) {
    try {
        const auto& g = ctx->rectifier.geometry();
        const auto& c = ctx->calib;
        check(c.has_rectification && width >= g.width && height >= g.height &&
              width <= 2*g.width && height <= 2*g.height, "invalid precision grid");
        // Keep the original accuracy input intact for an independent disparity estimate.
        rectify(ctx, left, right);
        const cv::Size size(width, height);
        const double sx = double(width) / g.width, sy = double(height) / g.height;
        const cv::Matx33d camera(g.fx*sx, 0., (g.cx+.5)*sx-.5,
                                0., g.fy*sy, (g.cy+.5)*sy-.5, 0., 0., 1.);
        for (int i = 0; i < 2; ++i) {
            auto& maps = ctx->maps[i];
            if (maps[0].size() != size) {
                const auto& k = i ? c.m2 : c.m1;
                const auto& r = i ? c.r2 : c.r1;
                cv::initUndistortRectifyMap(cv::Matx33d(k.data()), cv::Mat(i ? c.d2 : c.d1),
                    cv::Matx33d(r.data()), camera, size, CV_16SC2, maps[0], maps[1]);
            }
            cv::Mat src(ctx->left.height, ctx->left.width, CV_8UC3, const_cast<uint8_t*>(i ? right : left));
            cv::Mat filtered, dst(size, CV_8UC3, i ? second : first);
            const double ratio = double(src.cols) / width;
            if (ratio > 1.1) {
                cv::GaussianBlur(src, filtered, cv::Size(), .4 * std::sqrt(ratio*ratio - 1.));
            }
            cv::remap(filtered.empty() ? src : filtered, dst, maps[0], maps[1], cv::INTER_LINEAR);
        }
        geometry[0] = g.fx;
        geometry[1] = g.fy;
        geometry[2] = g.cx;
        geometry[3] = g.cy;
        geometry[4] = g.focal_baseline;
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

// Use the same Stereo parameters as the accuracy preset, with the search window
// shared with the finer SGBM estimate. Do not round-trip through depth.
extern "C" int imaging_precision_reference(Imaging* ctx, int low, int count, float* disp, char* error) {
    try {
        const auto& pair = ctx->pair;
        sv::Image confidence;
        std::string reason;
#ifdef SV_HAS_PRECISION_AVX2
        auto compute = sv::stereo_compute_precision;
#else
        auto compute = sv::stereo_compute;
#endif
        check(compute(pair.left, pair.right, pair.valid_mask, low, count,
                      ctx->accuracy.stereo, ctx->disparity, confidence, &reason), reason);
        const auto& values = ctx->disparity.data;
        check(values.size() == pair.valid_mask.size(), "unexpected reference disparity size");
        std::transform(values.begin(), values.end(), disp, [](float d) {
            return d > 0 && std::isfinite(d) ? d : 0.f;
        });
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

extern "C" int imaging_reproject_disparity(Imaging* ctx, const float* disp, double min_m, double max_m,
                                           float* xyz, uint8_t* bgr, char* error) {
    try {
        const auto& g = ctx->rectifier.geometry();
        const auto& mask = ctx->pair.valid_mask;
        const size_t n = size_t(g.width) * g.height;
        check(mask.size() == n, "missing rectified pair");
        auto& out = ctx->disparity;
        out.width = g.width;
        out.height = g.height;
        out.data.resize(n);
        // Dense predictions may extend outside the overlap of the two cameras.
        for (size_t i = 0; i < n; ++i) {
            const float d = disp[i];
            const bool valid = mask[i] && d > 0 && d <= i % g.width && mask[i - std::lround(d)];
            out.data[i] = valid ? d : std::numeric_limits<float>::quiet_NaN();
        }
        project(ctx, min_m, max_m, xyz, bgr);
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}

#ifndef STEREO_CLASSIC_ONLY
extern "C" int imaging_reproject_ffs(Imaging* ctx, const float* disp, double min_m, double max_m,
                                     float* xyz, uint8_t* bgr, char* error) {
    return imaging_reproject_disparity(ctx, disp, min_m, max_m, xyz, bgr, error);
}
#endif
