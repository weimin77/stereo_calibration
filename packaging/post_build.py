#!/usr/bin/env python3
"""构建后处理：复制使用说明到运行目录，并生成可分发 zip 压缩包。"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_APP = ROOT / "dist" / "StereoCalibration"
README_TXT = ROOT / "packaging" / "使用说明.txt"
TARGET_TXT = "使用说明.txt"
ZIP_PATH = ROOT / "dist" / "StereoCalibration-Windows-x64.zip"


def main() -> None:
    if not DIST_APP.is_dir():
        raise SystemExit(f"未找到打包目录: {DIST_APP}，请先运行 PyInstaller")
    if README_TXT.is_file():
        shutil.copyfile(README_TXT, DIST_APP / TARGET_TXT)

    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(DIST_APP.rglob("*")):
            if path.is_file():
                zf.write(path, Path("StereoCalibration") / path.relative_to(DIST_APP))

    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"已生成: {ZIP_PATH} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
