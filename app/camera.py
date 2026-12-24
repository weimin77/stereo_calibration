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

VIRTUAL_PREFIX = "virtual:"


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


def list_devices() -> list[dict]:
    """枚举可用相机设备。虚拟相机始终列出，便于无硬件时演示和测试。"""
    devices: list[dict] = []
    if sys.platform.startswith("linux"):
        paths = sorted(
            glob.glob("/dev/video*"),
            key=lambda p: int(m.group(1)) if (m := re.search(r"(\d+)$", p)) else 0,
        )
        for path in paths:
            m = re.search(r"(\d+)$", path)
            if not m:
                continue
            num = int(m.group(1))
            sys_dir = Path(f"/sys/class/video4linux/video{num}")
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
    else:
        for i in range(6):
            devices.append({"id": str(i), "label": f"Camera {i}", "kind": "usb"})

    devices.append({"id": "virtual:left", "label": "虚拟左相机（演示/测试）", "kind": "virtual"})
    devices.append({"id": "virtual:right", "label": "虚拟右相机（演示/测试）", "kind": "virtual"})
    return devices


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
