"""USB 相机枚举、独立采集线程与虚拟相机。"""

from __future__ import annotations

import glob
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .synthetic import BoardSpec, VirtualStereoRig
from .usb_forward import (
    UsbForwardError,
    is_wsl,
    run_powershell,
    windows_devices,
)

VIRTUAL_PREFIX = "virtual:"
VIRTUAL_DEVICES = [
    {"id": "virtual:left", "label": "虚拟左相机（演示/测试）", "kind": "virtual"},
    {"id": "virtual:right", "label": "虚拟右相机（演示/测试）", "kind": "virtual"},
]


@dataclass
class Frame:
    image: np.ndarray
    timestamp: float
    seq: int


def _capture_backend() -> int:
    if sys.platform.startswith("linux"):
        return cv2.CAP_V4L2
    if sys.platform == "win32":
        return cv2.CAP_DSHOW
    if sys.platform == "darwin":
        return cv2.CAP_AVFOUNDATION
    return cv2.CAP_ANY


# 保留旧名称供测试与外部引用
_is_wsl = is_wsl
_run_powershell = run_powershell


_WIN_NAMES_CACHE: tuple[float, list[str] | None] | None = None
WIN_NAMES_TTL_S = 60.0
WINDOWS_FALLBACK_INDICES = 6


_NON_CAMERA_KEYWORDS = ("scanner", "扫描仪", "扫描")


def _filter_camera_names(lines: list[str]) -> list[str]:
    """过滤掉扫描仪等非视频采集设备，只保留相机类设备名称。"""
    out: list[str] = []
    for line in lines:
        name = line.strip()
        if not name:
            continue
        low = name.lower()
        if any(k in low for k in _NON_CAMERA_KEYWORDS):
            continue
        out.append(name)
    return out


def _windows_camera_names(use_cache: bool = True, max_age_s: float = WIN_NAMES_TTL_S) -> list[str] | None:
    """通过 PnP 设备枚举读取 Windows 相机名称列表，失败返回 None。

    仅枚举 Camera 类设备并过滤扫描仪等非视频采集设备；结果仅用于诊断展示，
    不会与 DirectShow 采集索引强行对应。
    手动刷新设备时传入 use_cache=False 绕过缓存，重新启动 PowerShell 枚举。
    """
    global _WIN_NAMES_CACHE
    now = time.monotonic()
    if use_cache and _WIN_NAMES_CACHE is not None and now - _WIN_NAMES_CACHE[0] < max_age_s:
        cached = _WIN_NAMES_CACHE[1]
        return list(cached) if cached is not None else None
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-PnpDevice -Class Camera -Status OK "
        "| Where-Object { $_.FriendlyName } | Select-Object -ExpandProperty FriendlyName"
    )
    out = _run_powershell(script)
    if out is None:
        _WIN_NAMES_CACHE = (time.monotonic(), None)
        return None
    names = _filter_camera_names([line for line in out.splitlines()])
    _WIN_NAMES_CACHE = (time.monotonic(), names)
    return list(names)


def _linux_video_devices(dev_pattern: str = "/dev/video*",
                         sys_root: str | Path = "/sys/class/video4linux") -> list[dict]:
    """枚举 /dev/video* 中的视频采集节点，跳过 V4L2 metadata 节点。"""
    sys_root = Path(sys_root)
    devices: list[dict] = []
    paths = sorted(
        glob.glob(dev_pattern),
        key=lambda p: int(m.group(1)) if (m := re.search(r"(\d+)$", p)) else 0,
    )
    for path in paths:
        m = re.search(r"(\d+)$", path)
        if not m:
            continue
        num = int(m.group(1))
        sys_dir = sys_root / f"video{num}"
        index_file = sys_dir / "index"
        try:
            if index_file.exists() and index_file.read_text().strip() != "0":
                continue  # 跳过 V4L2 的 metadata 节点
        except OSError:
            pass
        name = f"Video {num}"
        try:
            name = (sys_dir / "name").read_text().strip() or name
        except OSError:
            pass
        devices.append({
            "id": str(num),
            "label": f"{name} (/dev/video{num})",
            "kind": "usb",
        })
    return devices


def _indexed_devices(fallback_count: int = WINDOWS_FALLBACK_INDICES) -> list[dict]:
    """按采集索引列出候选设备（DirectShow / AVFoundation 等后端按索引打开）。

    PnP 名称的顺序与数量不等同于 DirectShow 的采集索引顺序，因此这里只使用通用索引名称，
    PnP 名称仅放在诊断信息中供参考。
    """
    return [
        {"id": str(i), "label": f"Camera {i}", "kind": "usb"}
        for i in range(fallback_count)
    ]


def enumerate_devices(refresh: bool = False) -> tuple[list[dict], dict]:
    """枚举相机设备并给出环境诊断信息，返回 (设备列表, 诊断字典)。

    refresh=True 时强制重新枚举（跳过 Windows PnP 名称缓存）。
    diagnostics 字段：
      camera_count    实际检测到的可用相机数量；None 表示当前环境无法判定（枚举失败/索引型后端）
      candidate_count 设备列表中列出的 USB 候选索引数量
      pnp_cameras     Windows PnP 检测到的相机名称（仅诊断，与采集索引不保证对应）
      host_cameras    WSL 下 Windows 主机检测到的相机名称
    """
    devices: list[dict] = []
    diag: dict = {
        "platform": sys.platform,
        "is_wsl": False,
        "camera_count": None,
        "candidate_count": 0,
        "pnp_cameras": None,
        "host_cameras": None,
        "hint": None,
    }
    if sys.platform.startswith("linux"):
        wsl = _is_wsl()
        diag["is_wsl"] = wsl
        devices = _linux_video_devices()
        diag["camera_count"] = len(devices)
        if wsl:
            # WSL 内通过 usbipd-win 转发 Windows 相机：未转发的相机类设备作为可选项，
            # 连接时自动 bind/attach 并解析为 /dev/videoN
            forwarded: list[str] = []
            try:
                win_devs = windows_devices(force=refresh)
                diag["windows_usb_devices"] = [d.to_dict() for d in win_devs]
                for d in win_devs:
                    if not d.is_camera:
                        continue
                    if d.attached:
                        # 已转发进 WSL 的相机已作为 /dev/videoN 节点列出，不再重复添加
                        forwarded.append(f"{d.busid}({d.description})")
                        continue
                    devices.append({
                        "id": f"usbip:{d.busid}",
                        "label": f"{d.description} ({d.busid}，USB 转发)",
                        "kind": "usbip",
                    })
                diag["usb_forward_ready"] = True
            except UsbForwardError as exc:
                diag["usb_forward_ready"] = False
                diag["usb_forward_error"] = str(exc)
            diag["forwarded_devices"] = forwarded
            pending = [d for d in devices if d["kind"] == "usbip"]
            if not diag["camera_count"] and pending:
                names = "、".join(d["label"] for d in pending)
                diag["hint"] = (
                    f"WSL 中尚未接入相机，但检测到 Windows 主机相机：{names}。"
                    "在左侧选择两个相机设备并点击“应用设置并连接”，"
                    "程序会自动通过 USB/IP 转发（首次绑定需要管理员权限，会弹出 UAC 确认），"
                    "或在“WSL USB 转发”列表中先转发。"
                )
            elif not devices:
                err = diag.get("usb_forward_error")
                if err:
                    diag["hint"] = f"WSL 内未发现 /dev/video* 设备，且 USB 转发暂不可用：{err}"
                else:
                    host = _windows_camera_names(use_cache=not refresh)
                    diag["host_cameras"] = host
                    if host:
                        diag["hint"] = (
                            f"当前后端运行在 WSL 内，无法直接访问 Windows 主机的 USB 相机"
                            f"（Windows 检测到 {len(host)} 个：{'、'.join(host)}）。"
                            "请安装 usbipd-win 后通过 USB 转发接入，或在 Windows 上直接运行本程序"
                            "（pip install -r requirements.txt 后执行 python run.py），再用浏览器打开 http://localhost:8000。"
                        )
                    else:
                        diag["hint"] = (
                            "当前后端运行在 WSL 内，未发现 /dev/video* 设备，也未检测到可转发的 Windows 相机。"
                            "请确认相机已连接，或安装 usbipd-win 后通过 USB 转发接入。"
                        )
        else:
            if not devices:
                diag["hint"] = (
                    "未发现 /dev/video* 设备。请确认相机已连接、内核已加载 uvcvideo 模块，"
                    "且当前用户属于 video 组（可用 v4l2-ctl --list-devices 或 ls /dev/video* 检查）。"
                )
    elif sys.platform == "win32":
        # DirectShow 按索引打开，OpenCV 未提供设备名枚举；列出候选索引 0~5，
        # PnP 名称只用于诊断展示（顺序与索引不保证一致）
        devices = _indexed_devices()
        pnp = _windows_camera_names(use_cache=not refresh)
        diag["pnp_cameras"] = pnp
        diag["camera_count"] = None if pnp is None else len(pnp)
        if pnp is None:
            diag["hint"] = "未能读取 Windows 相机名称列表，已列出候选索引 0~5，请逐个选择能正常预览的索引。"
        elif len(pnp) == 0:
            diag["hint"] = "Windows 未检测到已启用的相机，请检查相机连接与系统相机权限。"
        else:
            diag["hint"] = (
                f"Windows 检测到 {len(pnp)} 个相机（{'、'.join(pnp)}）。"
                "DirectShow 采集索引顺序可能与名称顺序不同，请分别选择左右设备并确认预览画面。"
            )
    else:
        devices = _indexed_devices()
        if sys.platform == "darwin":
            diag["hint"] = "macOS 需在“系统设置 → 隐私与安全性 → 相机”中授权终端或 Python 访问相机。"
    diag["candidate_count"] = len(devices)
    devices.extend(dict(d) for d in VIRTUAL_DEVICES)
    return devices, diag


def list_devices(refresh: bool = False) -> list[dict]:
    """枚举可用相机设备。虚拟相机始终列出，便于无硬件时演示和测试。"""
    return enumerate_devices(refresh=refresh)[0]


class CameraStream:
    """单个 USB 相机采集线程，支持掉线自动重连与错误上报。"""

    def __init__(self, side: str, device: str, width: int, height: int, fps: int):
        self.side = side
        self.device = device
        self.requested_width = width
        self.requested_height = height
        self.requested_fps = fps
        self._cap: cv2.VideoCapture | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._frame: Frame | None = None
        self._seq = 0
        self._state = "connecting"
        self._error: str | None = None
        self._warning: str | None = None
        self._width = 0
        self._height = 0
        self._timestamps: deque[float] = deque(maxlen=20)
        self._thread: threading.Thread | None = None

    # ---- 生命周期 ----
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"cam-{self.side}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self._close()
        with self._lock:
            self._state = "stopped"
            self._frame = None

    def is_active(self) -> bool:
        """采集线程仍被期望继续工作（含重连中），用于前后端保持取流。"""
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    # ---- 数据访问 ----
    def latest(self) -> Frame | None:
        with self._lock:
            return self._frame

    def status(self) -> dict:
        with self._lock:
            now = time.monotonic()
            ts = list(self._timestamps)
            fps = 0.0
            if len(ts) >= 2 and ts[-1] > ts[0]:
                fps = (len(ts) - 1) / (ts[-1] - ts[0])
            return {
                "side": self.side,
                "device": self.device,
                "kind": "usb",
                "state": self._state,
                "connected": self._state == "connected" and self._frame is not None,
                "width": self._width,
                "height": self._height,
                "fps": round(float(fps), 1),
                "requested_width": self.requested_width,
                "requested_height": self.requested_height,
                "requested_fps": self.requested_fps,
                "error": self._error,
                "warning": self._warning,
                "frame_age_ms": round((now - self._frame.timestamp) * 1000.0, 1) if self._frame else None,
            }

    # ---- 内部实现 ----
    def _set_state(self, state: str, error: str | None = None) -> None:
        with self._lock:
            self._state = state
            self._error = error

    def _open(self) -> tuple[cv2.VideoCapture | None, str | None]:
        source: int | str = int(self.device) if self.device.isdigit() else self.device
        cap = cv2.VideoCapture(source, _capture_backend())
        if not cap.isOpened():
            cap.release()
            return None, f"无法打开相机 {self.device}（设备可能被占用或不存在）"
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter.fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.requested_width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.requested_height)
        cap.set(cv2.CAP_PROP_FPS, self.requested_fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        ok, frame = cap.read()
        if not ok or frame is None:
            cap.release()
            return None, f"相机 {self.device} 打开成功但读取图像失败（可能被其他程序占用）"
        h, w = frame.shape[:2]
        warning = None
        if (w, h) != (self.requested_width, self.requested_height):
            warning = (f"相机 {self.device} 实际分辨率 {w}x{h} 与请求的 "
                       f"{self.requested_width}x{self.requested_height} 不一致")
        with self._lock:
            self._width, self._height = w, h
            self._warning = warning
        return cap, None

    def _close(self) -> None:
        cap, self._cap = self._cap, None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def _run(self) -> None:
        failures = 0
        retry_delay = 1.5
        while not self._stop.is_set():
            if self._cap is None:
                cap, err = self._open()
                if cap is None:
                    self._set_state("reconnecting", f"{err}，正在自动重试…")
                    self._stop.wait(retry_delay)
                    continue
                self._cap = cap
                failures = 0
                self._set_state("connected", None)

            ok, image = self._cap.read()
            if not ok or image is None:
                failures += 1
                if failures >= 8:
                    self._close()
                    self._set_state("reconnecting", f"相机 {self.device} 读取失败，设备可能已断开，正在重连…")
                    self._stop.wait(0.5)
                else:
                    self._stop.wait(0.01)
                continue

            failures = 0
            now = time.monotonic()
            with self._lock:
                self._seq += 1
                self._frame = Frame(image=image, timestamp=now, seq=self._seq)
                self._timestamps.append(now)
                h, w = image.shape[:2]
                if (w, h) != (self._width, self._height):
                    self._width, self._height = w, h
                    if (w, h) != (self.requested_width, self.requested_height):
                        self._warning = (f"相机 {self.device} 实际分辨率 {w}x{h} 与请求的 "
                                         f"{self.requested_width}x{self.requested_height} 不一致")
                    else:
                        self._warning = None
                if self._state != "connected":
                    self._state = "connected"
                    self._error = None
        self._close()


class VirtualRigHub:
    """共享虚拟双目相机真值模型，左右虚拟相机按同一时间轴与帧节拍渲染。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rigs: dict[tuple[int, int], VirtualStereoRig] = {}
        self.t0 = time.monotonic()

    def _rig(self, width: int, height: int) -> VirtualStereoRig:
        key = (width, height)
        rig = self._rigs.get(key)
        if rig is None:
            rig = VirtualStereoRig(width, height)
            self._rigs[key] = rig
        return rig

    def render(self, side: str, width: int, height: int,
               cols: int, rows: int, square_size_mm: float,
               t: float | None = None) -> np.ndarray:
        with self._lock:
            rig = self._rig(width, height)
            board = BoardSpec(cols, rows, square_size_mm)
            if t is None:
                t = time.monotonic() - self.t0
            rvec, tvec = rig.pose_at(t)
            return rig.render_side(side, rvec, tvec, board)


class VirtualPairSource:
    """虚拟双目帧源：单个线程按固定节拍成对渲染左右图像，时间戳完全同步。"""

    def __init__(self, width: int, height: int, fps: int, hub: VirtualRigHub, board_getter):
        self.requested_width = width
        self.requested_height = height
        self.requested_fps = fps
        self.effective_fps = max(1, min(fps, 20))
        self._hub = hub
        self._board_getter = board_getter
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._frames: dict[str, Frame | None] = {"left": None, "right": None}
        self._seq = 0
        self._state = "connecting"
        self._error: str | None = None
        self._timestamps = {side: deque(maxlen=20) for side in ("left", "right")}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="virtual-stereo-source", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        with self._lock:
            self._state = "stopped"
            self._frames = {"left": None, "right": None}

    def is_active(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def latest(self, side: str) -> Frame | None:
        with self._lock:
            return self._frames.get(side)

    def status(self, side: str) -> dict:
        with self._lock:
            now = time.monotonic()
            ts = list(self._timestamps[side])
            fps = 0.0
            if len(ts) >= 2 and ts[-1] > ts[0]:
                fps = (len(ts) - 1) / (ts[-1] - ts[0])
            frame = self._frames[side]
            return {
                "state": self._state,
                "connected": self._state == "connected" and frame is not None,
                "width": self.requested_width,
                "height": self.requested_height,
                "fps": round(float(fps), 1),
                "error": self._error,
                "frame_age_ms": round((now - frame.timestamp) * 1000.0, 1) if frame else None,
            }

    def _run(self) -> None:
        with self._lock:
            self._state = "connected"
        fps = self.effective_fps
        period = 1.0 / fps
        t0 = self._hub.t0
        while not self._stop.is_set():
            now = time.monotonic()
            idx = int((now - t0) / period)
            tick_time = t0 + idx * period
            try:
                cols, rows, sq = self._board_getter()
                left = self._hub.render("left", self.requested_width, self.requested_height,
                                        cols, rows, sq, t=idx * period)
                right = self._hub.render("right", self.requested_width, self.requested_height,
                                         cols, rows, sq, t=idx * period)
            except Exception as exc:  # pragma: no cover - 防御性处理
                with self._lock:
                    self._state = "reconnecting"
                    self._error = f"虚拟相机渲染失败: {exc}"
                self._stop.wait(0.5)
                continue
            with self._lock:
                self._seq += 1
                self._frames["left"] = Frame(image=left, timestamp=tick_time, seq=self._seq)
                self._frames["right"] = Frame(image=right, timestamp=tick_time, seq=self._seq)
                self._timestamps["left"].append(tick_time)
                self._timestamps["right"].append(tick_time)
                self._state = "connected"
                self._error = None
            remaining = t0 + (idx + 1) * period - time.monotonic()
            if remaining > 0:
                self._stop.wait(remaining)


class VirtualCameraStream:
    """虚拟相机流：封装共享的 VirtualPairSource，接口与 CameraStream 保持一致。"""

    def __init__(self, side: str, device: str, width: int, height: int, fps: int,
                 hub: VirtualRigHub, board_getter, source: VirtualPairSource | None = None):
        self.side = side
        self.device = device
        self.requested_width = width
        self.requested_height = height
        self.requested_fps = fps
        self._source = source or VirtualPairSource(width, height, fps, hub, board_getter)

    def start(self) -> None:
        self._source.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._source.stop(timeout=timeout)

    def is_active(self) -> bool:
        return self._source.is_active()

    def latest(self) -> Frame | None:
        return self._source.latest(self.side)

    def status(self) -> dict:
        st = self._source.status(self.side)
        st.update({
            "side": self.side,
            "device": self.device,
            "kind": "virtual",
            "requested_width": self.requested_width,
            "requested_height": self.requested_height,
            "requested_fps": self.requested_fps,
            "warning": None,
        })
        return st
