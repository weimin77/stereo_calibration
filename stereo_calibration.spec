# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 Windows 免安装运行目录 dist/StereoCalibration。"""

import os
import ctypes
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

project_dir = os.path.abspath(SPECPATH)
runtime = Path(project_dir) / "build" / "win64" / "runtime"
if sys.platform != "win32" or sys.maxsize <= 2**32:
    raise SystemExit("请使用 Windows 64 位 Python 打包")
native = ctypes.CDLL(str(runtime / "stereo_imaging.dll"))
for name in ("open_profile", "close", "run_isp_f32_m", "set_profile", "load_sgbm_detail",
             "rgb_near_stream", "census5", "rectify_gray", "rectify_precision",
             "precision_reference", "reproject_disparity"):
    getattr(native, "imaging_" + name)
if hasattr(native, "imaging_rectify_ffs") or hasattr(native, "imaging_reproject_ffs"):
    raise SystemExit("请用 STEREO_CLASSIC_ONLY=ON 重新构建 Windows 成像库")

a = Analysis(
    [os.path.join(project_dir, "run.py")],
    pathex=[project_dir],
    binaries=[(str(runtime / name), ".") for name in ("stereo_imaging.dll", "ffmpeg.exe")],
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
    excludes=["tkinter", "pytest", "app.fastfoundation", "app.ffs_worker", "torch", "torchvision", "timm"],
    noarchive=False,
)
if any(name.startswith(("app.fastfoundation", "app.ffs_worker", "torch", "timm")) for name, *_ in a.pure):
    raise SystemExit("发现未允许的推理依赖，停止打包")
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
