// Independent CPU matcher for rectified Y8 pairs. No RealSense SDK or depth input.
// A stripe retains a ring of pixel costs, one row of box costs and three previous
// scanlines. Memory scales with width * disparities, not frame area * disparities.
#include <opencv2/core.hpp>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <stdexcept>
#include <vector>

namespace {
using Cost = uint16_t;
constexpr Cost inf = 30000;
struct Signature {
    uint64_t lo = 0, hi = 0;  // up to 80 comparisons in a 9x9 patch
};

std::vector<Signature> census(const uint8_t* left, const uint8_t* right, int w, int h, int radius) {
    std::vector<Signature> result(2 * w * h);
    cv::parallel_for_(cv::Range(0, 2*h), [&](cv::Range rows) {
        for (int row = rows.start; row < rows.end; ++row) {
            const auto* image = row < h ? left : right;
            const int y = row % h;
            for (int x = 0; x < w; ++x) {
                const auto center = image[y*w+x];
                Signature bits;
                int n = 0;
                for (int dy = -radius; dy <= radius; ++dy) {
                    const auto* line = image + std::clamp(y+dy, 0, h-1)*w;
                    for (int dx = -radius; dx <= radius; ++dx) {
                        if (dx == 0 && dy == 0) continue;
                        const uint64_t bit = line[std::clamp(x+dx, 0, w-1)] < center;
                        if (n < 64) bits.lo |= bit << n;
                        else bits.hi |= bit << (n-64);
                        ++n;
                    }
                }
                result[row*w+x] = bits;
            }
        }
    }, 8);
    return result;
}

#if defined(__GNUC__) && defined(__x86_64__) && defined(__ELF__) && !defined(__clang__)
__attribute__((target_clones("popcnt", "default")))
#endif
void update_columns(const Signature* a, const Signature* b, int n, uint8_t* old, Cost* col) {
    for (int i = 0; i < n; ++i) {
        const auto x = a[i].lo ^ b[i].lo;
        const auto y = a[i].hi ^ b[i].hi;
#if defined(__GNUC__) || defined(__clang__)
        const int cost = __builtin_popcountll(x) + __builtin_popcountll(y);
#else
        int cost = 0;
        for (auto bits : {x, y}) while (bits) { bits &= bits-1; ++cost; }
#endif
        col[i] += cost - old[i];
        old[i] = static_cast<uint8_t>(cost);
    }
}

// Store each path relative to its minimum. The two sentinels exclude wraparound
// between opposite ends of the disparity search window.
void extend(const Cost* block, Cost* previous, Cost* next, int* score, int count, int p1, int p2) {
    previous[0] = previous[count+1] = inf;
    int best = inf;
    for (int j = 0; j < count; ++j) {
        const int penalty = std::min({int(previous[j+1]), std::min(previous[j], previous[j+2]) + p1, p2});
        const int v = block[j] + penalty;
        next[j+1] = static_cast<Cost>(v);
        score[j] += v;
        best = std::min(best, v);
    }
    for (int j = 1; j <= count; ++j) next[j] -= best;
}

struct Matcher {
    const Signature* features;
    int w, h, low, count, radius, p1, p2, uniqueness, lr;
    float* output;

    void stripe(int begin, int end) const {
        const int win = 2*radius + 1, width = w-low, size = width*count, stride = count+2;
        std::vector<uint8_t> ring(win*size);
        std::vector<Cost> columns(size), block(size, inf), prev(stride), next(stride);
        std::vector<Cost> last(3*(width+2)*stride), current(last.size());
        std::vector<int> scores(size), right_best(width), right_index(width);
        // Fixed partition with a warm-up margin for the three downward paths.
        const int first = std::max(0, begin-12);
        for (int row = first-radius; row < end+radius; ++row) {
            const int y = row-radius;
            const int offset = std::clamp(row, 0, h-1)*w;
            auto* history = ring.data() + ((row-first+radius)%win)*size;
            for (int j = 0; j < count; ++j) {
                const int d = low+j;
                auto* col = columns.data() + j*width;
                update_columns(features+offset+d, features+w*h+offset, w-d, history+j*width, col);
                if (y < first) continue;
                int rolling = 0;
                for (int x = -radius; x < w-d+radius; ++x) {
                    rolling += col[std::clamp(x, 0, w-d-1)];
                    if (x >= radius) {
                        block[(x-radius+j)*count+j] = static_cast<Cost>(rolling);
                        rolling -= col[std::max(0, x-2*radius)];
                    }
                }
            }
            if (y < first) continue;
            std::fill(scores.begin(), scores.end(), 0);
            for (int dir = -1; dir <= 1; ++dir) {
                for (int x = 0; x < width; ++x) {
                    const int pos = ((dir+1)*(width+2)+x+1)*stride;
                    extend(&block[x*count], &last[pos+dir*stride], &current[pos],
                           &scores[x*count], count, p1, p2);
                }
            }
            last.swap(current);
            if (y < begin) continue;
            for (int direction : {1, -1}) {
                std::fill(prev.begin(), prev.end(), 0);
                for (int x = direction == 1 ? 0 : width-1; x >= 0 && x < width; x += direction) {
                    extend(&block[x*count], prev.data(), next.data(), &scores[x*count], count, p1, p2);
                    prev.swap(next);
                }
            }
            // Re-index all legal candidates in right-image coordinates. Multiple
            // left pixels may compete for the same right pixel at occlusions.
            std::fill(right_best.begin(), right_best.end(), 5*inf);
            for (int x = 0; x < width; ++x) {
                const auto* costs = &scores[x*count];
                for (int j = 0; j < std::min(count, x+1); ++j) {
                    if (costs[j] < right_best[x-j]) {
                        right_best[x-j] = costs[j];
                        right_index[x-j] = j;
                    }
                }
            }
            for (int x = 0; x < width; ++x) {
                const auto* c = &scores[x*count];
                const int n = std::min(count, x+1);
                const int best = int(std::min_element(c, c+n) - c);
                if (low+best == 0 || std::abs(right_index[x-best]-best) > lr) continue;
                int other = 5*inf;
                for (int j = 0; j < n; ++j)
                    if (std::abs(j-best) > 1) other = std::min(other, c[j]);
                if (other == 5*inf || 100*(other-c[best]) <= uniqueness*other) continue;

                float fraction = 0;
                if (best > 0 && best+1 < n) {
                    // Mix local and regularized curvature to reduce integer locking.
                    const auto* raw = &block[x*count];
                    auto rise = [&](int j) {
                        return .7f*(raw[j]-raw[best]) + .06f*(c[j]-c[best]);
                    };
                    const float a = rise(best-1), b = rise(best+1);
                    const float denom = .25f*(a+b) + .75f*std::max(a, b);
                    if (denom > 0) fraction = std::clamp(.5f*(a-b)/denom, -.5f, .5f);
                }
                output[y*w+x+low] = low+best+fraction;
            }
        }
    }
};
} // namespace

extern "C" int imaging_census5(const uint8_t* left, const uint8_t* right, int w, int h,
                               int low, int count, int descriptor, int box, int p1, int p2,
                               int uniqueness, int lr, float* output, char* error) {
    try {
        if (w < 48 || w > 640 || h < 48 || h > 640*640/w || low < 0 || low >= w ||
            count < 16 || count > w-low || count%16 ||
            descriptor < 5 || descriptor > 9 || descriptor%2 == 0 || box < 3 || box > 7 || box%2 == 0 ||
            p1 < 0 || p2 < p1 || p2 > 200 || uniqueness < 0 || uniqueness > 100 || lr < 0 || lr > 8)
            throw std::invalid_argument("invalid Census matching parameters");
        std::fill_n(output, w*h, 0.f);
        const auto features = census(left, right, w, h, descriptor/2);
        // Scale penalties by the number of comparisons in this support.
        auto scaled = [&](int p) { return (p*box*box*(descriptor*descriptor-1)+40)/80; };
        Matcher m{features.data(), w, h, low, count, box/2, scaled(p1), scaled(p2), uniqueness, lr, output};
        const int stripes = std::clamp(h/48, 1, 6);
        cv::parallel_for_(cv::Range(0, stripes), [&](cv::Range parts) {
            for (int i = parts.start; i < parts.end; ++i)
                m.stripe(h*i/stripes, h*(i+1)/stripes);
        });
        return 1;
    } catch (const std::exception& e) {
        std::snprintf(error, 512, "%s", e.what());
        return 0;
    }
}
