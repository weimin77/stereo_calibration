"""会话状态管理：相机连接、实时检测、样本采集、标定任务与结果访问。"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np

logger = logging.getLogger(__name__)

from .calibration import (
    MIN_SAMPLES,
    CalibrationError,
    calibrate_stereo,
    export_json_text,
    export_opencv_yaml,
    export_stereo_vision,
    load_result,
    rectify_preview,
    save_result,
)
from .camera import (
    VIRTUAL_PREFIX,
    BrowserCameraStream,
    CameraStream,
    Frame,
    VirtualCameraStream,
    VirtualPairSource,
    VirtualRigHub,
    enumerate_devices,
)
from .checkerboard import Detection, annotate_frame, detect_in_image
from .config import CAMERA_FIELDS, AppConfig, ConfigStore, capture_root, data_root, validate_update
from .isp import enhance
from .portable import bundled_rig, check_capture_order
from .samples import SampleStore
from .windows_camera import SideBySideStream, WindowsCameraStream
from .windows_controls import LABELS, DriverError, driver_controls
from .windows_devices import common_modes, ffmpeg_path, sbs_modes, windows_cameras

DETECT_INTERVAL_S = 0.10       # 检测最多 10 组/秒，独立于相机和预览
PREVIEW_MAX_DIM = 960
OVERLAY_MAX_AGE_S = 0.25
LOOP_INTERVAL_S = 0.01
AUTO_STABLE_FRAMES = 2
CAPTURE_SYNC_GRACE_S = 0.12
PAIR_WAIT_S = 0.03
RAW_START_TIMEOUT_S = 5.0


class SessionError(Exception):
    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code


def _encode_jpeg(image: np.ndarray, quality: int = 82) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG 编码失败")
    return buf.tobytes()


def _preview_detection(frame: Frame, entry: dict | None) -> Detection | None:
    """静止时复用最近一次检测。移动或过期时隐藏标记，绝不用于采集。"""
    if entry is None or frame.image.shape != entry["image"].shape:
        return None
    det = entry["det"]
    if frame.seq == entry["seq"]:
        return det
    if not 0 <= frame.timestamp - entry["ts"] <= OVERLAY_MAX_AGE_S:
        return None
    if det.ok and det.corners is not None:
        x, y, w, h = cv2.boundingRect(det.corners)
        x, y = max(0, x), max(0, y)
        # 只比较棋盘区域，避免背景移动清除静止棋盘的叠加层。
        roi = np.s_[y:y+h, x:x+w]
        prev = cv2.resize(entry["image"][roi], (96, 72))
        curr = cv2.resize(frame.image[roi], (96, 72))
        if max(cv2.mean(cv2.absdiff(prev, curr))) > 9:
            return None
    return det


def _preview_image(frame: Frame, entry: dict | None, cfg: AppConfig, side: str) -> np.ndarray:
    image = frame.image
    h, w = image.shape[:2]
    det = _preview_detection(frame, entry)
    if max(h, w) > PREVIEW_MAX_DIM:
        scale = PREVIEW_MAX_DIM / max(h, w)
        size = (round(w * scale), round(h * scale))
        image = cv2.resize(image, size, interpolation=cv2.INTER_LINEAR)
        if det is not None and det.corners is not None:
            ratio = np.array([size[0] / w, size[1] / h], np.float32)
            det = replace(det, corners=(det.corners + 0.5) * ratio - 0.5)
    preview = enhance(image, cfg)
    if det is None:
        return preview
    return annotate_frame(preview, det, cfg.board_cols, cfg.board_rows, side.upper())


def _camera_default(side: str, cfg: AppConfig) -> dict:
    return {
        "side": side,
        "device": getattr(cfg, f"{side}_device"),
        "kind": "usb",
        "state": "disconnected",
        "connected": False,
        "width": 0,
        "height": 0,
        "fps": 0.0,
        "requested_width": cfg.width,
        "requested_height": cfg.height,
        "requested_fps": cfg.fps,
        "error": None,
        "warning": None,
        "frame_age_ms": None,
    }


class CalibrationSession:
    def __init__(self, root: Path | str | None = None, auto_connect_virtual: bool = False):
        self.root = Path(root) if root is not None else data_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_store = ConfigStore(self.root)
        profile = capture_root(self.root, self.get_config())
        self.store = SampleStore(profile)
        self.results_dir = profile / "results"
        self._rig_hub = VirtualRigHub()

        self._lock = threading.RLock()
        # 驱动访问与换机互斥，期间不占用帧处理、预览和状态轮询的锁。
        self._device_lock = threading.RLock()
        self._browser_token = None
        self._capture_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._auto_connect_virtual = auto_connect_virtual

        self._cameras: dict[str, CameraStream | VirtualCameraStream | None] = {
            "left": None, "right": None,
        }
        self._processed: dict[str, dict | None] = {"left": None, "right": None}
        self._preview_locks = {side: threading.Lock() for side in self._cameras}
        self._stream_jpeg: dict[str, tuple[int, bytes]] = {}
        self._preview_times = {side: deque(maxlen=60) for side in self._cameras}
        self._last_detect_time = {"left": 0.0, "right": 0.0}
        self._batch_counter = 0

        cfg = self.config_store.get()
        self._auto = {
            "enabled": False,
            "interval_ms": cfg.auto_interval_ms,
            "last_capture_ts": 0.0,
            "stable_count": 0,
        }
        self._last_capture: dict | None = None
        self._last_capture_corners: np.ndarray | None = None

        self._calib: dict = {
            "state": "idle",
            "result": None,
            "error": None,
            "progress": None,
            "samples_version": None,
            "job_id": 0,
        }
        self._rectify_cache: dict | None = None
        self._device_diagnostics: dict = {}
        self.bundled_precision = None
        self._order_checked = False

        self._load_persisted_result()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._process_loop, name="stereo-processor", daemon=True)
        self._thread.start()
        if self._auto_connect_virtual:
            try:
                self.connect({"camera_layout": "dual", "left_device": "virtual:left", "right_device": "virtual:right"})
            except Exception:
                pass

    def shutdown(self) -> None:
        self._stop.set()
        self.disconnect_cameras()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _load_persisted_result(self) -> None:
        result = load_result(self.results_dir)
        if result is None:
            if self._auto_connect_virtual or self.store.count() or self.results_dir.parent != self.root:
                return
            preset = bundled_rig()
            if not preset:
                return
            # 只在首次使用时采用随包采集规格。已有本机设置和新标定优先。
            if not self.config_store.path.exists():
                self.config_store.update(preset["settings"])
            result = {**preset["result"], "bundled": True}
            self.bundled_precision = preset.get("precision")
        self._calib["state"] = "done"
        self._calib["result"] = result
        if self._result_matches_current(result):
            self._calib["samples_version"] = self.store.version
        else:
            self._calib["samples_version"] = -1

    def _board_signature(self, cols: int, rows: int, square: float) -> tuple[int, int, float]:
        return (int(cols), int(rows), round(float(square), 6))

    def _result_board_matches(self, result: dict) -> bool:
        cfg = self.config_store.get()
        b = result.get("board", {})
        return self._board_signature(cfg.board_cols, cfg.board_rows, cfg.square_size_mm) == \
            self._board_signature(b.get("cols", -1), b.get("rows", -1), b.get("square_size_mm", -1))

    def _result_matches_current(self, result: dict) -> bool:
        if result.get("bundled"):
            # 样本编号属于标定原机，不能用接收端同名样本替代。
            return self.store.count() == 0
        if not self._result_board_matches(result):
            return False
        existing = {s["id"] for s in self.store.list()}
        return set(result.get("samples_used", [])) <= existing

    def _result_stale(self) -> bool:
        result = self._calib.get("result")
        if result is None:
            return False
        if self._calib.get("samples_version") != self.store.version:
            return True
        return not self._result_matches_current(result)

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def get_config(self) -> dict:
        return self.config_store.get().to_dict()

    def update_config(self, data: dict) -> dict:
        update = validate_update(data)
        with self._lock:
            cur = self.config_store.get()
            cam_connected = any(
                cam is not None and cam.is_active() for cam in self._cameras.values()
            )
        if cam_connected or cur.camera_layout == "sbs" or update.get("camera_layout") == "sbs":
            changed_cam = any(
                k in update and update[k] != getattr(cur, k) for k in CAMERA_FIELDS
            )
            if changed_cam:
                raise SessionError("相机设备与分辨率设置需通过“应用并连接”生效", 409)
        new_cfg = self.config_store.update(update)
        board_changed = any(
            getattr(new_cfg, k) != getattr(cur, k)
            for k in ("board_cols", "board_rows", "square_size_mm")
        )
        with self._lock:
            self._auto["interval_ms"] = new_cfg.auto_interval_ms
            if board_changed:
                self._reset_detection_locked()
        return new_cfg.to_dict()

    # ------------------------------------------------------------------
    # 相机
    # ------------------------------------------------------------------
    def list_devices(self, refresh: bool = False) -> list[dict]:
        return self.get_devices(refresh)["devices"]

    def get_devices(self, refresh: bool = False) -> dict:
        """单次枚举同时返回设备列表与诊断信息，避免并发请求下两者来自不同次枚举。"""
        devices, diag = enumerate_devices(refresh=refresh, root=self.root)
        with self._lock:
            self._device_diagnostics = diag
        return {"devices": devices, "diagnostics": dict(diag)}

    def device_diagnostics(self) -> dict:
        with self._lock:
            return dict(self._device_diagnostics)

    def _board_getter(self):
        cfg = self.config_store.get()
        return cfg.board_cols, cfg.board_rows, cfg.square_size_mm

    def camera_modes(self, left: str, right: str, layout: str = "dual") -> list[dict]:
        exe = ffmpeg_path(self.root)
        devices = windows_cameras(exe)
        if layout == "sbs" and left == right and left in devices:
            return sbs_modes(exe, devices[left][1])
        if layout != "dual" or left == right or left not in devices or right not in devices:
            raise SessionError("请刷新设备并核对相机和采集方式")
        return common_modes(exe, devices[left][1], devices[right][1])

    def camera_controls(self, payload: dict | None = None) -> dict:
        with self._device_lock:
            cameras = self._cameras
            if not all(isinstance(cam, WindowsCameraStream) and cam.status()["connected"]
                       for cam in cameras.values()):
                raise SessionError("请先连接 Windows 直连相机并等待画面就绪", 409)
            connection = {side: cam.control_id for side, cam in cameras.items()}
            changes = None
            if payload is not None:
                if payload.get("connection") != connection:
                    raise SessionError("相机连接已变更，请重新读取硬件参数", 409)
                if set(payload) != {"connection", "changes"} or not payload["changes"]:
                    raise SessionError("请指定要修改的硬件参数")
                changes = payload["changes"]
            try:
                paths = {k: c.path for k, c in cameras.items()}
                if isinstance(cameras["left"], SideBySideStream):
                    del paths["right"]  # 拼接设备只有一组硬件控制
                controls = driver_controls(paths, changes)
            except DriverError as exc:
                raise SessionError(str(exc), 503) from exc
            if any(cam.status()["control_id"] != connection[k] for k, cam in cameras.items()):
                raise SessionError("相机已重连，请重新读取硬件参数", 409)
            return {"connection": connection, "controls": controls, "labels": LABELS}

    def connect_portable_pair(self) -> None:
        """首次启动只自动连接唯一一对同型号 USB 相机，之后严格匹配已保存的设备路径。"""
        try:
            exe = ffmpeg_path(self.root)
            devices = windows_cameras(exe)
            cfg = self.get_config()
            left, right = cfg["left_device"], cfg["right_device"]
            result = self._calib["result"]
            bundled = result and result.get("bundled")
            if left in devices and right in devices and (left != right or cfg["camera_layout"] == "sbs"):
                payload = {"left_device": left, "right_device": right}
                if cfg["camera_layout"] == "sbs":
                    payload["camera_layout"] = "sbs"
                self.connect(payload)
                if bundled:
                    self._verify_portable_order(left, right, result)
                return
            if (left, right) != ("0", "1") or len(devices) != 2 or self.store.count() or (result and not bundled):
                return
            left, right = devices
            paths = [devices[key][1] for key in (left, right)]
            # PnP 路径的第一段标识 USB 型号，后续部分区分具体设备。
            models = [p.lower().split("#") for p in paths]
            if not all(len(m) >= 3 and m[0].endswith("usb") for m in models) or models[0][1] != models[1][1]:
                return
            modes = common_modes(exe, *paths)
            if bundled:
                modes = [m for m in modes if m["size"] == "%dx%d" % tuple(result["image_size"])]
            if not modes:
                return

            def rank(mode):
                w, h = map(int, mode["size"].split("x"))
                return mode["format"] != "mjpeg", abs(w - cfg["width"]) + abs(h - cfg["height"])

            mode = min(modes, key=rank)
            width, height = map(int, mode["size"].split("x"))
            self.connect({"left_device": left, "right_device": right, "width": width, "height": height,
                          "capture_format": mode["format"], "driver_fps": 0})
            if bundled:
                self._verify_portable_order(left, right, result)
        except (SessionError, ValueError, OSError, cv2.error) as exc:
            logger.warning("自动连接未成功，可在页面中手动连接相机。%s", exc)

    def _verify_portable_order(self, left, right, result):
        # USB 枚举顺序可能因电脑而异。仅在启动时核对，不干预用户在页面上的手动选择。
        geometry = self.bundled_precision["result"] if self.bundled_precision else result
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            first, second = (self._cameras[side].latest() for side in ("left", "right"))
            if first and second and abs(first.timestamp - second.timestamp) < .08:
                order = check_capture_order(geometry, first.image, second.image)
                if order == "reverse":
                    self.connect({"left_device": right, "right_device": left})
                self._order_checked = order is not None
                return
            time.sleep(.05)

    def connect(self, data: dict) -> dict:
        with self._device_lock:
            return self._connect(data)

    def _start_raw_pair(self, streams: dict[str, WindowsCameraStream]) -> None:
        # 有些驱动会公布 YUY2 却在启动时不输出任何数据。两路都实际出帧后才保存新配置。
        previous = self.get_config()
        restore = previous["capture_format"] == "mjpeg" and all(
            isinstance(cam, WindowsCameraStream) and cam.is_active() for cam in self._cameras.values()
        )
        self.disconnect_cameras()
        try:
            for stream in dict.fromkeys(streams.values()):
                stream.start()
            deadline = time.monotonic() + RAW_START_TIMEOUT_S
            while time.monotonic() < deadline:
                if all(stream.status()["connected"] for stream in streams.values()):
                    return
                time.sleep(0.05)
        except Exception:
            for stream in dict.fromkeys(streams.values()):
                stream.stop()
            raise
        for stream in dict.fromkeys(streams.values()):
            stream.stop()
        reason = "YUY2 未能获取双目画面，未保存此配置。"
        if restore:
            self._connect({k: previous[k] for k in CAMERA_FIELDS})
            reason += "正在恢复之前的 MJPEG 连接。"
        else:
            reason += "请尝试 MJPEG。"
        raise SessionError(reason, 409)

    def _connect(self, data: dict) -> dict:
        self._order_checked = False
        # 只接受配置字段
        cam_update = {k: v for k, v in data.items() if k in AppConfig.__dataclass_fields__}
        if not cam_update:
            raise SessionError("缺少相机配置参数", 400)
        merged = validate_update({**self.get_config(), **cam_update})
        profile = capture_root(self.root, merged)
        switch = profile != self.results_dir.parent
        if switch and self._calib["state"] == "running":
            raise SessionError("标定过程中不能切换样本库", 409)
        if any(merged[f"{side}_device"].startswith("usbip:") for side in ("left", "right")):
            raise SessionError("此设备配置已失效，请刷新设备并重新选择相机")
        browser = [merged[f"{side}_device"].startswith("browser:") for side in ("left", "right")]
        if any(browser) and not all(browser):
            raise SessionError("浏览器直连需要同时选择两台浏览器相机")
        direct_ids = [merged[f"{side}_device"] for side in ("left", "right")
                      if merged[f"{side}_device"].startswith("dshow:")]
        streams = {}
        if direct_ids:
            exe = ffmpeg_path(self.root)
            direct = windows_cameras(exe)
            if len(direct_ids) != 2 or not all(device in direct for device in direct_ids):
                raise SessionError("所选 Windows 相机不可用，请刷新设备")
            shared = merged["camera_layout"] == "sbs"
            if shared or merged["driver_fps"] or merged["capture_format"] != "mjpeg":
                modes = (sbs_modes(exe, direct[direct_ids[0]][1]) if shared else
                         common_modes(exe, *(direct[key][1] for key in direct_ids)))
                size = f"{merged['width']}x{merged['height']}"
                if not any(m["format"] == merged["capture_format"] and m["size"] == size
                           and merged["driver_fps"] in (0, *m["rates"]) for m in modes):
                    raise SessionError("相机未报告此采集格式、分辨率或驱动帧率，请刷新设备")
            if shared:
                device = direct_ids[0]
                source = SideBySideStream(
                    "sbs", device, 2 * merged["width"], merged["height"], merged["fps"],
                    exe, direct[device][1], merged["capture_format"], merged["driver_fps"],
                )
                streams = {"left": source, "right": source}
            else:
                for side in ("left", "right"):
                    device = merged[f"{side}_device"]
                    streams[side] = WindowsCameraStream(
                        side, device, merged["width"], merged["height"], merged["fps"],
                        exe, direct[device][1], merged["capture_format"], merged["driver_fps"],
                    )
            if merged["capture_format"] == "yuyv422":
                self._start_raw_pair(streams)
        else:
            cam_update.update(capture_format="mjpeg", driver_fps=0)
        try:
            with self._capture_lock, self._lock:
                if switch and self._calib["state"] == "running":
                    raise SessionError("标定过程中不能切换样本库", 409)
                store = SampleStore(profile) if switch else self.store
                new_cfg = self.config_store.update(cam_update)
                if switch:
                    self._reset_detection_locked()
                    self._auto["enabled"] = False
                    self._last_capture = self._last_capture_corners = None
                    self._rectify_cache = self.bundled_precision = None
                    self.store = store
                    self.results_dir = profile / "results"
                    self._calib.update(state="idle", result=None, error=None, progress=None, samples_version=None)
                    self._load_persisted_result()
        except Exception:
            for stream in dict.fromkeys(streams.values()):
                stream.stop()
            raise
        self.disconnect_cameras()
        with self._lock:
            self._reset_detection_locked()
            self._auto["enabled"] = False
            self._auto["stable_count"] = 0
            virtual_source: VirtualPairSource | None = None
            for side in ("left", "right"):
                configured = getattr(new_cfg, f"{side}_device")
                device = configured
                if streams:
                    stream = streams[side]
                elif all(browser):
                    stream = BrowserCameraStream(
                        side, device, new_cfg.width, new_cfg.height, new_cfg.fps
                    )
                elif configured.startswith(VIRTUAL_PREFIX):
                    if virtual_source is None:
                        virtual_source = VirtualPairSource(
                            new_cfg.width, new_cfg.height, new_cfg.fps,
                            self._rig_hub, self._board_getter,
                        )
                    stream = VirtualCameraStream(
                        side, configured, new_cfg.width, new_cfg.height, new_cfg.fps,
                        self._rig_hub, self._board_getter, source=virtual_source,
                    )
                else:
                    stream = CameraStream(
                        side, device, new_cfg.width, new_cfg.height, new_cfg.fps
                    )
                self._cameras[side] = stream
            for stream in dict.fromkeys(self._cameras.values()):
                if not stream.is_active():
                    stream.start()
            result = self.status()
            if all(browser):
                self._browser_token = secrets.token_urlsafe()
                result["browser_token"] = self._browser_token
            return result

    def push_browser_pair(self, token: str, left: bytes, right: bytes, delta_ms: float) -> None:
        with self._lock:
            if not token or token != self._browser_token:
                raise SessionError("浏览器连接已失效，请重新连接", 409)
            cfg = self.config_store.get()
        if not -1000 <= delta_ms <= 1000:
            raise SessionError("左右画面时间差无效")
        images = []
        for data in (left, right):
            # 只接受浏览器画布输出的指定尺寸 PNG，在解码前限制尺寸。
            if (not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                    or int.from_bytes(data[16:20], "big") != cfg.width
                    or int.from_bytes(data[20:24], "big") != cfg.height
                    or len(data) > cfg.width * cfg.height * 5 + 4096):
                raise SessionError("浏览器画面格式或尺寸与设置不符")
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if image is None or image.shape[:2] != (cfg.height, cfg.width):
                raise SessionError("浏览器画面解码失败")
            images.append(image)
        with self._lock:
            if token != self._browser_token:
                raise SessionError("浏览器连接已失效", 409)
            now = time.monotonic()
            self._cameras["left"].push(images[0], now - max(0, delta_ms) / 1000)
            self._cameras["right"].push(images[1], now + min(0, delta_ms) / 1000)

    def disconnect_cameras(self) -> None:
        with self._device_lock:
            self._disconnect_cameras()

    def _disconnect_cameras(self) -> None:
        with self._lock:
            self._browser_token = None
            cams = [cam for cam in self._cameras.values() if cam is not None]
            self._cameras = {"left": None, "right": None}
            self._reset_detection_locked()
            self._auto["enabled"] = False
            self._auto["stable_count"] = 0
        for cam in dict.fromkeys(cams):
            try:
                cam.stop()
            except Exception:
                pass

    def _reset_detection_locked(self) -> None:
        self._processed = {"left": None, "right": None}
        self._stream_jpeg.clear()
        for times in self._preview_times.values():
            times.clear()
        self._last_detect_time = {"left": 0.0, "right": 0.0}
        self._auto["stable_count"] = 0

    def _camera_active(self, side: str) -> bool:
        with self._lock:
            cam = self._cameras.get(side)
        return cam is not None and cam.is_active()

    def get_stream_jpeg(self, side: str) -> bytes | None:
        """按需分路编码最新帧。多个客户端共享同一份 JPEG，慢客户端不积压旧帧。"""
        with self._preview_locks[side]:
            with self._lock:
                cam = self._cameras[side]
                if isinstance(cam, SideBySideStream):
                    frame = cam.latest_pair()[0 if side == "left" else 1]
                else:
                    frame = cam.latest() if cam is not None else None
                if frame is None:
                    return None
                cached = self._stream_jpeg.get(side)
                if cached is not None and cached[0] == frame.seq:
                    return cached[1]
                processed = self._processed
                entry = processed[side]
                cfg = self.config_store.get()
            jpeg = _encode_jpeg(_preview_image(frame, entry, cfg, side))
            with self._lock:
                if self._cameras[side] is not cam or self._processed is not processed:
                    return None
                self._stream_jpeg[side] = (frame.seq, jpeg)
                self._preview_times[side].append(time.monotonic())
                return jpeg

    def _cameras_status_locked(self, cfg: AppConfig) -> dict:
        out = {}
        for side in ("left", "right"):
            cam = self._cameras.get(side)
            if isinstance(cam, SideBySideStream):
                out[side] = cam.eye_status(side)
            else:
                out[side] = cam.status() if cam is not None else _camera_default(side, cfg)
        return out

    # ------------------------------------------------------------------
    # 实时处理线程
    # ------------------------------------------------------------------
    def _process_loop(self) -> None:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="board") as pool:
            while not self._stop.is_set():
                loop_start = time.monotonic()
                try:
                    self._process_once(pool)
                except Exception:
                    logger.exception("实时处理循环出错")
                remaining = LOOP_INTERVAL_S - (time.monotonic() - loop_start)
                if remaining > 0:
                    self._stop.wait(remaining)

    def _process_once(self, pool: ThreadPoolExecutor | None = None) -> None:
        with self._lock:
            cams = dict(self._cameras)
            if cams["left"] is None and cams["right"] is None:
                return
            # 重置检测时会替换这两个字典。耗时检测始终使用同一批状态。
            processed = self._processed
            last_detect = self._last_detect_time
            cfg = self.config_store.get()
            shared = isinstance(cams["left"], SideBySideStream)
            if shared:
                left, right = cams["left"].latest_pair()
                frames = {"left": left, "right": right}
            else:
                frames = {side: cam.latest() if cam is not None else None for side, cam in cams.items()}

        pending: list[str] = []
        now = time.monotonic()
        for side in ("left", "right"):
            frame = frames[side]
            if frame is None:
                continue
            prev = processed[side]
            if prev is not None and prev["seq"] == frame.seq:
                continue
            if now - last_detect[side] < DETECT_INTERVAL_S:
                continue
            pending.append(side)

        # 只有一个相机有新帧时，短暂等待另一侧新帧到达，尽量让左右画面同批处理
        if shared and len(pending) != 2:
            return
        if len(pending) == 1 and cams["left"] is not None and cams["right"] is not None:
            other = "right" if pending[0] == "left" else "left"
            other_cam = cams[other]
            other_prev = processed[other]
            wait_deadline = time.monotonic() + PAIR_WAIT_S
            while other_cam is not None and time.monotonic() < wait_deadline:
                f = other_cam.latest()
                if f is not None and (other_prev is None or f.seq != other_prev["seq"]):
                    if time.monotonic() - last_detect[other] >= DETECT_INTERVAL_S:
                        frames[other] = f
                        pending.append(other)
                    break
                time.sleep(0.002)

        if not pending:
            return

        # 只在当前批次内并行，下一批直接取相机最新帧。
        def detect(side: str) -> Detection:
            return detect_in_image(frames[side].image, cfg.board_cols, cfg.board_rows)

        detect_started = time.monotonic()
        results = pool.map(detect, pending) if pool and len(pending) == 2 else map(detect, pending)
        processed_entries: dict[str, dict] = {}
        for side, det in zip(pending, results, strict=True):
            frame = frames[side]
            h, w = frame.image.shape[:2]
            processed_entries[side] = {
                "seq": frame.seq,
                "ts": frame.timestamp,
                "det": det,
                "image": frame.image,
                "width": w,
                "height": h,
                "batch": -1,
                "store": self.store,
            }
            last_detect[side] = detect_started

        now = time.monotonic()
        capture_candidate = None
        with self._lock:
            if self._processed is not processed:
                return  # 棋盘参数或相机已改变，旧检测结果不得写回新会话。
            stored_sides: list[str] = []
            for side, entry in processed_entries.items():
                if self._cameras.get(side) is not cams[side]:
                    continue  # 处理期间相机已被断开或重连，丢弃过期结果
                cur = self._processed[side]
                if cur is None or entry["seq"] >= cur["seq"]:
                    self._processed[side] = entry
                    stored_sides.append(side)
            if len(stored_sides) == 2:
                self._batch_counter += 1
                for side in stored_sides:
                    self._processed[side]["batch"] = self._batch_counter
            elif len(stored_sides) == 1:
                self._processed[stored_sides[0]]["batch"] = -1

            L = self._processed["left"]
            R = self._processed["right"]
            virtual_pair = (
                isinstance(cams["left"], VirtualCameraStream)
                and isinstance(cams["right"], VirtualCameraStream)
            )
            auto_ok = (
                self._auto["enabled"]
                and L is not None and R is not None
                and L["det"].ok and R["det"].ok
                and (L["width"], L["height"]) == (R["width"], R["height"])
                and max(now - L["ts"], now - R["ts"]) <= 0.8
                and abs(L["ts"] - R["ts"]) * 1000.0 <= cfg.max_sync_diff_ms
                and (not virtual_pair or (L["batch"] == R["batch"] and L["batch"] > 0))
            )
            if auto_ok:
                self._auto["stable_count"] += 1
                if self._auto["stable_count"] >= AUTO_STABLE_FRAMES:
                    interval_s = cfg.auto_interval_ms / 1000.0
                    if now - self._auto["last_capture_ts"] >= interval_s:
                        if self._pose_changed(L, cfg.min_pose_change_px):
                            capture_candidate = (L, R)
            else:
                self._auto["stable_count"] = 0

        if capture_candidate is not None:
            try:
                self._capture_from_entries(capture_candidate[0], capture_candidate[1])
            except Exception:
                logger.exception("自动采集保存失败")

    def _pose_changed(self, entry: dict, min_change_px: float) -> bool:
        last = self._last_capture_corners
        corners = entry["det"].corners
        if last is None or corners is None:
            return True
        if last.shape != corners.shape:
            return True
        dist = float(np.mean(np.linalg.norm(corners.astype(np.float64) - last.astype(np.float64), axis=1)))
        return dist >= min_change_px

    # ------------------------------------------------------------------
    # 采集
    # ------------------------------------------------------------------
    def set_auto_capture(self, enabled: bool, interval_ms: int | None = None) -> dict:
        if not isinstance(enabled, bool):
            raise SessionError("enabled 必须是布尔值", 400)
        update = {}
        if interval_ms is not None:
            update["auto_interval_ms"] = interval_ms
        if update:
            self.config_store.update(update)
        with self._lock:
            self._auto["enabled"] = enabled
            self._auto["stable_count"] = 0
            self._auto["interval_ms"] = self.config_store.get().auto_interval_ms
            if not enabled:
                self._auto["last_capture_ts"] = 0.0
            return dict(self._auto, interval_ms=self._auto["interval_ms"])

    def _pair_problem_locked(self) -> str | None:
        cfg = self.config_store.get()
        cams = self._cameras_status_locked(cfg)
        if not cams["left"]["connected"] or not cams["right"]["connected"]:
            return "请先连接左右相机并等待画面就绪"
        L = self._processed["left"]
        R = self._processed["right"]
        now = time.monotonic()
        if L is None or R is None:
            return "正在等待相机画面…"
        if (L["width"], L["height"]) != (R["width"], R["height"]):
            return (f"左右相机分辨率不一致（{L['width']}x{L['height']} 与 "
                    f"{R['width']}x{R['height']}），请设置相同分辨率")
        if max(now - L["ts"], now - R["ts"]) > 1.0:
            return "相机画面已过期，请检查相机状态"
        if not L["det"].ok or not R["det"].ok:
            left_ok, right_ok = L["det"].ok, R["det"].ok
            if left_ok and not right_ok:
                return "右侧未检测到完整棋盘格，请调整棋盘格位置"
            if right_ok and not left_ok:
                return "左侧未检测到完整棋盘格，请调整棋盘格位置"
            return "左右均未检测到完整棋盘格，请让棋盘格完整出现在两个画面中"
        sync_ms = abs(L["ts"] - R["ts"]) * 1000.0
        if sync_ms > cfg.max_sync_diff_ms:
            return f"左右帧时间差过大（{sync_ms:.0f} ms），请稍候重试或降低相机帧率"
        return None

    def _grab_pair_for_capture(self, timeout: float = 0.9):
        deadline = time.monotonic() + timeout
        fallback_since: float | None = None
        problem = "正在等待同步的左右画面…"
        while time.monotonic() < deadline:
            pair = None
            with self._lock:
                reason = self._pair_problem_locked()
                if reason is None:
                    L = self._processed["left"]
                    R = self._processed["right"]
                    if L["batch"] == R["batch"] and L["batch"] > 0:
                        return L, R
                    pair = (L, R)
                    if fallback_since is None:
                        fallback_since = time.monotonic()
                else:
                    problem = reason
                    fallback_since = None
            # 左右帧各自独立到达（非严格同批）时，等待短暂宽限期后使用最新的一对画面
            if pair is not None and fallback_since is not None \
                    and time.monotonic() - fallback_since > CAPTURE_SYNC_GRACE_S:
                return pair
            time.sleep(0.008)
        raise SessionError(problem, 409)

    def _capture_from_entries(self, L: dict, R: dict) -> dict:
        with self._capture_lock:
            if L["store"] is not self.store or R["store"] is not self.store:
                raise SessionError("相机已切换，请重新采集", 409)
            cfg = self.config_store.get()
            if abs(L["ts"] - R["ts"]) * 1000.0 > cfg.max_sync_diff_ms:
                raise SessionError("左右帧时间差过大，无法配对保存", 409)
            sample = self.store.add(
                L["image"], R["image"], L["det"], R["det"],
                cfg.board_cols, cfg.board_rows,
            )
            with self._lock:
                sync_ms = round(abs(L["ts"] - R["ts"]) * 1000.0, 1)
                self._last_capture = {
                    "id": sample["id"],
                    "timestamp": sample["created_at"],
                    "sync_diff_ms": sync_ms,
                }
                self._auto["last_capture_ts"] = time.monotonic()
                self._last_capture_corners = (
                    L["det"].corners.copy() if L["det"].corners is not None else None
                )
            return sample

    def capture(self) -> dict:
        L, R = self._grab_pair_for_capture()
        sample = self._capture_from_entries(L, R)
        return {"sample": sample, "message": f"已采集样本 {sample['id']}"}

    # ------------------------------------------------------------------
    # 样本访问
    # ------------------------------------------------------------------
    def list_samples(self) -> dict:
        samples = self.store.list()
        return {"samples": samples, "count": len(samples), "version": self.store.version}

    def delete_sample(self, sample_id: str) -> dict:
        ok = self.store.delete(sample_id)
        if not ok:
            raise SessionError(f"样本 {sample_id} 不存在", 404)
        return {"deleted": sample_id, "count": self.store.count(), "version": self.store.version}

    def clear_samples(self) -> dict:
        n = self.store.clear()
        with self._lock:
            self._last_capture_corners = None
        return {"deleted": n, "count": self.store.count(), "version": self.store.version}

    def sample_image(self, sample_id: str, side: str, full: bool = False, isp: bool = False) -> bytes:
        if side not in ("left", "right"):
            raise SessionError("side 必须是 left 或 right", 400)
        sample = self.store.get(sample_id)
        if sample is None:
            raise SessionError(f"样本 {sample_id} 不存在", 404)
        cfg = self.config_store.get()
        if not full and not (isp and cfg.isp_enabled):
            return self.store.thumbnail(sample, side)
        img = self.store.load_image(sample, side)
        if isp:
            img = enhance(img, cfg)
        if not full:
            return self.store.encode_thumb(img)
        return _encode_jpeg(img, quality=90)

    # ------------------------------------------------------------------
    # 标定
    # ------------------------------------------------------------------
    def start_calibration(self, data: dict | None = None) -> dict:
        data = data or {}
        if not isinstance(data, dict):
            raise SessionError("请求体必须是 JSON 对象", 400)
        allowed = {"fix_intrinsics", "use_k3", "alpha", "rectify_alpha"}
        unknown = set(data) - allowed
        if unknown:
            raise SessionError(f"未知参数: {', '.join(sorted(unknown))}", 400)
        update = {}
        if "fix_intrinsics" in data:
            update["fix_intrinsics"] = data["fix_intrinsics"]
        if "use_k3" in data:
            update["use_k3"] = data["use_k3"]
        if "alpha" in data:
            update["rectify_alpha"] = data["alpha"]
        if "rectify_alpha" in data:
            update["rectify_alpha"] = data["rectify_alpha"]
        if update:
            self.config_store.update(update)
        with self._lock:
            cfg = self.config_store.get()
            if self._calib["state"] == "running":
                raise SessionError("标定正在进行中，请稍候", 409)
            samples = self.store.list()
            if len(samples) < MIN_SAMPLES:
                raise SessionError(
                    f"样本不足：当前 {len(samples)} 对，至少需要 {MIN_SAMPLES} 对（建议 10~15 对）", 400
                )
            self._auto["enabled"] = False
            self._calib["job_id"] += 1
            job_id = self._calib["job_id"]
            self._calib.update({
                "state": "running",
                "result": None,
                "error": None,
                "progress": {"stage": "准备标定", "current": 0, "total": len(samples)},
                "samples_version": None,
            })
        thread = threading.Thread(
            target=self._run_calibration,
            args=(job_id, samples, cfg),
            name="stereo-calibration",
            daemon=True,
        )
        thread.start()
        return {"state": "running"}

    def _run_calibration(self, job_id: int, samples: list[dict], cfg: AppConfig) -> None:
        def progress(stage: str, current: int, total: int) -> None:
            with self._lock:
                if self._calib["job_id"] == job_id:
                    self._calib["progress"] = {"stage": stage, "current": current, "total": total}

        try:
            result = calibrate_stereo(
                samples, self.store, cfg, progress_cb=progress,
                fix_intrinsics=cfg.fix_intrinsics, alpha=cfg.rectify_alpha, use_k3=cfg.use_k3,
            )
            result["camera_layout"] = cfg.camera_layout
            save_result(result, self.results_dir)
            with self._lock:
                if self._calib["job_id"] != job_id:
                    return
                self._calib.update({
                    "state": "done",
                    "result": result,
                    "error": None,
                    "progress": None,
                    "samples_version": self.store.version,
                })
                self._rectify_cache = None
        except CalibrationError as exc:
            self._calibration_failed(job_id, str(exc))
        except Exception as exc:  # pragma: no cover - 防御性
            self._calibration_failed(job_id, f"标定过程发生异常: {exc}")

    def _calibration_failed(self, job_id: int, message: str) -> None:
        with self._lock:
            if self._calib["job_id"] != job_id:
                return
            self._calib.update({
                "state": "error",
                "result": None,
                "error": message,
                "progress": None,
            })

    def get_calibration(self) -> dict:
        with self._lock:
            result = self._calib["result"]
            summary = None
            if result is not None:
                summary = {
                    "created_at": result.get("created_at"),
                    "created_str": result.get("created_str"),
                    "rms_mono_left": result.get("rms_mono_left"),
                    "rms_mono_right": result.get("rms_mono_right"),
                    "rms_stereo": result.get("rms_stereo"),
                    "baseline_mm": result.get("baseline_mm"),
                    "num_samples_used": result.get("num_samples_used"),
                    "num_samples_total": result.get("num_samples_total"),
                    "warnings": len(result.get("warnings", [])),
                }
            return {
                "state": self._calib["state"],
                "error": self._calib["error"],
                "progress": dict(self._calib["progress"]) if self._calib["progress"] else None,
                "stale": self._result_stale(),
                "summary": summary,
                "result": result,
            }

    def _require_result(self) -> dict:
        with self._lock:
            result = self._calib["result"]
        if result is None:
            raise SessionError("尚无标定结果，请先完成双目标定", 409)
        return result

    def get_rectify_preview(self, sample_id: str | None = None,
                            alpha: float | None = None) -> dict:
        result = self._require_result()
        if alpha is None:
            alpha = float(result.get("rectify_alpha", 0.0))
        try:
            alpha = float(np.clip(float(alpha), 0.0, 1.0))
        except (TypeError, ValueError):
            raise SessionError("alpha 必须是 0~1 的数字", 400)
        if sample_id:
            sample = self.store.get(sample_id)
            if sample is None:
                raise SessionError(f"样本 {sample_id} 不存在", 404)
        else:
            sample = None
            for sid in result.get("samples_used", []):
                cand = self.store.get(sid)
                if cand is not None:
                    sample = cand
                    break
            if sample is None:
                raise SessionError("标定使用的样本已不存在，无法生成校正预览", 409)
        key = (result.get("created_at"), sample["id"], round(alpha, 4))
        with self._lock:
            cache = self._rectify_cache
            if cache is not None and cache["key"] == key:
                return cache["data"]
        try:
            data = rectify_preview(self.store, sample, result, alpha)
        except CalibrationError as exc:
            raise SessionError(str(exc), 409)
        with self._lock:
            self._rectify_cache = {"key": key, "data": data}
        return data

    def export_calibration(self, fmt: str) -> tuple[bytes, str, str]:
        result = self._require_result()
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(result.get("created_at", time.time())))
        if fmt == "stereo_vision":
            return export_stereo_vision(result), f"stereo_vision_{stamp}.zip", "application/zip"
        if fmt == "json":
            data = export_json_text(result).encode("utf-8")
            return data, f"stereo_calibration_{stamp}.json", "application/json"
        if fmt == "yaml":
            path = export_opencv_yaml(result, self.results_dir / "calibration_export.yaml")
            return path.read_bytes(), f"stereo_calibration_{stamp}.yaml", "application/x-yaml"
        raise SessionError("format 仅支持 json、yaml 或 stereo_vision", 400)

    # ------------------------------------------------------------------
    # 状态汇总
    # ------------------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            cfg = self.config_store.get()
            cams = self._cameras_status_locked(cfg)
            now = time.monotonic()
            detections = {}
            for side in ("left", "right"):
                times = self._preview_times[side]
                while times and now - times[0] > 1.0:
                    times.popleft()
                dt = times[-1] - times[0] if len(times) > 1 else 0
                cams[side]["preview_fps"] = round((len(times) - 1) / dt, 1) if dt > 0 else 0.0
                entry = self._processed[side]
                expected = cfg.board_cols * cfg.board_rows
                if entry is None:
                    d = Detection(False)
                    detections[side] = d.to_dict(expected=expected, age_ms=None, image_size=None)
                else:
                    detections[side] = entry["det"].to_dict(
                        expected=expected,
                        age_ms=max(0.0, (now - entry["ts"]) * 1000.0),
                        image_size=(entry["width"], entry["height"]),
                    )
            L, R = self._processed["left"], self._processed["right"]
            pair = {
                "sync_diff_ms": None,
                "resolution_ok": None,
                "both_detected": False,
                "ready": False,
                "reason": None,
            }
            if L is not None and R is not None:
                pair["sync_diff_ms"] = round(abs(L["ts"] - R["ts"]) * 1000.0, 1)
                pair["resolution_ok"] = (L["width"], L["height"]) == (R["width"], R["height"])
                pair["both_detected"] = bool(L["det"].ok and R["det"].ok)
                pair["reason"] = self._pair_problem_locked()
                pair["ready"] = pair["reason"] is None
            else:
                pair["reason"] = self._pair_problem_locked()
            both_connected = bool(cams["left"]["connected"] and cams["right"]["connected"])
            any_active = any(
                cam is not None and cam.is_active() for cam in self._cameras.values()
            )
            result = self._calib["result"]
            summary = None
            if result is not None:
                summary = {
                    "created_at": result.get("created_at"),
                    "created_str": result.get("created_str"),
                    "rms_mono_left": result.get("rms_mono_left"),
                    "rms_mono_right": result.get("rms_mono_right"),
                    "rms_stereo": result.get("rms_stereo"),
                    "baseline_mm": result.get("baseline_mm"),
                    "num_samples_used": result.get("num_samples_used"),
                    "num_samples_total": result.get("num_samples_total"),
                    "warnings": len(result.get("warnings", [])),
                }
            return {
                "config": cfg.to_dict(),
                "bundled_calibration": {
                    "image_size": result["image_size"], "order_checked": self._order_checked,
                    "reversed": result["T"][0][0] > 0,
                } if result and result.get("bundled") else None,
                "cameras": cams,
                "both_connected": both_connected,
                "any_active": any_active,
                "detection": detections,
                "pair": pair,
                "auto_capture": {
                    "enabled": bool(self._auto["enabled"]),
                    "interval_ms": cfg.auto_interval_ms,
                    "stable_count": self._auto["stable_count"],
                },
                "last_capture": dict(self._last_capture) if self._last_capture else None,
                "samples": {"count": self.store.count(), "version": self.store.version},
                "calibration": {
                    "state": self._calib["state"],
                    "stale": self._result_stale(),
                    "error": self._calib["error"],
                    "progress": dict(self._calib["progress"]) if self._calib["progress"] else None,
                    "summary": summary,
                },
            }
