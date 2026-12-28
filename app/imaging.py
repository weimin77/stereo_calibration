"""通过 C ABI 直接使用 stereo_vision 的校正、匹配、深度和点云算子。"""

import ctypes as ct
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from .calibration import prepare_stereo_vision
from .census_stereo import census_disparity
from .isp import enhance
from .matcher_params import ACCURACY, DETAIL, MODEL, SCHEMAS, native_profile, validate
from .precision_calibration import refine_calibration
from .precision_stereo import precision_disparity
from .session import SessionError

_NATIVE_MATCHERS = {"sgbm": 0, "stereo": 1, "rgb_near": 2, "sgbm_detail": 3}


def library_path():
    filename = {"win32": "stereo_imaging.dll", "darwin": "libstereo_imaging.dylib"}.get(
        sys.platform, "libstereo_imaging.so")
    directory = Path(__file__).resolve().parents[1] / "build" / "imaging"
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / filename
    elif sys.platform == "win32" and (directory / "Release" / filename).is_file():
        directory /= "Release"
    return Path(os.environ.get("STEREO_IMAGING_LIB", directory / filename))


def _profile_path(path):
    # 原生 OpenCV FileStorage 在 Windows 使用窄字符 fopen。
    return str(path).encode("mbcs") if os.name == "nt" else os.fsencode(path)


def _library():
    try:
        lib = ct.CDLL(str(library_path()))
        lib.imaging_open_profile.restype = ct.c_void_p
        lib.imaging_run_isp_f32_m.restype = ct.c_int
    except (OSError, AttributeError) as exc:
        raise SessionError("未能加载浮点版 stereo_vision 成像库，请按 README 重新编译 native 模块并重启服务", 503) from exc
    lib.imaging_open_profile.argtypes = [
        ct.c_char_p, ct.c_char_p, ct.c_int, ct.c_int, ct.c_int, ct.c_int, ct.c_double, ct.c_char_p,
    ]
    lib.imaging_close.argtypes = [ct.c_void_p]
    lib.imaging_close.restype = None
    if hasattr(lib, "imaging_set_profile"):
        lib.imaging_set_profile.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_char_p]
        lib.imaging_set_profile.restype = ct.c_int
    if hasattr(lib, "imaging_load_sgbm_detail"):
        lib.imaging_load_sgbm_detail.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_char_p]
        lib.imaging_load_sgbm_detail.restype = ct.c_int
    if hasattr(lib, "imaging_rgb_near_stream"):
        lib.imaging_rgb_near_stream.argtypes = [ct.c_void_p, ct.c_int, ct.c_int]
        lib.imaging_rgb_near_stream.restype = None
    bgr = np.ctypeslib.ndpointer(dtype=np.uint8, ndim=3, flags="C_CONTIGUOUS")
    xyz = np.ctypeslib.ndpointer(dtype=np.float32, ndim=3, flags="C_CONTIGUOUS")
    lib.imaging_run_isp_f32_m.argtypes = [ct.c_void_p, bgr, bgr, ct.c_int, ct.c_int, xyz, bgr, ct.c_char_p]
    disp = np.ctypeslib.ndpointer(dtype=np.float32, ndim=2, flags="C_CONTIGUOUS")
    gray = np.ctypeslib.ndpointer(dtype=np.uint8, ndim=2, flags="C_CONTIGUOUS")
    if hasattr(lib, "imaging_census5") and hasattr(lib, "imaging_rectify_gray"):
        lib.imaging_census5.argtypes = [gray, gray, *([ct.c_int] * 10), disp, ct.c_char_p]
        lib.imaging_census5.restype = ct.c_int
        lib.imaging_rectify_gray.argtypes = [
            ct.c_void_p, bgr, bgr, ct.c_int, gray, gray, ct.POINTER(ct.c_double), ct.c_char_p]
        lib.imaging_rectify_gray.restype = ct.c_int
    if hasattr(lib, "imaging_sgbm_reverse"):
        raw = np.ctypeslib.ndpointer(dtype=np.int16, ndim=2, flags="C_CONTIGUOUS")
        lib.imaging_sgbm_reverse.argtypes = [gray, gray, *([ct.c_int] * 8), raw]
        lib.imaging_sgbm_reverse.restype = ct.c_int
    if hasattr(lib, "imaging_precision_reference"):
        lib.imaging_rectify_precision.argtypes = [
            ct.c_void_p, bgr, bgr, ct.c_int, ct.c_int, bgr, bgr, ct.POINTER(ct.c_double), ct.c_char_p]
        lib.imaging_rectify_precision.restype = ct.c_int
        lib.imaging_precision_reference.argtypes = [ct.c_void_p, ct.c_int, ct.c_int, disp, ct.c_char_p]
        lib.imaging_precision_reference.restype = ct.c_int
    if hasattr(lib, "imaging_reproject_disparity"):
        lib.imaging_reproject_disparity.argtypes = [ct.c_void_p, disp, ct.c_double, ct.c_double, xyz, bgr, ct.c_char_p]
        lib.imaging_reproject_disparity.restype = ct.c_int
    if MODEL is not None:
        MODEL.configure(lib, bgr, disp, xyz)
    return lib


class Imaging:
    def __init__(self):
        self._lock = threading.Lock()
        self._model = MODEL() if MODEL is not None else None
        self._lib = None
        self._handle = None
        self._key = None
        self._tuning = None
        self._swapped = False
        self._near_previous = None
        self._precision_calibration = None
        self._precision_previous = None

    def _has_symbol(self, symbol):
        # 原版库和未编译成像库的标定环境也能正常启动。
        with self._lock:
            if self._lib is None:
                try:
                    self._lib = _library()
                except SessionError:
                    return False
            return hasattr(self._lib, symbol)

    def has_rgb_near(self):
        return self._has_symbol("imaging_rgb_near_stream")

    def has_sgbm_detail(self):
        return self._has_symbol("imaging_load_sgbm_detail")

    def has_precision(self):
        return self._has_symbol("imaging_precision_reference")

    def has_census5(self):
        return all(self._has_symbol(name) for name in (
            "imaging_census5", "imaging_rectify_gray", "imaging_reproject_disparity"))

    def has_ffs(self):
        return self._model is not None and self._model.ready(self._has_symbol)

    def _release(self):
        self._near_previous = None
        self._precision_previous = None
        self._tuning = None
        if self._handle:
            self._lib.imaging_close(self._handle)
            self._handle = self._key = None

    def close(self):
        with self._lock:
            self._release()
            self._precision_calibration = None
            if self._model is not None:
                self._model.close()

    def _precision_pair(self, session, sample_id, pair):
        original = pair[0]
        store = getattr(session, "store", None)
        key = (store, getattr(store, "version", None), original["created_at"])
        if self._precision_calibration is None or self._precision_calibration[0] != key:
            if original.get("bundled"):
                preset = session.bundled_precision
                candidate, report = (preset["result"], preset["report"]) if preset else (original, {"used": False})
            else:
                candidate, report = refine_calibration(original, store)
            # 首次重算可能需要数秒，实时成像重新取最新一对同步帧。
            if pair[-1] and store is not None:
                pair = session.imaging_pair(sample_id)
            if key != (store, getattr(store, "version", None), pair[0]["created_at"]):
                raise SessionError("校正期间标定或样本已更新，正在等待新帧", 409)
            self._precision_calibration = key, candidate, report
        _, candidate, report = self._precision_calibration
        return (candidate, *pair[1:]), report

    def _set_tuning(self, tuning, width, height, error):
        # 仅在参数变化时调用仓库的配置解析器，保留已经构建好的校正映射。
        if tuning == self._tuning:
            return
        if not hasattr(self._lib, "imaging_set_profile"):
            raise SessionError("请重新编译 native 模块并重启工作台以启用参数调节", 503)
        if tuning is None:
            ok = self._lib.imaging_set_profile(self._handle, None, error)
        else:
            profile = native_profile(*tuning, width, height)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "matcher.json"
                path.write_text(json.dumps(profile, allow_nan=False), encoding="utf-8")
                ok = self._lib.imaging_set_profile(self._handle, _profile_path(path), error)
        if not ok:
            raise SessionError("匹配参数无效 " + error.value.decode(errors="replace"))
        self._tuning = tuning
        self._near_previous = None

    def _reference_disparity(self, size, low, count):
        output = np.empty(size[::-1], np.float32)
        error = ct.create_string_buffer(512)
        if not self._lib.imaging_precision_reference(self._handle, low, count, output, error):
            message = error.value.decode(errors="replace")
            if "exceeds memory limit" in message:
                message = "匹配内存超限，请减小视差范围或输出宽度"
            raise SessionError("多尺度参考匹配失败 " + message, 400)
        return output

    def _reverse_disparity(self, left, right, start, span, block, p1, p2, uniqueness):
        if left.shape != right.shape or not hasattr(self._lib, "imaging_sgbm_reverse"):
            return None
        h, w = left.shape
        output = np.empty((h, w), np.int16)
        ok = self._lib.imaging_sgbm_reverse(
            np.ascontiguousarray(left), np.ascontiguousarray(right), w, h, start, span,
            block, p1, p2, uniqueness, output,
        )
        return output if ok else None

    def frame(self, session, sample_id=None, matcher="stereo", width=320, previous=None, match_isp=None,
              params=None):
        if matcher not in SCHEMAS:
            raise SessionError("未知立体匹配算法", 400)
        schema = SCHEMAS[matcher]
        if match_isp is None:
            match_isp = schema["match_isp"]
        values = validate(matcher, params) if params is not None else schema["defaults"]
        use_model = self._model is not None and matcher == self._model.name
        precision = matcher == "stereo_precision"
        census = matcher == "census5"
        tuning = (matcher, values) if matcher in _NATIVE_MATCHERS and values != schema["defaults"] else None
        if precision and not self.has_precision():
            raise SessionError("请按 README 重新编译 native 模块并重启服务以启用多尺度精度优先", 503)
        if census and not self.has_census5():
            raise SessionError("请按 README 重新编译 native 模块并重启服务以启用五路径 Census", 503)
        if use_model and not self.has_ffs():
            raise SessionError(self._model.unavailable, 503)
        if matcher == "rgb_near" and not self.has_rgb_near():
            raise SessionError("当前成像库未编译近距 RGB 算法，请按 README 中的近距 RGB 说明重新构建", 503)
        if matcher == "sgbm_detail" and not self.has_sgbm_detail():
            raise SessionError("当前成像库不支持 SGBM 细节优先，请重新编译 native 模块并重启服务", 503)
        # 串行使用校正映射，取帧在进入锁之后，避免排队处理旧图。
        with self._lock:
            pair = session.imaging_pair(sample_id)
            report = {"used": False}
            if (precision or census) and values["refine_geometry"]:
                pair, report = self._precision_pair(session, sample_id, pair)
            result, cfg, left, right, delta, stamps = pair
            w, h = result["image_size"]
            if left.shape != (h, w, 3) or right.shape != left.shape:
                raise SessionError(f"输入尺寸与标定不符，请使用 {w}×{h} 左右图像", 409)
            ow = min(width, w)
            oh = round(h * ow / w)
            if min(ow, oh) < 48 or ow * oh > 640 * 640:
                raise SessionError("不支持此成像尺寸，请降低输出分辨率", 409)
            geometry_key = self._precision_calibration[0] if report["used"] else None
            key = (result["created_at"], w, h, ow, oh, precision, census, geometry_key)
            token = "-".join(str(int(t * 1e6)) for t in stamps) if stamps else ""
            if token and previous and key == self._key and tuning == self._tuning:
                # 左右帧先后到达，任意一侧仍是上一帧时等待下一次轮询。
                old = previous.split("-")
                if len(old) == 2 and any(a == b for a, b in zip(old, token.split("-"))):
                    return None
            error = ct.create_string_buffer(512)
            if self._key != key:
                self._release()
                if self._lib is None:
                    self._lib = _library()
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "stereo.json"
                    calibration, swapped = prepare_stereo_vision(result, allow_swap=True)
                    path.write_text(calibration, encoding="utf-8")
                    self._handle = self._lib.imaging_open_profile(
                        _profile_path(path), _profile_path(ACCURACY), w, h, ow, oh, result["rectify_alpha"], error)
                if not self._handle:
                    raise SessionError("立体校正失败 " + error.value.decode(errors="replace"), 409)
                self._swapped = swapped
                self._key = key
            if matcher == "sgbm_detail" and not self._lib.imaging_load_sgbm_detail(
                self._handle, _profile_path(DETAIL), error,
            ):
                raise SessionError("SGBM 细节配置加载失败 " + error.value.decode(errors="replace"), 503)
            self._set_tuning(tuning, ow, oh, error)
            # 帧时间戳保持采集顺序。每次匹配（含复用校正映射）按对应的标定顺序传图。
            if self._swapped:
                left, right = right, left
            start = time.perf_counter()
            color = np.empty((oh, ow, 3), np.uint8)
            xyz = np.empty(color.shape, np.float32)
            # 只融合同一连续实时序列。切换样本、算法、ISP、标定或中断后重新起算。
            last = self._near_previous
            self._near_previous = None
            history = self._precision_previous
            self._precision_previous = None
            continuous = False
            temporal = matcher == "rgb_near" and bool(stamps) and values["temporal_fusion"]
            if matcher == "rgb_near":
                continuous = bool(temporal and last and previous == last[0] and match_isp == last[1]
                                  and 0 < max(stamps) - last[2] < values["history_gap_ms"] / 1000)
                self._lib.imaging_rgb_near_stream(self._handle, temporal, continuous)
            left, right = np.ascontiguousarray(left), np.ascontiguousarray(right)
            if census:
                first = np.empty((oh, ow), np.uint8)
                second = np.empty_like(first)
                fb = ct.c_double()
                if not self._lib.imaging_rectify_gray(
                    self._handle, left, right, match_isp, first, second, ct.byref(fb), error,
                ):
                    raise SessionError("灰度校正失败 " + error.value.decode(errors="replace"), 409)
                disparity = census_disparity(self._lib, first, second, fb.value, values)
                if not self._lib.imaging_reproject_disparity(
                    self._handle, disparity, values["depth_min_m"], values["depth_max_m"], xyz, color, error,
                ):
                    raise SessionError("视差转深度失败 " + error.value.decode(errors="replace"), 409)
            elif precision:
                # 校正网格与输出像素中心对齐，保留额外采样用于亚像素校验。
                iw, ih = min(w, 2 * ow), min(h, 2 * oh)
                first = np.empty((ih, iw, 3), np.uint8)
                second = np.empty_like(first)
                geometry = (ct.c_double * 5)()
                if not self._lib.imaging_rectify_precision(
                    self._handle, left, right, iw, ih, first, second, geometry, error,
                ):
                    raise SessionError("高分辨率校正失败 " + error.value.decode(errors="replace"), 409)
                fuse = bool(stamps) and values["temporal_fusion"]
                continuous = bool(fuse and history and previous == history[0] and match_isp == history[1]
                                  and values == history[2]
                                  and 0 < max(stamps) - history[3] < values["history_gap_ms"] / 1000)
                disparity, state = precision_disparity(
                    first, second, (ow, oh), geometry[4], values, match_isp,
                    self._reference_disparity, history[4] if continuous else None,
                    reverse=self._reverse_disparity,
                )
                if not self._lib.imaging_reproject_disparity(
                    self._handle, disparity, values["depth_min_m"], values["depth_max_m"], xyz, color, error,
                ):
                    raise SessionError("视差转深度失败 " + error.value.decode(errors="replace"), 409)
                cv2.resize(first, (ow, oh), dst=color, interpolation=cv2.INTER_AREA)
                if fuse:
                    self._precision_previous = token, match_isp, values, max(stamps), state
            elif use_model:
                device = self._model.compute(self._lib, self._handle, left, right, match_isp, values, xyz, color, error)
            elif not self._lib.imaging_run_isp_f32_m(
                self._handle, left, right, _NATIVE_MATCHERS[matcher], match_isp, xyz, color, error,
            ):
                reason = error.value.decode(errors="replace")
                if "search window does not fit" in reason:
                    reason = "视差范围超出补边限制，请增大匹配近限或减少视差数量"
                elif "exceeds memory limit" in reason:
                    reason = "匹配内存超限，请减小视差范围、聚合路径数或输出宽度"
                raise SessionError("深度计算失败 " + reason, 400 if tuning else 409)
            # RGB 取自校正左图，独立于匹配用的灰度 ISP。
            rgb = cv2.cvtColor(enhance(color, cfg), cv2.COLOR_BGR2RGB)
            if temporal:
                self._near_previous = (token, match_isp, max(stamps))
            headers = {
                "X-Width": str(ow), "X-Height": str(oh), "X-Frame": token,
                "X-XYZ-Format": "float32-le-m",
                "X-Matcher": matcher,
                "X-Temporal": "on" if continuous else "off",
                "X-Reference-Camera": "right" if self._swapped else "left",
                "X-Match-ISP": "on" if match_isp else "off",
                "X-Sync-Ms": "" if delta is None else f"{delta:.1f}",
                "X-Compute-Ms": f"{(time.perf_counter() - start) * 1000:.1f}",
                "Cache-Control": "no-store",
            }
            if use_model:
                headers["X-Inference-Device"] = device
            if precision or census:
                headers["X-Baseline-Mm"] = f"{np.linalg.norm(result['T']):.4f}"
                headers["X-Geometry-Refined"] = "on" if report["used"] else "off"
                if report["used"]:
                    headers["X-Epipolar-Before"] = f"{report['before_px']:.3f}"
                    headers["X-Epipolar-After"] = f"{report['after_px']:.3f}"
            return xyz.astype("<f4", copy=False).tobytes() + rgb.tobytes(), headers
