#!/usr/bin/env bash
# 在 Linux/WSL 交叉编译。只读外部源码，所有输出留在 build/win64。
set -euo pipefail
cd "$(dirname "$0")/.."
out="$PWD/build/win64"
runtime="$out/runtime"
jobs="${JOBS:-6}"
mkdir -p "$runtime/third_party" "$out/capture"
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
