#!/usr/bin/env bash
# 在 Linux/WSL 交叉编译。只读外部源码，所有输出留在 build/win64。
set -euo pipefail
cd "$(dirname "$0")/.."
out="$PWD/build/win64"
runtime="$out/runtime"
sv="$(realpath "${STEREO_VISION_DIR:-../stereo_vision-precision}")"
cv="$(realpath "${OPENCV_SOURCE:?请设置 OPENCV_SOURCE 指向 OpenCV 4.10.0 源码目录}")"
jobs="${JOBS:-6}"
if [[ ! -f "$sv/src/sv_rgb_near.cpp" ]]; then
    echo "请指定带近距 RGB 的 stereo_vision 源码目录" >&2
    exit 1
fi
mkdir -p "$runtime/third_party" "$out/capture"
cross=(-G Ninja -DCMAKE_SYSTEM_NAME=Windows -DCMAKE_SYSTEM_PROCESSOR=AMD64
       -DCMAKE_CXX_COMPILER=x86_64-w64-mingw32-g++ -DCMAKE_RC_COMPILER=x86_64-w64-mingw32-windres
       -DCMAKE_BUILD_TYPE=Release)
cmake -S "$cv" -B "$out/opencv" "${cross[@]}" -DCMAKE_C_COMPILER=x86_64-w64-mingw32-gcc \
    -DCMAKE_INSTALL_PREFIX="$out/opencv-dist" -DBUILD_LIST=core,imgproc,calib3d \
    -DBUILD_SHARED_LIBS=OFF -DBUILD_TESTS=OFF -DBUILD_PERF_TESTS=OFF -DBUILD_EXAMPLES=OFF \
    -DBUILD_opencv_apps=OFF -DBUILD_JAVA=OFF -DWITH_IPP=OFF -DWITH_OPENCL=OFF -DWITH_ITT=OFF \
    -DCV_ENABLE_INTRINSICS=ON -DCPU_DISPATCH=SSE4_1,AVX2 -DWITH_WIN32UI=OFF -DWITH_MSMF=OFF \
    -DWITH_DSHOW=OFF -DWITH_ADE=OFF -DWITH_FFMPEG=OFF -DOPENCV_GENERATE_PKGCONFIG=OFF \
    -DENABLE_PRECOMPILED_HEADERS=ON -DWITH_OPENEXR=OFF -DWITH_JPEG=OFF -DWITH_TIFF=OFF \
    -DWITH_PNG=OFF -DWITH_WEBP=OFF -DWITH_JASPER=OFF -DWITH_EIGEN=OFF -DWITH_LAPACK=OFF \
    -DWITH_PROTOBUF=OFF -DBUILD_ZLIB=ON -DOPENCV_DOWNLOAD_PATH="$out/downloads" \
    -DCMAKE_CXX_FLAGS="-ffunction-sections -fdata-sections"
cmake --build "$out/opencv" --target opencv_calib3d -j "$jobs"
cmake -S native -B "$out/imaging" "${cross[@]}" -DOpenCV_DIR="$out/opencv" \
    -DSTEREO_VISION_DIR="$sv" -DSTEREO_CLASSIC_ONLY=ON -DCMAKE_SHARED_LINKER_FLAGS="-s -Wl,--exclude-libs,ALL"
cmake --build "$out/imaging" -j "$jobs"
cp "$out/imaging/stereo_imaging.dll" "$runtime/"
cp "$cv/LICENSE" "$runtime/third_party/OpenCV.txt"
cp "$sv/LICENSE" "$runtime/third_party/stereo_vision-LICENSE.txt"
cp "$sv/NOTICE" "$runtime/third_party/stereo_vision-NOTICE.txt"

# FFmpeg 仅作独立摄像头采集进程。随包提供相同版本的完整上游源码与配置参数。
cd "$out"
archive=ffmpeg-8.1.1.tar.xz
if [[ ! -f "$archive" ]]; then
    curl -fL --retry 2 "https://ffmpeg.org/releases/$archive" -o "$archive"
fi
echo "b6863adde98898f42602017462871b5f6333e65aec803fdd7a6308639c52edf3  $archive" | sha256sum -c -
tar xf "$archive"
cp "$archive" "$runtime/third_party/"
cp ffmpeg-8.1.1/COPYING.LGPLv2.1 "$runtime/third_party/FFmpeg-LGPL-2.1.txt"
cd capture
options=(--enable-cross-compile --cross-prefix=x86_64-w64-mingw32- --target-os=mingw32 --arch=x86_64
         --disable-autodetect --disable-doc --disable-debug --disable-network --disable-everything
         --disable-ffplay --disable-ffprobe --disable-x86asm --enable-ffmpeg --enable-indev=dshow
         --enable-muxer=mjpeg,rawvideo --enable-decoder=mjpeg,rawvideo --enable-parser=mjpeg
         --enable-protocol=pipe --extra-ldflags=-static)
echo "./configure ${options[*]} && make ffmpeg.exe" > "$runtime/third_party/FFmpeg-build.txt"
../ffmpeg-8.1.1/configure "${options[@]}"
make -j "$jobs" ffmpeg.exe
cp ffmpeg.exe "$runtime/"
