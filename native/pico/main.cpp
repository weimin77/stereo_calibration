// Offline entry point for the same rectified stereo pair on ARM and the host.
#include "compact.hpp"
#include "joint.hpp"
#include <chrono>
#include <cmath>
#include <cstdio>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <opencv2/imgcodecs.hpp>
#include <stdexcept>
#include <string>
#include <sys/resource.h>

namespace {
using Clock = std::chrono::steady_clock;
double elapsed(Clock::time_point start) {
    return std::chrono::duration<double, std::milli>(Clock::now() - start).count();
}

cv::Mat load(const char *file) {
    cv::Mat img = cv::imread(file, cv::IMREAD_GRAYSCALE);
    if (img.empty())
        throw std::runtime_error(std::string("Cannot read ") + file);
    return img;
}

// One packed left Y8 plane followed by one packed right plane per frame.
// Keep stdout binary only, so a consumer can read one fixed-size disparity at a time.
int stream(int height, int count, double fb) {
    if (height < 120 || height > 480 || height % 4 || count < 16 || count > 256 || count % 16 ||
        !std::isfinite(fb) || fb < 0)
        throw std::invalid_argument("invalid stream height, disparity range or focal-baseline");
    cv::Mat1b left(height, 640), right(height, 640);
    const size_t bytes = left.total();
    size_t frames = 0;
    double compute = 0;
    const auto begin = Clock::now();
    while (true) {
        size_t n = std::fread(left.data, 1, bytes, stdin);
        if (n == 0 && std::feof(stdin))
            break;
        if (n != bytes || std::fread(right.data, 1, bytes, stdin) != bytes)
            throw std::runtime_error("incomplete Y8 stereo pair");
        const auto start = Clock::now();
        double sgm;
        auto d = pico::compact(left, right, count, fb, sgm);
        compute += elapsed(start);
        if (std::fwrite(d.data, sizeof(float), bytes, stdout) != bytes || std::fflush(stdout))
            throw std::runtime_error("failed to write disparity");
        ++frames;
    }
    const double wall = elapsed(begin);
    rusage mem{};
    getrusage(RUSAGE_SELF, &mem);
    std::cerr << "{\"frames\":" << frames << ",\"mean_compute_ms\":" << (frames ? compute / frames : 0)
              << ",\"wall_ms\":" << wall << ",\"rss_kib\":" << mem.ru_maxrss << "}" << std::endl;
    return 0;
}
} // namespace

int main(int argc, char **argv) try {
    cv::setNumThreads(1);
    if (argc == 5 && std::string(argv[1]) == "stream")
        return stream(std::stoi(argv[2]), std::stoi(argv[3]), std::stod(argv[4]));
    if (argc != 8 && argc != 10) {
        std::cerr << "Usage: pico_stereo joint|compact left.png right.png disparities fx_baseline_m "
                     "runs output.f32|- [dense_left.png dense_right.png]\n"
                     "       pico_stereo stream height disparities fx_baseline_m <pairs.y8 >disparities.f32\n";
        return 2;
    }
    const std::string mode(argv[1]);
    const int count = std::stoi(argv[4]), runs = std::stoi(argv[6]);
    const double fb = std::stod(argv[5]);
    if ((argc == 10 && mode != "joint") || (mode != "joint" && mode != "compact") || count < 16 || count > 256 ||
        count % 16 || !std::isfinite(fb) || fb < 0 || runs < 1)
        throw std::invalid_argument("invalid mode, disparity range, focal-baseline or repeats");
    auto start = Clock::now();
    const auto left = load(argv[2]), right = load(argv[3]);
    const auto hiL = argc == 10 ? load(argv[8]) : left;
    const auto hiR = argc == 10 ? load(argv[9]) : right;
    if (left.size() != right.size() || left.cols != 640 || left.rows < 120 || left.rows > 480 ||
        (mode == "compact" && left.rows % 4) || hiL.size() != hiR.size() ||
        (hiL.size() != left.size() && hiL.size() != left.size() * 2))
        throw std::invalid_argument("expected 640-wide pair and optional matching double-size pair");
    const double read = elapsed(start);
    std::cout << std::fixed << std::setprecision(3);
    cv::Mat d;
    for (int i = 0; i < runs; ++i) {
        double reference = 0, sgbm = 0;
        start = Clock::now();
        d = mode == "joint" ? pico::joint(left, right, hiL, hiR, count, fb, reference, sgbm)
                            : pico::compact(left, right, count, fb, reference);
        CV_Assert(d.size() == left.size() && d.type() == CV_32F && d.isContinuous());
        size_t valid = 0;
        if (mode == "compact")
            valid = cv::countNonZero(d);
        else
            for (int y = 0; y < d.rows; ++y) {
                auto *row = d.ptr<float>(y);
                for (int x = 0; x < d.cols; ++x) {
                    if (!(row[x] > 0 && row[x] <= x && row[x] < count))
                        row[x] = 0;
                    else
                        ++valid;
                }
            }
        const double compute = elapsed(start);
        rusage mem{};
        getrusage(RUSAGE_SELF, &mem);
        std::cout << "{\"mode\":\"" << mode << "\",\"size\":[" << d.cols << "," << d.rows << "],\"count\":" << count
                  << ",\"read_ms\":" << read << ",\"compute_ms\":" << compute << ",\"stereo_ms\":" << reference
                  << ",\"sgbm_ms\":" << sgbm << ",\"other_ms\":" << compute - reference - sgbm
                  << ",\"rss_kib\":" << mem.ru_maxrss << ",\"valid\":" << valid << "}" << std::endl;
    }
    if (std::string(argv[7]) != "-") {
        std::ofstream output(argv[7], std::ios::binary);
        output.write(reinterpret_cast<const char *>(d.data), d.total() * sizeof(float));
        output.close();
        if (!output)
            throw std::runtime_error("failed to write disparity");
    }
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
