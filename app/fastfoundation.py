"""Resident Fast-FoundationStereo worker in its own PyTorch environment."""

import ctypes as ct
import json
import os
import subprocess
import sys
import threading
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

import numpy as np

from .session import SessionError

ROOT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
MIDDLEBURY = ROOT.parent / "MiddEval3-SDK-1.6/MiddEval3/alg-FastFoundationStereo"
WEIGHT = "23-36-37/model_best_bp2_serialize.pth"


@lru_cache(maxsize=4)
def _has_runtime(python):
    # Probe the separate interpreter once, without loading PyTorch or initializing CUDA.
    probe = ("from importlib.util import find_spec; "
             "mods = 'torch torchvision timm cv2 numpy omegaconf imageio yaml einops'.split(); "
             "raise SystemExit(not all(map(find_spec, mods)))")
    try:
        return subprocess.run([python, "-I", "-B", "-c", probe], timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class FoundationWorker:
    """One request at a time under the imaging lock. Frames never touch disk."""

    name = "fastfoundationstereo"
    unavailable = "Fast-FoundationStereo 未就绪，请检查推理环境、源码、模型和原生成像库"

    @staticmethod
    def schema(group, number, choice, flag, depth):
        inference = group("模型推理",
                          number("valid_iters", "迭代次数", 1, 16),
                          choice("max_disp", "最大视差 (px)", 32, 64, 96, 128, 160, 192, 224, 256, 320, 384),
                          number("scale", "推理比例", .5, 1., .25),
                          flag("mixed_precision", "混合精度 (GPU)"),
                          flag("low_memory", "低内存模式"),
                          hint="视差以模型输入像素为单位。降低推理比例或迭代次数可加快计算。当前模型仅供研究评估。")
        return {"label": "FFS", "engine": "PyTorch",
                "isp_hint": "默认用校正后的 RGB 图推理。开启后使用增强灰度图，点云颜色不受影响。",
                "groups": [inference, depth], "match_isp": False,
                "defaults": dict(valid_iters=8, max_disp=192, scale=1., mixed_precision=True,
                                 low_memory=False, depth_min_m=.1, depth_max_m=6.5)}

    @staticmethod
    def configure(lib, bgr, disp, xyz):
        if hasattr(lib, "imaging_rectify_ffs") and hasattr(lib, "imaging_reproject_ffs"):
            lib.imaging_rectify_ffs.argtypes = [ct.c_void_p, bgr, bgr, ct.c_int, bgr, bgr, ct.c_char_p]
            lib.imaging_rectify_ffs.restype = ct.c_int
            lib.imaging_reproject_ffs.argtypes = [ct.c_void_p, disp, ct.c_double, ct.c_double, xyz, bgr, ct.c_char_p]
            lib.imaging_reproject_ffs.restype = ct.c_int

    def ready(self, has_symbol):
        return self.available() and has_symbol("imaging_rectify_ffs") and has_symbol("imaging_reproject_ffs")

    def compute(self, lib, handle, left, right, match_isp, values, xyz, color, error):
        first, second = np.empty_like(color), np.empty_like(color)
        if not lib.imaging_rectify_ffs(handle, left, right, match_isp, first, second, error):
            raise SessionError("模型输入校正失败 " + error.value.decode(errors="replace"), 409)
        disparity, device = self.predict(first, second, values)
        if not lib.imaging_reproject_ffs(
            handle, disparity, values["depth_min_m"], values["depth_max_m"], xyz, color, error,
        ):
            raise SessionError("视差转深度失败 " + error.value.decode(errors="replace"), 409)
        return device

    def __init__(self):
        # Keep the selected runtime usable while a different environment is being installed.
        runtime = ROOT / "build/ffs-active"
        if not runtime.is_dir():
            runtime = ROOT / "build/ffs-venv"
        default_python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        default_model = ROOT.parent / "fastfoundationstereo/models" / WEIGHT
        if not default_model.is_file():
            default_model = MIDDLEBURY / "model" / WEIGHT
        self.python = Path(os.getenv("FFS_PYTHON", default_python))
        self.upstream = Path(os.getenv("FFS_ROOT", MIDDLEBURY / "upstream"))
        self.weights = Path(os.getenv("FFS_WEIGHTS", default_model))
        self.device = os.getenv("FFS_DEVICE", "auto")
        self.worker = Path(__file__).with_name("ffs_worker.py")
        self.process = None
        self._running_python = None

    def _interpreter(self):
        # Pin the venv directory for the lifetime of a worker. Resolving the
        # executable itself would bypass pyvenv.cfg on Linux.
        return self.python.parent.resolve() / self.python.name

    def available(self):
        return (self.python.is_file() and self.worker.is_file() and self.weights.is_file()
                and (self.upstream / "core/foundation_stereo.py").is_file() and _has_runtime(self._interpreter()))

    def close(self):
        p, self.process = self.process, None
        if p is None:
            return
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        with suppress(BrokenPipeError):
            p.stdin.close()
        p.stdout.close()

    @staticmethod
    def _read_header(process):
        line = process.stdout.readline(4096)
        if not line:
            raise RuntimeError("推理进程已退出或超时")
        header = json.loads(line)
        if "error" in header:
            raise RuntimeError(header["error"])
        return header

    def predict(self, left, right, values):
        h, w = left.shape[:2]
        if not self.available():
            raise SessionError("未配置 Fast-FoundationStereo 推理环境、源码或权重，请检查 README", 503)
        python = self._interpreter()
        starting = self.process is None or self.process.poll() is not None or self._running_python != python
        if starting:
            self.close()
            try:
                self.process = subprocess.Popen(
                    [python, "-I", "-B", self.worker, self.upstream, self.weights, self.device],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                )
                self._running_python = python
            except OSError as exc:
                raise SessionError(f"启动 Fast-FoundationStereo 失败 {exc}", 503) from exc
        p = self.process
        # An inference failure must not leave other matchers waiting on a stuck pipe.
        timeout = threading.Timer(90, p.kill)
        timeout.daemon = True
        timeout.start()
        try:
            if starting and not self._read_header(p).get("ready"):
                raise RuntimeError("模型未就绪")
            p.stdin.write(json.dumps(dict(values, width=w, height=h)).encode() + b"\n")
            p.stdin.write(left)
            p.stdin.write(right)
            p.stdin.flush()
            header = self._read_header(p)
            if header["size"] != h * w * 4 or header["device"] not in ("cpu", "cuda"):
                raise ValueError("推理进程返回无效帧头")
            data = p.stdout.read(header["size"])
            return np.frombuffer(data, "<f4").reshape(h, w), header["device"]
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            self.close()
            raise SessionError(f"Fast-FoundationStereo 推理失败，请检查运行环境和显存。{exc}", 503) from exc
        finally:
            timeout.cancel()
