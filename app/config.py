"""应用配置的读取、校验与持久化。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _default_data_dir() -> Path:
    """未指定数据目录时的默认位置。

    打成可执行文件后（PyInstaller）优先使用 exe 同级 data 目录（便于随程序拷贝/查看）；
    若该目录不可写（如安装在只读目录），退回 %LOCALAPPDATA%\\StereoCalibration\\data。
    源码运行时使用项目根目录 data/。
    """
    if not getattr(sys, "frozen", False):
        return BASE_DIR / "data"
    exe_dir = Path(sys.executable).resolve().parent / "data"
    probe_name: str | None = None
    try:
        exe_dir.mkdir(parents=True, exist_ok=True)
        # 独占创建随机命名的临时文件探测写权限，不会覆盖数据目录中已有的文件
        fd, probe_name = tempfile.mkstemp(prefix=".write_probe_", dir=exe_dir)
        os.close(fd)
    except OSError:
        if probe_name is not None:
            try:
                Path(probe_name).unlink(missing_ok=True)
            except OSError:
                pass
        probe_name = None
    if probe_name is not None:
        try:
            Path(probe_name).unlink(missing_ok=True)
        except OSError:
            pass
        return exe_dir
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "StereoCalibration" / "data"
    return exe_dir


DEFAULT_DATA_DIR = _default_data_dir()


def data_root() -> Path:
    return Path(os.environ.get("STEREO_CALIB_DATA", str(DEFAULT_DATA_DIR)))


@dataclass
class AppConfig:
    board_cols: int = 9
    board_rows: int = 6
    square_size_mm: float = 25.0
    camera_layout: str = "dual"
    left_device: str = "0"
    right_device: str = "1"
    width: int = 640
    height: int = 480
    fps: int = 30
    capture_format: str = "mjpeg"
    driver_fps: int = 0
    auto_interval_ms: int = 1500
    min_pose_change_px: float = 15.0
    max_sync_diff_ms: float = 80.0
    fix_intrinsics: bool = True
    use_k3: bool = False
    rectify_alpha: float = 0.0
    isp_enabled: bool = True
    isp_gamma: float = 2.0
    isp_contrast: int = 25
    isp_denoise: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


CAMERA_FIELDS = ("camera_layout", "left_device", "right_device", "width", "height", "fps", "capture_format", "driver_fps")
BOARD_FIELDS = ("board_cols", "board_rows", "square_size_mm")


def capture_root(root: Path, cfg: dict) -> Path:
    """保留双独立相机的原有目录。拼接设备按设备路径和单目尺寸隔离。"""
    if cfg["camera_layout"] == "dual":
        return root
    key = hashlib.sha256(cfg["left_device"].encode()).hexdigest()[:24]
    return root / "sbs" / key / f"{cfg['width']}x{cfg['height']}"


def _to_int(value, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是整数")
    try:
        fv = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是整数")
    if not fv.is_integer():
        raise ValueError(f"{name} 必须是整数")
    iv = int(fv)
    if not lo <= iv <= hi:
        raise ValueError(f"{name} 必须在 {lo}~{hi} 之间")
    return iv


def _to_float(value, name: str, lo: float, hi: float) -> float:
    try:
        fv = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字")
    if not lo <= fv <= hi:
        raise ValueError(f"{name} 必须在 {lo}~{hi} 之间")
    return fv


def _to_bool(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false", "1", "0"):
        return value.lower() in ("true", "1")
    raise ValueError(f"{name} 必须是布尔值")


def _camera_layout(value: str) -> str:
    if value not in ("dual", "sbs"):
        raise ValueError("请选择双独立相机或单设备左右拼接")
    return value


def _capture_format(value: str) -> str:
    if value not in ("mjpeg", "yuyv422"):
        raise ValueError("采集格式仅支持 MJPEG 或 YUY2")
    return value


def validate_update(data: dict) -> dict:
    """校验部分/完整配置更新，返回规范化后的字段字典。"""
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")
    out: dict = {}
    valid_names = {f.name for f in fields(AppConfig)}
    unknown = set(data) - valid_names
    if unknown:
        raise ValueError(f"未知配置项: {', '.join(sorted(unknown))}")

    checks = {
        "board_cols": lambda v: _to_int(v, "棋盘格内角点列数", 3, 20),
        "board_rows": lambda v: _to_int(v, "棋盘格内角点行数", 3, 20),
        "square_size_mm": lambda v: _to_float(v, "方格边长(mm)", 0.1, 1000.0),
        "camera_layout": _camera_layout,
        "left_device": lambda v: _device(v, "左相机"),
        "right_device": lambda v: _device(v, "右相机"),
        "width": lambda v: _to_int(v, "图像宽度", 160, 4096),
        "height": lambda v: _to_int(v, "图像高度", 120, 4096),
        "fps": lambda v: _to_int(v, "帧率", 1, 120),
        "capture_format": _capture_format,
        "driver_fps": lambda v: _to_int(v, "驱动帧率", 0, 120),
        "auto_interval_ms": lambda v: _to_int(v, "自动采集间隔", 100, 60000),
        "min_pose_change_px": lambda v: _to_float(v, "姿态变化阈值", 0.0, 500.0),
        "max_sync_diff_ms": lambda v: _to_float(v, "左右帧最大时间差", 1.0, 1000.0),
        "fix_intrinsics": lambda v: _to_bool(v, "固定内参"),
        "use_k3": lambda v: _to_bool(v, "启用 k3 畸变项"),
        "isp_enabled": lambda v: _to_bool(v, "ISP 增强"),
        "isp_gamma": lambda v: _to_float(v, "暗部提亮", 1.0, 3.0),
        "isp_contrast": lambda v: _to_int(v, "局部对比度", 0, 100),
        "isp_denoise": lambda v: _to_bool(v, "降噪"),
        "rectify_alpha": lambda v: _to_float(v, "校正裁剪系数 alpha", 0.0, 1.0),
    }
    for key, value in data.items():
        if key not in valid_names:
            continue
        out[key] = checks[key](value)

    if "width" in out and "height" in out:
        if out["width"] % 2 or out["height"] % 2:
            raise ValueError("图像宽度和高度必须为偶数")
    if "left_device" in out and "right_device" in out:
        same = out["left_device"] == out["right_device"]
        if out.get("camera_layout") == "sbs":
            if not same or not out["left_device"].startswith("dshow:"):
                raise ValueError("左右拼接需要选择同一台 Windows 直连双目相机")
        elif same:
            raise ValueError("左右相机不能选择同一个设备")
    return out


def _device(value, name: str) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(int(value))
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}设备不能为空")
    value = value.strip()
    if len(value) > 128:
        raise ValueError(f"{name}设备标识过长")
    return value


class ConfigStore:
    def __init__(self, root: Path):
        self.path = Path(root) / "config.json"
        self._lock = threading.RLock()
        self._config = self._load()

    def _load(self) -> AppConfig:
        cfg = AppConfig()
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                for key, value in raw.items():
                    if hasattr(cfg, key):
                        setattr(cfg, key, value)
                cfg = AppConfig(**{**cfg.to_dict(), **validate_update(cfg.to_dict())})
            except Exception:
                cfg = AppConfig()
        return cfg

    def get(self) -> AppConfig:
        with self._lock:
            return AppConfig(**self._config.to_dict())

    def update(self, data: dict) -> AppConfig:
        with self._lock:
            merged = self._config.to_dict()
            merged.update(validate_update(data))
            validated = validate_update(merged)
            self._config = AppConfig(**validated)
            self._save()
            return self.get()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._config.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
