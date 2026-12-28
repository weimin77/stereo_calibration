#!/usr/bin/env bash
# 用现有的 Conan ARM 依赖交叉编译，或用本机 OpenCV 构建离线评测程序。
set -euo pipefail

usage() {
    cat <<'EOF'
用法  tools/build_pico.sh [arm|host] [额外的 CMake 参数]
默认交叉编译到 build/speed/pico_stereo，host 输出 build/speed/pico/pico_stereo。
环境变量可覆盖路径
  STEREO_VISION_DIR  stereo_vision 源码目录，默认使用工作台的同级目录
  PICO_GENERATORS    含 conan_toolchain.cmake 和 OpenCVConfig.cmake 的 ARM 目录
  PICO_BUILD_ROOT    构建及输出根目录，更换工具链时请使用新的目录
  PICO_STRIP         ARM strip 工具，默认使用 CMake 选择的交叉工具
EOF
}

target=${1:-arm}
case "$target" in
    arm|host) ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
if (( $# )); then shift; fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
vision=$(cd "${STEREO_VISION_DIR:-"$root/../stereo_vision"}" && pwd)
out=${PICO_BUILD_ROOT:-"$root/build/speed"}
options=(-DCMAKE_BUILD_TYPE=Release -DSTEREO_VISION_DIR:PATH="$vision")

case "$target" in
    arm)
        build="$out/arm"
        if [[ -z ${PICO_GENERATORS:-} ]]; then
            shopt -s nullglob
            dirs=("$vision"/workspace/rv1106-d405-*/build-arm/build/armv7hf/Release/generators)
            if (( ${#dirs[@]} != 1 )); then
                echo "找到 ${#dirs[@]} 个 ARM 依赖目录，请指定 PICO_GENERATORS。" >&2
                exit 1
            fi
            PICO_GENERATORS=${dirs[0]}
        fi
        gen=$(cd "$PICO_GENERATORS" && pwd)
        for name in conan_toolchain.cmake OpenCVConfig.cmake; do
            if [[ ! -f "$gen/$name" ]]; then
                echo "缺少 $gen/$name，请检查 PICO_GENERATORS。" >&2
                exit 1
            fi
        done
        options+=(-DCMAKE_TOOLCHAIN_FILE="$gen/conan_toolchain.cmake" -DOpenCV_DIR="$gen"
                  "-DCMAKE_CXX_FLAGS_RELEASE=-O3 -DNDEBUG -ffp-contract=off")
        ;;
    host) build="$out/pico" ;;
esac

cmake -S "$root/native/pico" -B "$build" "${options[@]}" "$@"
cmake --build "$build" --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-4}" --config Release
binary="$build/pico_stereo"
if [[ "$target" == arm ]]; then
    strip_tool=${PICO_STRIP:-$(sed -n 's/^CMAKE_STRIP:[^=]*=//p' "$build/CMakeCache.txt")}
    if ! command -v "$strip_tool" >/dev/null; then
        echo "找不到交叉编译工具 strip，请指定 PICO_STRIP。" >&2
        exit 1
    fi
    "$strip_tool" -o "$out/pico_stereo" "$binary"
    binary="$out/pico_stereo"
fi
echo "$binary"
