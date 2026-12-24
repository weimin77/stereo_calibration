# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 Windows 免安装运行目录 dist/StereoCalibration。"""

import os

from PyInstaller.utils.hooks import collect_submodules

project_dir = os.path.abspath(SPECPATH)

a = Analysis(
    [os.path.join(project_dir, "run.py")],
    pathex=[project_dir],
    binaries=[],
    datas=[(os.path.join(project_dir, "app", "static"), os.path.join("app", "static"))],
    hiddenimports=collect_submodules("uvicorn") + [
        "app.server",
        "app.session",
        "app.camera",
        "app.calibration",
        "app.checkerboard",
        "app.config",
        "app.samples",
        "app.synthetic",
        "app.usb_forward",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)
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
