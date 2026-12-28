#!/usr/bin/env python3
"""构建后处理：复制使用说明到运行目录，并生成可分发 zip 压缩包。"""

from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_APP = ROOT / "dist" / "StereoCalibration"
README_TXT = ROOT / "packaging" / "使用说明.txt"
TARGET_TXT = "使用说明.txt"
ZIP_PATH = ROOT / "dist" / "StereoCalibration-Windows-x64.zip"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-calibration", action="store_true", help="加入 prepare_rig.py 生成的标定")
    args = parser.parse_args()
    if not DIST_APP.is_dir():
        raise SystemExit(f"未找到打包目录: {DIST_APP}，请先运行 PyInstaller")
    for name in ("StereoCalibration.exe", "_internal/stereo_imaging.dll", "_internal/ffmpeg.exe",
                 "_internal/app/directshow.ps1", "_internal/app/static/index.html"):
        if not (DIST_APP / name).is_file():
            raise SystemExit(f"缺少必要组件 {name}")
    (DIST_APP / TARGET_TXT).write_text(README_TXT.read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    rig = DIST_APP / "_internal/app/rig.json"
    if args.with_calibration:
        shutil.copyfile(ROOT / "build/win64/rig.json", rig)
    elif rig.exists():
        raise SystemExit("运行目录已有内置标定，请从干净的 PyInstaller 输出重新打包")
    notices = DIST_APP / "third_party"
    shutil.copytree(ROOT / "build/win64/runtime/third_party", notices, dirs_exist_ok=True)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", notices / "Python.txt")
    for name in ("opencv-python-headless", "numpy", "fastapi", "uvicorn", "pydantic", "starlette",
                 "anyio", "pydantic-core", "python-multipart", "click", "typing-extensions", "h11",
                 "idna", "typing-inspection", "annotated-doc", "annotated-types", "opentelemetry-api"):
        try:
            package = distribution(name)
        except PackageNotFoundError:
            continue  # 间接依赖随 FastAPI 版本和 Python 版本变化
        for file in package.files or ():
            if ".." not in file.parts and file.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                dest = notices / name / Path(*file.parts[1:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(package.locate_file(file), dest)

    tmp = ZIP_PATH.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(DIST_APP.rglob("*")):
            rel = path.relative_to(DIST_APP)
            if not path.is_file() or rel.parts[0] not in (
                "StereoCalibration.exe", "_internal", "third_party", TARGET_TXT
            ):
                continue
            if path.suffix.lower() in (".pth", ".pt", ".onnx", ".safetensors") or any(
                s in rel.as_posix().lower() for s in ("fastfoundation", "ffs_worker", "torch", "calibration_latest")
            ):
                raise SystemExit(f"不允许分发 {rel}")
            zf.write(path, Path("StereoCalibration") / rel)
    tmp.replace(ZIP_PATH)

    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"已生成: {ZIP_PATH} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
