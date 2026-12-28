// Band-limited refinement for single-core ARM. All shifts and tolerances after
// seed generation are in pixels of the original 640-wide rectified images.
#include "compact.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <opencv2/calib3d.hpp>
#include <opencv2/imgproc.hpp>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif

namespace pico {
namespace {
using Clock = std::chrono::steady_clock;
using Gray = cv::Mat1b;
using Field = cv::Mat1f;

// The reverse row layout makes candidate disparities contiguous in both
// the raw cost calculation and the right-view winner search.
struct Features {
    Gray contrast, census;
    Features(const Gray &src, bool reverse, int padding) {
        Gray small, mean;
        const int w = src.cols / 4, h = src.rows / 4;
        cv::resize(src, small, {w, h}, 0, 0, cv::INTER_AREA);
        cv::blur(small, mean, {5, 5});
        contrast = Gray(h, w + padding, uchar(0));
        census = Gray(h, w + padding, uchar(0));
        for (int y = 0; y < h; ++y) {
            auto top = small[std::max(0, y - 1)], row = small[y], bot = small[std::min(h - 1, y + 1)];
            for (int x = 0; x < w; ++x) {
                const int a = std::max(0, x - 1), b = std::min(w - 1, x + 1), p = row[x];
                const int i = reverse ? w - 1 - x : x;
                contrast(y, i) = 128 + std::clamp(p - int(mean(y, x)), -48, 48);
                census(y, i) = (top[a] < p) + 2 * (top[x] < p) + 4 * (top[b] < p) + 8 * (row[a] < p) +
                               16 * (row[b] < p) + 32 * (bot[a] < p) + 64 * (bot[x] < p) + 128 * (bot[b] < p);
            }
        }
    }
};

#if defined(__ARM_NEON)
inline uint8x16_t minimum(uint8x16_t v) {
    auto m = vmin_u8(vget_low_u8(v), vget_high_u8(v));
    m = vpmin_u8(m, m);
    m = vpmin_u8(m, m);
    m = vpmin_u8(m, m);
    return vcombine_u8(m, m);
}
#endif

// Four paths share a byte cost volume. Per-path cost <= 31+32,
// so the accumulated cost fits in a byte with no saturation.
void scan(const Gray &cost, Gray &scores, int start, int step, int length) {
    constexpr int P1 = 7, P2 = 32;
    const int n = cost.cols;
    alignas(8) uchar buffers[2][96] = {};
    auto *p = buffers[0] + 16, *q = buffers[1] + 16;
    p[-1] = q[-1] = p[n] = q[n] = 100;
#if defined(__ARM_NEON)
    auto best = vdupq_n_u8(0);
#else
    int best = 0;
#endif
    for (int i = 0; i < length; ++i) {
        const int idx = start + i * step;
        const auto *raw = cost[idx];
        auto *dest = scores[idx];
#if defined(__ARM_NEON)
        auto m = vdupq_n_u8(255);
        auto limit = vaddq_u8(best, vdupq_n_u8(P2));
        for (int d = 0; d < n; d += 16) {
            auto adjacent = vminq_u8(vld1q_u8(p + d - 1), vld1q_u8(p + d + 1));
            auto local = vminq_u8(vld1q_u8(p + d), vaddq_u8(adjacent, vdupq_n_u8(P1)));
            auto z = vaddq_u8(vld1q_u8(raw + d), vsubq_u8(vminq_u8(local, limit), best));
            vst1q_u8(q + d, z);
            vst1q_u8(dest + d, vaddq_u8(vld1q_u8(dest + d), z));
            m = vminq_u8(m, z);
        }
        best = minimum(m);
#else
        int m = 255;
        for (int d = 0; d < n; ++d) {
            int adjacent = std::min(p[d - 1], p[d + 1]) + P1;
            int z = raw[d] + std::min({int(p[d]), adjacent, best + P2}) - best;
            q[d] = z;
            dest[d] += z;
            m = std::min(m, z);
        }
        best = m;
#endif
        std::swap(p, q);
    }
}

Field sgmSeeds(const Gray &left, const Gray &right, int count) {
    const int w = left.cols / 4, h = left.rows / 4, n = (count + 63) / 64 * 16;
    CV_Assert(w == 160 && n <= 64);
    Gray cost(w * h, n), scores(w * h, n, uchar(0));
    Features a(left, false, 0), b(right, true, n);
    for (int y = 0; y < h; ++y)
        for (int x = 0; x < w; ++x) {
            uchar *p = cost[y * w + x];
            const int last = std::min({x + 1, n, count / 4 + 1});
            const auto *gray = b.contrast[y] + w - 1 - x;
            const auto *census = b.census[y] + w - 1 - x;
#if defined(__ARM_NEON)
            auto l = vdupq_n_u8(a.contrast(y, x)), pattern = vdupq_n_u8(a.census(y, x));
            for (int d = 0; d < last; d += 16) {
                auto dif = vabdq_u8(l, vld1q_u8(gray + d));
                auto ham = vcntq_u8(veorq_u8(pattern, vld1q_u8(census + d)));
                vst1q_u8(p + d, vaddq_u8(ham, vminq_u8(vdupq_n_u8(12), vshrq_n_u8(dif, 1))));
            }
#else
            for (int d = 0; d < last; ++d) {
                int dif = std::abs(a.contrast(y, x) - gray[d]);
                int ham = __builtin_popcount(a.census(y, x) ^ census[d]);
                p[d] = ham + std::min(12, dif / 2);
            }
#endif
            std::fill(p + last, p + n, 31);
        }
    for (int y = 0; y < h; ++y) {
        scan(cost, scores, y * w, 1, w);
        scan(cost, scores, y * w + w - 1, -1, w);
    }
    for (int x = 0; x < w; ++x) {
        scan(cost, scores, x, w, h);
        scan(cost, scores, (h - 1) * w + x, -w, h);
    }

    // Find both winners from the same aggregate, minimizing along the
    // right-image diagonal x_left = x_right + disparity for the second.
    Field out(h, w, 0.f);
    for (int y = 0; y < h; ++y) {
        uchar reverse[160 + 64] = {}, best[160 + 64];
        std::fill_n(best, 160 + 64, 255);
        for (int x = 0; x < w; ++x) {
            const auto *p = scores[y * w + x];
            const int i = w - 1 - x;
#if defined(__ARM_NEON)
            static const uchar lanes[] = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15};
            auto m = vdupq_n_u8(255);
            for (int k = 0; k < n; k += 16) {
                auto v = vld1q_u8(p + k), old = vld1q_u8(best + i + k);
                auto index = vaddq_u8(vld1q_u8(lanes), vdupq_n_u8(k));
                vst1q_u8(reverse + i + k, vbslq_u8(vcltq_u8(v, old), index, vld1q_u8(reverse + i + k)));
                vst1q_u8(best + i + k, vminq_u8(v, old));
                m = vminq_u8(m, v);
            }
            int d = std::find(p, p + n, vgetq_lane_u8(minimum(m), 0)) - p;
#else
            int d = 0;
            for (int k = 0; k < n; ++k) {
                if (p[k] < p[d])
                    d = k;
                if (p[k] < best[i + k]) {
                    best[i + k] = p[k];
                    reverse[i + k] = k;
                }
            }
#endif
            if (d > 0 && d <= x && d < n && d <= count / 4) {
                float delta = 0;
                if (d + 1 < n)
                    delta = .5f * (p[d - 1] - p[d + 1]) / std::max(1, p[d - 1] + p[d + 1] - 2 * p[d]);
                out(y, x) = 4.f * (d + delta);
            }
        }
        for (int x = 0; x < w; ++x) {
            const int d = cvRound(out(y, x) * .25f);
            if (x < d || std::abs(d - reverse[w - 1 - x + d]) > 1)
                out(y, x) = 0;
        }
    }
    return out;
}

// High-pass gray compensates for exposure offsets. Limit very bright edges
// so the squared 8x8 distances can be summed exactly in 16-bit SIMD lanes.
Gray features(const Gray &image) {
    Gray mean, out(image.size());
    cv::blur(image, mean, {9, 9});
#if defined(__ARM_NEON)
    for (int y = 0; y < image.rows; ++y) {
        for (int x = 0; x < image.cols; x += 16) {
            auto raw = vld1q_u8(image[y] + x), avg = vld1q_u8(mean[y] + x);
            auto value = vsubq_u8(vaddq_u8(vdupq_n_u8(32), vminq_u8(vqsubq_u8(raw, avg), vdupq_n_u8(31))),
                                  vminq_u8(vqsubq_u8(avg, raw), vdupq_n_u8(31)));
            vst1q_u8(out[y] + x, value);
        }
    }
#else
    for (int y = 0; y < image.rows; ++y)
        for (int x = 0; x < image.cols; ++x)
            out(y, x) = uint8_t(32 + std::clamp(int(image(y, x)) - mean(y, x), -31, 31));
#endif
    return out;
}

inline int squareError(const uint8_t *a, const uint8_t *b, int stride) {
#if defined(__ARM_NEON)
    auto accum = vdupq_n_u16(0);
    for (int i = 0; i < 8; ++i) {
        auto dif = vabd_u8(vld1_u8(a + i * stride), vld1_u8(b + i * stride));
        accum = vmlal_u8(accum, dif, dif);
    }
    auto sum = vpaddlq_u16(accum);
    auto pair = vadd_u32(vget_low_u32(sum), vget_high_u32(sum));
    return int(vget_lane_u32(vpadd_u32(pair, pair), 0));
#else
    int sum = 0;
    for (int i = 0; i < 8; ++i)
        for (int j = 0; j < 8; ++j) {
            int diff = int(a[i * stride + j]) - b[i * stride + j];
            sum += diff * diff;
        }
    return sum;
#endif
}

Field matchPatches(const Gray &a, const Gray &b, const Field &seed, int count) {
    const cv::Size size(a.cols / 4, a.rows / 4);
    Field out(size, 0.f);
    // Missing seeds can propose a search centred on an adjacent foreground
    // surface, but still have to pass an independent full-resolution fit.
    Field near;
    cv::dilate(seed, near, cv::Mat());
    CV_Assert(a.isContinuous() && b.isContinuous());
    for (int y = 1; y < size.height - 1; ++y) {
        for (int x = 1; x < size.width - 1; ++x) {
            const float u = seed(y, x);
            const int center = cvRound(u > 0 ? u : near(y, x));
            if (center <= 0)
                continue;
            const int start = std::max(0, center - 3), end = std::min({4 * x - 2, center + 3, count - 1});
            if (end < start + 2)
                continue;
            const auto *l = a[4 * y - 2] + 4 * x - 2;
            const auto *r = b[4 * y - 2] + 4 * x - 2;
            int cost[7], best = 0;
            for (int j = 0; j <= end - start; ++j) {
                cost[j] = squareError(l, r - start - j, a.cols);
                if (cost[j] < cost[best])
                    best = j;
            }
            if (!best || best == end - start)
                continue;
            const int d = start + best;
            // Reject textureless or uncorrelated patches using normalized SSD.
            int energy = 0;
#if defined(__ARM_NEON)
            auto accum = vdupq_n_u16(0);
            for (int i = 0; i < 8; ++i) {
                auto a0 = vabd_u8(vld1_u8(l + i * a.cols), vdup_n_u8(32));
                auto b0 = vabd_u8(vld1_u8(r + i * a.cols - d), vdup_n_u8(32));
                accum = vmlal_u8(vmlal_u8(accum, a0, a0), b0, b0);
            }
            auto sum = vpaddlq_u16(accum);
            auto pair = vadd_u32(vget_low_u32(sum), vget_high_u32(sum));
            energy = int(vget_lane_u32(vpadd_u32(pair, pair), 0));
#else
            for (int i = 0; i < 8; ++i)
                for (int j = 0; j < 8; ++j) {
                    int idx = i * a.cols + j;
                    int l0 = int(l[idx]) - 32, r0 = int(r[idx - d]) - 32;
                    energy += l0 * l0 + r0 * r0;
                }
#endif
            if (energy < 50 || cost[best] > energy * .76f)
                continue;
            int den = cost[best - 1] + cost[best + 1] - 2 * cost[best];
            if (den < 8)
                continue;
            float delta = .5f * (cost[best - 1] - cost[best + 1]) / den;
            out(y, x) = d + delta;
        }
    }
    return out;
}

// Only smooth supported points, never blend across a foreground jump.
Field smooth(const Field &d) {
    Field median, output(d.size(), 0.f);
    cv::medianBlur(d, median, 3);
    for (int y = 1; y < d.rows - 1; ++y) {
        for (int x = 1; x < d.cols - 1; ++x) {
            float mid = median(y, x);
            if (mid <= 0)
                mid = d(y, x);
            if (mid <= 0)
                continue;
            float sum = 0;
            int n = 0;
            for (int j = -1; j <= 1; ++j)
                for (int i = -1; i <= 1; ++i) {
                    float other = d(y + j, x + i);
                    if (other > 0 && std::abs(other - mid) < 1.f) {
                        sum += other;
                        ++n;
                    }
                }
            if (n >= 3)
                output(y, x) = sum / n;
        }
    }
    return output;
}

#if defined(__ARM_NEON)
inline float32x4_t asFloat(uint8x8_t x) { return vcvtq_f32_u32(vmovl_u16(vget_low_u16(vmovl_u8(x)))); }
#endif

Field reconstruct(const Gray &l, const Gray &r, const Field &d, int count, double fb) {
    Field interp, out(l.size(), 0.f);
    // Five cells in the support grid correspond to 80 output pixels.
    // Keep float disparity untouched when classifying connected components.
    cv::Mat1s labels;
    d.convertTo(labels, CV_16S, 32.);
    cv::filterSpeckles(labels, 0, 5, 32.);
    cv::resize(d, interp, l.size());
    const float lo = float(fb), hi = fb > 0 ? float(fb * 10) : float(count);
    for (int y = 0; y < l.rows; ++y) {
        for (int x = 0; x < l.cols; x += 4) {
            if (!labels(y / 4, x / 4))
                continue;
            float seed = d(y / 4, x / 4);
#if defined(__ARM_NEON)
            // All four shifts are within 0.85 px of the seed. Both bilinear
            // taps for every pixel fit in one eight-byte right-image window.
            const int base = x - int(seed) - 2;
            if (base >= 0 && x + 8 <= l.cols) {
                auto mid = vdupq_n_f32(seed), high = vld1q_f32(interp[y] + x);
                auto z = vbslq_f32(vcltq_f32(vabdq_f32(high, mid), vdupq_n_f32(.85f)), high, mid);
                auto valid = vandq_u32(vcgeq_f32(z, vdupq_n_f32(lo)), vcleq_f32(z, vdupq_n_f32(hi)));
                valid = vandq_u32(valid, vcltq_f32(z, vdupq_n_f32(float(count))));
                const uint32_t offsets[] = {2, 3, 4, 5};
                auto k = vcvtq_u32_f32(z);
                auto idx = vsubq_u32(vaddq_u32(vdupq_n_u32(unsigned(seed)), vld1q_u32(offsets)), k);
                auto tap = vmovn_u16(vcombine_u16(vmovn_u32(idx), vdup_n_u16(0)));
                auto window = vld1_u8(r[y] + base);
                auto a = asFloat(vtbl1_u8(window, tap));
                auto b = asFloat(vtbl1_u8(window, vsub_u8(tap, vdup_n_u8(1))));
                auto right = vmlaq_f32(a, vsubq_f32(z, vcvtq_f32_u32(k)), vsubq_f32(b, a));
                auto err = vabdq_f32(asFloat(vld1_u8(l[y] + x)), right);
                valid = vandq_u32(valid, vcleq_f32(err, vdupq_n_f32(32.f)));
                vst1q_f32(out[y] + x, vbslq_f32(valid, z, vdupq_n_f32(0.f)));
                continue;
            }
#endif
            for (int i = x; i < x + 4; ++i) {
                float z = std::abs(interp(y, i) - seed) < .85f ? interp(y, i) : seed;
                int j = i - int(z);
                if (z < lo || z > hi || z >= count || j < 1)
                    continue;
                float right = r(y, j) + (z - int(z)) * (int(r(y, j - 1)) - r(y, j));
                if (std::abs(l(y, i) - right) <= 32.f)
                    out(y, i) = z;
            }
        }
    }
    return out;
}
} // namespace

cv::Mat compact(const cv::Mat &left, const cv::Mat &right, int count, double fb, double &reference_ms) {
    CV_Assert(left.type() == CV_8UC1 && right.type() == CV_8UC1 && left.size() == right.size() &&
              left.cols == 640 && left.rows >= 120 && left.rows <= 480 && left.rows % 4 == 0 && count % 16 == 0 &&
              count >= 16 && count <= 256);
    auto start = Clock::now();
    auto seed = sgmSeeds(left, right, count);
    reference_ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
    Gray a = features(left), b = features(right);
    return reconstruct(a, b, smooth(matchPatches(a, b, seed, count)), count, fb);
}
} // namespace pico
