// Single-frame counterpart of app/precision_stereo.py. Run both matchers
// sequentially so their large workspaces do not coexist on the target.
#include "joint.hpp"
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <opencv2/calib3d.hpp>
#include <opencv2/imgproc.hpp>

namespace pico {

stereo::Params accuracy(int count) {
    // Effective values after applying profiles.accuracy in d405_oven3.json.
    stereo::Params p;
    p.num_disp = count;
    p.box = 5;
    p.paths = 5;
    p.bt_weight = 1;
    p.census_weight = 0;
    p.directional_bt = true;
    p.equiangular_subpixel = true;
    p.gradient_clip = 8;
    p.gradient_scale = 6;
    p.p1 = 32;
    p.p2 = 512;
    p.uniqueness_pct = 5;
    p.min_texture = 0;
    p.lr_fuse = 2;
    p.local_subpixel = 1;
    p.median_filter = 1;
    p.smooth_radius = 5;
    p.smooth_gate = 1.6f;
    p.smooth_guide = 48;
    p.check_radius = 8;
    p.check_corr = .25f;
    p.check_var = .5f;
    p.plane_radius = 3;
    p.recover_radius = 5;
    return p;
}

namespace {
using Clock = std::chrono::steady_clock;
using Plane = cv::Mat1f;

stereo::Image image(const cv::Mat &gray) {
    stereo::Image out{gray.cols, gray.rows, std::vector<uint8_t>(gray.total())};
    cv::Mat dst(gray.size(), CV_8U, out.pixels.data());
    gray.copyTo(dst);
    return out;
}

Plane reference(const cv::Mat &left, const cv::Mat &right, int count) {
    const auto result = stereo::match(image(left), image(right), accuracy(count));
    Plane out(left.size());
    std::transform(result.disparity.begin(), result.disparity.end(), out.ptr<float>(),
                   [](float d) { return d > 0 && std::isfinite(d) ? d : 0.f; });
    return out;
}

// Keep the full fractional coordinate used by OpenCV 5 float remapping.
// OpenCV 4's remap would round to a 1/32 px grid on the target.
inline float linear(const float *row, int width, float x) {
    const int ix = cvFloor(x);
    const float f = x - ix;
    const float a = unsigned(ix) < unsigned(width) ? row[ix] : 0.f;
    const float b = unsigned(ix + 1) < unsigned(width) ? row[ix + 1] : 0.f;
    return a * (1.f - f) + b * f;
}

Plane sgbm(const cv::Mat &left, const cv::Mat &right, cv::Size size, int count) {
    const double factor = std::min(1.5, double(left.cols) / size.width);
    const cv::Size fine(cvRound(size.width * factor), cvRound(size.height * factor));
    const double scale = double(fine.width) / size.width;
    const int span = int(std::ceil(count * scale / 16)) * 16;
    auto clahe = cv::createCLAHE(2., {8, 8});
    cv::Mat l, r;
    cv::resize(left, l, fine, 0, 0, cv::INTER_AREA);
    cv::resize(right, r, fine, 0, 0, cv::INTER_AREA);
    clahe->apply(l, l);
    clahe->apply(r, r);
    auto matcher = cv::StereoSGBM::create(0, span, 3, 72, 648, 1, 31, 4, 48, 2, cv::StereoSGBM::MODE_SGBM_3WAY);
    auto disparity = [&](const cv::Mat &a, const cv::Mat &b) {
        cv::Mat pa, pb, raw;
        cv::copyMakeBorder(a, pa, 0, 0, span, 0, cv::BORDER_REPLICATE);
        cv::copyMakeBorder(b, pb, 0, 0, span, 0, cv::BORDER_REPLICATE);
        matcher->compute(pa, pb, raw);
        Plane d;
        raw.colRange(span, raw.cols).convertTo(d, CV_32F, 1. / 16);
        cv::max(d, 0, d);
        return d;
    };
    Plane d = disparity(l, r);
    cv::flip(l, l, 1);
    cv::flip(r, r, 1);
    Plane rev = disparity(r, l);
    cv::flip(rev, rev, 1);
    for (int y = 0; y < d.rows; ++y) {
        const float *back = rev[y];
        float *row = d[y];
        for (int x = 0; x < d.cols; ++x) {
            const float u = row[x];
            row[x] = 0;
            if (u <= 0 || u > x)
                continue;
            float v = linear(back, d.cols, x - u);
            const float nearest = back[cvRound(x - u)];
            if (std::abs(v - nearest) >= .7f)
                v = nearest;
            if (v > 0 && std::abs(u - v) <= float(1.2 * scale))
                row[x] = (u + v) * float(.5 / scale);
        }
    }
    Plane mean, nearest;
    cv::resize(d, mean, size, 0, 0, cv::INTER_AREA);
    cv::resize(d, nearest, size, 0, 0, cv::INTER_NEAREST_EXACT);
    for (size_t i = 0, n = mean.total(); i < n; ++i)
        if (std::abs(mean(i) - nearest(i)) >= 1.f)
            mean(i) = nearest(i);
    return mean;
}

void average(Plane &src, int radius) {
    const int n = 2 * radius + 1;
    cv::boxFilter(src, src, -1, {n, n}, {-1, -1}, true, cv::BORDER_CONSTANT);
}

// Local least-squares fit. Compute moments with the same floating-point
// accumulation and zero border as the workstation's two window sizes.
Plane fit(const Plane &d, const Plane &weight, int radius, float tolerance) {
    Plane mass = weight.clone();
    std::array<Plane, 9> m;
    for (auto &item : m)
        item.create(d.size());
    for (int y = 0; y < d.rows; ++y) {
        for (int x = 0; x < d.cols; ++x) {
            const float w = weight(y, x), z = d(y, x);
            m[0](y, x) = x * w;
            m[1](y, x) = y * w;
            m[2](y, x) = z * w;
            m[3](y, x) = (x * x) * w;
            m[4](y, x) = (y * y) * w;
            m[5](y, x) = (x * y) * w;
            m[6](y, x) = x * z * w;
            m[7](y, x) = y * z * w;
            m[8](y, x) = z * z * w;
        }
    }
    average(mass, radius);
    cv::max(mass, 1e-5, mass);
    for (auto &item : m) {
        average(item, radius);
        cv::divide(item, mass, item);
    }
    Plane out(d.size(), 0.f);
    for (size_t i = 0, n = d.total(); i < n; ++i) {
        if (mass(i) < .35f)
            continue;
        const float u = m[0](i), v = m[1](i), z = m[2](i);
        const float xx = m[3](i) - u * u + .125f, yy = m[4](i) - v * v + .125f, xy = m[5](i) - u * v;
        const float xz = m[6](i) - u * z, yz = m[7](i) - v * z;
        const float det = std::max(xx * yy - xy * xy, .001f);
        const float a = (yy * xz - xy * yz) / det, b = (xx * yz - xy * xz) / det;
        const float residual = m[8](i) - z * z - a * xz - b * yz;
        if (residual < tolerance * tolerance && a * a + b * b < .36f)
            out(i) = std::max(0.f, z + a * (float(i % d.cols) - u) + b * (float(i / d.cols) - v));
    }
    return out;
}

Plane surface(const Plane &fine, const Plane &coarse) {
    Plane d(fine.size()), weight(fine.size());
    const size_t n = d.total();
    for (size_t i = 0; i < n; ++i) {
        d(i) = fine(i) > 0 ? fine(i) : coarse(i);
        weight(i) = d(i) > 0;
    }
    Plane local = fit(d, weight, 3, .85f);
    for (size_t i = 0; i < n; ++i)
        weight(i) = local(i) > 0 && d(i) > 0 && std::abs(local(i) - d(i)) < 1.25f;
    Plane wide = fit(d, weight, 9, .7f);
    for (size_t i = 0; i < n; ++i) {
        const float z = wide(i) > 0 && std::abs(wide(i) - local(i)) < 1.f ? wide(i) : local(i);
        if (z > 0 && (d(i) == 0 || std::abs(d(i) - z) < 1.4f))
            d(i) = z;
    }
    return d;
}

Plane normalizeGray(const cv::Mat &gray, int width) {
    Plane v, mean, square;
    gray.convertTo(v, CV_32F);
    cv::blur(v, mean, {width, width});
    cv::blur(v.mul(v), square, {width, width});
    for (size_t i = 0, n = v.total(); i < n; ++i) {
        const float variance = std::max(0.f, square(i) - mean(i) * mean(i));
        v(i) = (v(i) - mean(i)) / std::sqrt(variance + 36.f);
    }
    return v;
}

// Accumulate products on the dense grid, reduce each to output resolution
// immediately and reuse the dense scratch buffer.
Plane photometric(Plane &d, const cv::Mat &left, const cv::Mat &right) {
    const double scale = double(left.cols) / d.cols;
    const int window = 2 * cvRound(5 * scale) + 1;
    Plane l = normalizeGray(left, window), r = normalizeGray(right, window), grad;
    cv::Sobel(r, grad, CV_32F, 1, 0, 3, .125);
    Plane valid, warped, slope;
    cv::resize(d, valid, left.size(), 0, 0, cv::INTER_NEAREST);
    cv::resize(d, warped, left.size());
    slope.create(left.size());
    for (int y = 0; y < left.rows; ++y) {
        for (int x = 0; x < left.cols; ++x) {
            const float nearest = valid(y, x), high = warped(y, x);
            const float shift = (std::abs(high - nearest) > .7f ? nearest : high) * float(scale);
            valid(y, x) = shift > 0 && nearest > 0 && shift <= x;
            warped(y, x) = linear(r[y], left.cols, x - shift);
            slope(y, x) = linear(grad[y], left.cols, x - shift);
        }
    }
    grad.release();
    auto aggregate = [&](const Plane &values) {
        Plane out;
        cv::multiply(valid, values, r);
        cv::resize(r, out, d.size(), 0, 0, cv::INTER_AREA);
        average(out, 4);
        return out;
    };
    Plane l2 = aggregate(l.mul(l)), r2 = aggregate(warped.mul(warped));
    Plane corr = aggregate(l.mul(warped));
    Plane numerator = aggregate(slope.mul(warped - l)), denominator = aggregate(slope.mul(slope));
    Plane mass;
    cv::resize(valid, mass, d.size(), 0, 0, cv::INTER_AREA);
    average(mass, 4);
    for (size_t i = 0, n = d.total(); i < n; ++i) {
        corr(i) /= std::sqrt(l2(i) * r2(i) + 1e-5f);
        if (d(i) > 0 && corr(i) > .2f) {
            const float delta = numerator(i) / (denominator(i) + .008f * mass(i) + .0001f);
            d(i) += std::clamp(delta * float(.9 / scale), -.35f, .35f);
        }
        if (std::min(l2(i), r2(i)) <= .005f)
            corr(i) = 0;
    }
    Plane median;
    cv::medianBlur(d, median, 5);
    for (size_t i = 0, n = d.total(); i < n; ++i)
        if (median(i) > 0 && d(i) > 0 && std::abs(median(i) - d(i)) < .7f)
            d(i) = median(i);
    return corr;
}

void validate(Plane &d, const Plane &fine, const Plane &coarse, const Plane &corr, const cv::Mat &left,
              const cv::Mat &right, int count, double fb) {
    cv::Mat gray;
    cv::resize(left, gray, d.size(), 0, 0, cv::INTER_AREA);
    const Plane l = normalizeGray(gray, 15);
    cv::resize(right, gray, d.size(), 0, 0, cv::INTER_AREA);
    const Plane r = normalizeGray(gray, 15);
    Plane l2(d.size()), agree(d.size());
    const size_t n = d.total();
    for (size_t i = 0; i < n; ++i) {
        l2(i) = d(i) > 0 ? l(i) * l(i) : 0.f;
        agree(i) = fine(i) > 0 && coarse(i) > 0 && std::abs(fine(i) - coarse(i)) < 1.25f;
    }
    average(l2, 4);
    Plane support = agree.clone();
    average(support, 3);
    auto score = [&](float delta) {
        Plane r2(d.size()), cross(d.size());
        for (int y = 0; y < d.rows; ++y) {
            for (int x = 0; x < d.cols; ++x) {
                const float v = d(y, x) > 0 ? linear(r[y], d.cols, x - (d(y, x) + delta)) : 0.f;
                r2(y, x) = v * v;
                cross(y, x) = v * l(y, x);
            }
        }
        average(r2, 4);
        average(cross, 4);
        for (size_t i = 0; i < n; ++i)
            cross(i) /= std::sqrt(l2(i) * r2(i) + 1e-5f);
        return cross;
    };
    const Plane center = score(0), lower = score(-2), upper = score(2);
    const float minimum = fb > 0 ? float(fb) : 0.f;
    const float maximum = fb > 0 ? float(fb / .1) : float(count - 1);
    for (size_t i = 0; i < n; ++i) {
        const float margin = std::clamp(center(i) - std::max(lower(i), upper(i)), 0.f, .3f);
        const bool conflict = fine(i) > 0 && coarse(i) > 0 && !agree(i);
        const double confidence =
            .55f * corr(i) + .45f * center(i) + .4f * support(i) + .4 * agree(i) + .8f * margin - .16 * conflict;
        if (!(d(i) >= minimum && d(i) <= maximum && corr(i) > .1f && confidence > .75))
            d(i) = 0;
    }
    cv::Mat labels;
    d.convertTo(labels, CV_16S, 32.);
    const double ratio = d.cols / 640.;
    cv::filterSpeckles(labels, 0, std::max(1, cvRound(80 * ratio * ratio)), 32.);
    d.setTo(0, labels == 0);
}
} // namespace

cv::Mat joint(const cv::Mat &left, const cv::Mat &right, const cv::Mat &highLeft, const cv::Mat &highRight,
              int count, double fb, double &reference_ms, double &sgbm_ms) {
    CV_Assert(left.type() == CV_8UC1 && right.type() == CV_8UC1 && left.size() == right.size());
    CV_Assert(highLeft.type() == CV_8UC1 && highRight.type() == CV_8UC1 && highLeft.size() == highRight.size());
    CV_Assert(highLeft.cols >= left.cols && highLeft.rows >= left.rows && count > 0 && count < left.cols);
    const auto start = Clock::now();
    const Plane coarse = reference(left, right, count);
    const auto split = Clock::now();
    reference_ms = std::chrono::duration<double, std::milli>(split - start).count();
    const Plane fine = sgbm(highLeft, highRight, left.size(), count);
    sgbm_ms = std::chrono::duration<double, std::milli>(Clock::now() - split).count();
    Plane d = surface(fine, coarse);
    const Plane corr = photometric(d, highLeft, highRight);
    validate(d, fine, coarse, corr, highLeft, highRight, count, fb);
    return d;
}
} // namespace pico
