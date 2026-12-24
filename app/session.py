"""会话状态管理：相机连接、实时检测、样本采集、标定任务与结果访问。"""

from __future__ import annotations

import logging
import threading
import time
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
    load_result,
    rectify_preview,
    save_result,
)
from .camera import (
    VIRTUAL_PREFIX,
    CameraStream,
    VirtualCameraStream,
    VirtualPairSource,
    VirtualRigHub,
    enumerate_devices,
)
from .checkerboard import Detection, annotate_frame, detect_in_image
from .config import CAMERA_FIELDS, AppConfig, ConfigStore, data_root, validate_update
from .samples import SampleStore
from .usb_forward import USBIP_PREFIX, UsbForwardError, UsbForwardManager

DETECT_INTERVAL_S = 0.045      # 单侧检测节流 (~20fps)
LOOP_INTERVAL_S = 0.01
AUTO_STABLE_FRAMES = 2
CAPTURE_SYNC_GRACE_S = 0.12
PAIR_WAIT_S = 0.03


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
        self.store = SampleStore(self.root)
        self.results_dir = self.root / "results"
        self._rig_hub = VirtualRigHub()

        self._lock = threading.RLock()
        self._capture_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._auto_connect_virtual = auto_connect_virtual

        self._cameras: dict[str, CameraStream | VirtualCameraStream | None] = {
            "left": None, "right": None,
        }
        self._processed: dict[str, dict | None] = {"left": None, "right": None}
        self._stream_jpeg: dict[str, bytes | None] = {"left": None, "right": None}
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
        self.usb_forward = UsbForwardManager(self.root)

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
                self.connect({"left_device": "virtual:left", "right_device": "virtual:right"})
            except Exception:
                pass

    def shutdown(self) -> None:
        self._stop.set()
        self.disconnect_cameras()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            # 把本次会话通过 USB/IP 转发进来的相机归还 Windows
            self.usb_forward.detach_owned()
        except Exception:
            pass

    def _load_persisted_result(self) -> None:
        result = load_result(self.results_dir)
        if result is None:
            return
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
        if cam_connected:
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
        devices, diag = enumerate_devices(refresh=refresh)
        with self._lock:
            self._device_diagnostics = diag
        return devices

    def get_devices(self, refresh: bool = False) -> dict:
        """单次枚举同时返回设备列表与诊断信息，避免并发请求下两者来自不同次枚举。"""
        devices, diag = enumerate_devices(refresh=refresh)
        with self._lock:
            self._device_diagnostics = diag
        return {"devices": devices, "diagnostics": dict(diag)}

    def device_diagnostics(self) -> dict:
        with self._lock:
            return dict(self._device_diagnostics)

    # ------------------------------------------------------------------
    # WSL USB 转发
    # ------------------------------------------------------------------
    def usb_forward_status(self, refresh: bool = False) -> dict:
        return self.usb_forward.status(force=refresh)

    def usb_forward_attach(self, busid: str) -> dict:
        try:
            entry = self.usb_forward.attach(busid)
        except UsbForwardError as exc:
            raise SessionError(str(exc), 409)
        return {"attached": busid, "mapping": entry, "status": self.usb_forward.status()}

    def usb_forward_detach(self, busid: str) -> dict:
        cfg = self.config_store.get()
        using = any(
            getattr(cfg, f"{side}_device") == f"{USBIP_PREFIX}{busid}" for side in ("left", "right")
        )
        if using and self.status()["any_active"]:
            raise SessionError("该设备正在预览/采集中，请先断开相机再归还给 Windows", 409)
        try:
            self.usb_forward.detach(busid)
        except UsbForwardError as exc:
            raise SessionError(str(exc), 409)
        return {"detached": busid, "status": self.usb_forward.status()}

    def _board_getter(self):
        cfg = self.config_store.get()
        return cfg.board_cols, cfg.board_rows, cfg.square_size_mm

    def _resolve_device_nodes(self, cfg: AppConfig) -> dict[str, str]:
        """把配置中的设备标识解析为 CameraStream 可用的设备。

        `usbip:<BUSID>` 会在 WSL 中按需 bind/attach 并映射为 /dev/videoN；
        `virtual:*` 与普通设备索引/路径原样返回。
        """
        nodes: dict[str, str] = {}
        for side in ("left", "right"):
            raw = getattr(cfg, f"{side}_device")
            if raw.startswith(USBIP_PREFIX):
                busid = raw[len(USBIP_PREFIX):]
                try:
                    nodes[side] = self.usb_forward.resolve_device(busid)
                except UsbForwardError as exc:
                    raise SessionError(str(exc), 409)
            else:
                nodes[side] = raw
        if nodes["left"] == nodes["right"]:
            raise SessionError("左右相机不能选择同一个设备", 400)
        return nodes

    def connect(self, data: dict) -> dict:
        # 只接受配置字段
        cam_update = {k: v for k, v in data.items() if k in AppConfig.__dataclass_fields__}
        if not cam_update:
            raise SessionError("缺少相机配置参数", 400)
        new_cfg = self.config_store.update(cam_update)
        # 先解析设备（WSL 下可能触发 USB/IP 转发，耗时较长），失败时保留当前连接
        resolved = self._resolve_device_nodes(new_cfg)
        self.disconnect_cameras()
        with self._lock:
            self._reset_detection_locked()
            self._auto["enabled"] = False
            self._auto["stable_count"] = 0
            virtual_source: VirtualPairSource | None = None
            for side in ("left", "right"):
                configured = getattr(new_cfg, f"{side}_device")
                device = resolved[side]
                if configured.startswith(VIRTUAL_PREFIX):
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
                stream.start()
        return self.status()

    def disconnect_cameras(self) -> None:
        with self._lock:
            cams = [cam for cam in self._cameras.values() if cam is not None]
            self._cameras = {"left": None, "right": None}
            self._reset_detection_locked()
            self._auto["enabled"] = False
            self._auto["stable_count"] = 0
        for cam in cams:
            try:
                cam.stop()
            except Exception:
                pass

    def _reset_detection_locked(self) -> None:
        self._processed = {"left": None, "right": None}
        self._stream_jpeg = {"left": None, "right": None}
        self._last_detect_time = {"left": 0.0, "right": 0.0}
        self._auto["stable_count"] = 0

    def _camera_active(self, side: str) -> bool:
        with self._lock:
            cam = self._cameras.get(side)
        return cam is not None and cam.is_active()

    def get_stream_jpeg(self, side: str) -> bytes | None:
        with self._lock:
            return self._stream_jpeg.get(side)

    def _cameras_status_locked(self, cfg: AppConfig) -> dict:
        out = {}
        for side in ("left", "right"):
            cam = self._cameras.get(side)
            out[side] = cam.status() if cam is not None else _camera_default(side, cfg)
        return out

    # ------------------------------------------------------------------
    # 实时处理线程
    # ------------------------------------------------------------------
    def _process_loop(self) -> None:
        while not self._stop.is_set():
            loop_start = time.monotonic()
            try:
                self._process_once()
            except Exception:
                logger.exception("实时处理循环出错")
            elapsed = time.monotonic() - loop_start
            remaining = LOOP_INTERVAL_S - elapsed
            if remaining > 0:
                self._stop.wait(remaining)

    def _process_once(self) -> None:
        with self._lock:
            cams = dict(self._cameras)
        if cams["left"] is None and cams["right"] is None:
            return
        frames = {
            side: (cams[side].latest() if cams[side] is not None else None)
            for side in ("left", "right")
        }
        cfg = self.config_store.get()

        pending: list[str] = []
        now = time.monotonic()
        for side in ("left", "right"):
            frame = frames[side]
            if frame is None:
                continue
            prev = self._processed[side]
            if prev is not None and prev["seq"] == frame.seq:
                continue
            if now - self._last_detect_time[side] < DETECT_INTERVAL_S:
                continue
            pending.append(side)

        # 只有一个相机有新帧时，短暂等待另一侧新帧到达，尽量让左右画面同批处理
        if len(pending) == 1 and cams["left"] is not None and cams["right"] is not None:
            other = "right" if pending[0] == "left" else "left"
            other_cam = cams[other]
            other_prev = self._processed[other]
            wait_deadline = time.monotonic() + PAIR_WAIT_S
            while other_cam is not None and time.monotonic() < wait_deadline:
                f = other_cam.latest()
                if f is not None and (other_prev is None or f.seq != other_prev["seq"]):
                    if time.monotonic() - self._last_detect_time[other] >= DETECT_INTERVAL_S:
                        frames[other] = f
                        pending.append(other)
                    break
                time.sleep(0.002)

        processed_entries: dict[str, dict] = {}
        detect_started = time.monotonic()
        for side in pending:
            frame = frames[side]
            if frame is None:
                continue
            det = detect_in_image(frame.image, cfg.board_cols, cfg.board_rows)
            annotated = annotate_frame(frame.image, det, cfg.board_cols, cfg.board_rows, side.upper())
            jpeg = _encode_jpeg(annotated, quality=82)
            h, w = frame.image.shape[:2]
            processed_entries[side] = {
                "seq": frame.seq,
                "ts": frame.timestamp,
                "det": det,
                "image": frame.image,
                "jpeg": jpeg,
                "width": w,
                "height": h,
                "batch": -1,
            }
            self._last_detect_time[side] = detect_started

        if not processed_entries:
            return

        now = time.monotonic()
        capture_candidate = None
        with self._lock:
            stored_sides: list[str] = []
            for side, entry in processed_entries.items():
                if self._cameras.get(side) is not cams[side]:
                    continue  # 处理期间相机已被断开或重连，丢弃过期结果
                cur = self._processed[side]
                if cur is None or entry["seq"] >= cur["seq"]:
                    self._processed[side] = entry
                    self._stream_jpeg[side] = entry["jpeg"]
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

    def sample_image(self, sample_id: str, side: str, full: bool = False) -> bytes:
        if side not in ("left", "right"):
            raise SessionError("side 必须是 left 或 right", 400)
        sample = self.store.get(sample_id)
        if sample is None:
            raise SessionError(f"样本 {sample_id} 不存在", 404)
        if not full:
            return self.store.thumbnail(sample, side)
        img = self.store.load_image(sample, side)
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
        cfg = self.config_store.get()
        with self._lock:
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
        if fmt == "json":
            data = export_json_text(result).encode("utf-8")
            return data, f"stereo_calibration_{stamp}.json", "application/json"
        if fmt == "yaml":
            path = export_opencv_yaml(result, self.results_dir / "calibration_export.yaml")
            return path.read_bytes(), f"stereo_calibration_{stamp}.yaml", "application/x-yaml"
        raise SessionError("format 仅支持 json 或 yaml", 400)

    # ------------------------------------------------------------------
    # 状态汇总
    # ------------------------------------------------------------------
    def status(self) -> dict:
        cfg = self.config_store.get()
        with self._lock:
            cams = self._cameras_status_locked(cfg)
            now = time.monotonic()
            detections = {}
            for side in ("left", "right"):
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
