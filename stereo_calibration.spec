# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 Windows 免安装运行目录 dist/StereoCalibration。"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

project_dir = os.path.abspath(SPECPATH)
runtime = Path(project_dir) / "build" / "win64" / "runtime"
if sys.platform != "win32" or sys.maxsize <= 2**32:
    raise SystemExit("请使用 Windows 64 位 Python 打包")
a = Analysis(
    [os.path.join(project_dir, "run.py")],
    pathex=[project_dir],
    binaries=[(str(runtime / "ffmpeg.exe"), ".")],
    datas=[
        (os.path.join(project_dir, "app", "static"), os.path.join("app", "static")),
        (os.path.join(project_dir, "app", "directshow.ps1"), "app"),
    ],
    hiddenimports=collect_submodules("uvicorn") + [
        "app.server",
        "app.session",
        "app.camera",
        "app.calibration",
        "app.checkerboard",
        "app.config",
        "app.samples",
        "app.synthetic",
        "app.windows_devices",
        "app.windows_camera",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)
# 使用独立的 DirectShow 采集程序，OpenCV 仅做静态图像解码和计算。
a.binaries = [entry for entry in a.binaries if "opencv_videoio_ffmpeg" not in entry[0].lower()]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="StereoCalibration",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="StereoCalibration",
)
