"""Windows 主机相机枚举与系统检测。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path


def is_wsl(env: dict | None = None, proc_version_path: str | Path = "/proc/version") -> bool:
    """判断当前 Linux 是否运行在 WSL 中（WSL 默认无法访问 Windows 主机的 USB 相机）。"""
    env = os.environ if env is None else env
    if env.get("WSL_DISTRO_NAME") or env.get("WSL_INTEROP"):
        return True
    try:
        content = Path(proc_version_path).read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False
    return "microsoft" in content or "wsl" in content


def run_powershell(script: str, timeout: float = 4.0) -> str | None:
    """调用本机 PowerShell（Windows 原生或 WSL 互操作），失败时返回 None。"""
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe is None:
        fallback = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        if Path(fallback).is_file():
            exe = fallback
    if exe is None:
        return None
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", script],
            check=False, capture_output=True, timeout=timeout, **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def ffmpeg_path(root: Path) -> str | None:
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        # 发行版只运行随包提供的采集程序，不使用工作目录或 PATH 下的同名文件。
        exe = Path(sys._MEIPASS) / "ffmpeg.exe"
        return str(exe) if exe.is_file() else None
    if not is_wsl():
        return None
    config = root / "windows_ffmpeg.txt"
    if config.is_file():
        path = Path(config.read_text(encoding="utf-8").strip())
        if path.is_absolute() and path.name.lower() == "ffmpeg.exe" and os.access(path, os.X_OK):
            return str(path)
        return None
    return shutil.which("ffmpeg.exe")


def windows_cameras(exe: str | None) -> dict[str, tuple[str, str]]:
    if not exe:
        return {}
    try:
        result = subprocess.run(
            [exe, "-nostdin", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    # 相同型号会同名，按设备路径识别，避免重连时索引变化导致左右互换。
    devices = {}
    for name, path in re.findall(r'"([^"\n]+)" \(video\).*?\n[^\n]*Alternative name "([^"\n]+)"',
                                 result.stderr.decode("utf-8", errors="replace")):
        # 发行版仅列出 DirectShow 的物理视频设备，排除软件注册的虚拟摄像头。
        if sys.platform == "win32" and getattr(sys, "frozen", False) and not path.lower().startswith("@device_pnp_"):
            continue
        key = "dshow:" + uuid.uuid5(uuid.NAMESPACE_URL, path).hex
        devices[key] = (f"Windows {len(devices) + 1} · {name}", path)
    return devices


def _video_modes(exe: str, path: str) -> set[tuple[str, str, int, int]]:
    """DirectShow 列出固定尺寸和帧率端点后会主动退出，返回码可能非零。"""
    try:
        result = subprocess.run(
            [exe, "-nostdin", "-hide_banner", "-list_options", "true", "-f", "dshow",
             "-i", f"video={path}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    matches = re.findall(
        r"(?:vcodec|pixel_format)=(mjpeg|yuyv422)\s+min s=(\d+x\d+) fps=(\d+(?:\.\d+)?)"
        r" max s=(\d+x\d+) fps=(\d+(?:\.\d+)?)", result.stderr.decode(errors="replace"),
    )
    return {(fmt, low, round(float(a)), round(float(b))) for fmt, low, a, high, b in matches
            if low == high and float(a) > 0}


def common_modes(exe: str, left: str, right: str) -> list[dict]:
    """只推荐两路共同声明的帧率端点，区间内的帧率未必可选。"""
    left_modes, right_modes = _video_modes(exe, left), _video_modes(exe, right)
    modes = {}
    for fmt, size, lo, hi in left_modes:
        for other, dims, low, high in right_modes:
            if (fmt, size) != (other, dims) or max(lo, low) > min(hi, high):
                continue
            modes.setdefault((fmt, size), set()).update({lo, hi} & {low, high})
    return [{"format": fmt, "size": size, "rates": sorted(f for f in rates if 0 < f <= 120)}
            for (fmt, size), rates in sorted(modes.items())]


def sbs_modes(exe: str, path: str) -> list[dict]:
    """按单目尺寸返回驱动支持的左右拼接规格，排除同一设备的普通单目模式。"""
    modes = {}
    for fmt, size, lo, hi in _video_modes(exe, path):
        width, height = map(int, size.split("x"))
        if width % 4 or height % 2 or width <= 2 * height:
            continue
        if not (160 <= width // 2 <= 4096 and 120 <= height <= 4096):
            continue
        eye = f"{width // 2}x{height}"
        modes.setdefault((fmt, eye), set()).update((lo, hi))
    return [{"format": fmt, "size": eye, "rates": sorted(f for f in rates if 0 < f <= 120)}
            for (fmt, eye), rates in sorted(modes.items())]
