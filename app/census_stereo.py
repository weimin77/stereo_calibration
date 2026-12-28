"""以同帧 D405 深度为对照的独立传统匹配器，输入只有校正后的左右灰度图和几何参数。"""

import ctypes as ct

import numpy as np

from .precision_stereo import _fit_plane, _normalize, _photometric, _remove_islands, _search


def _support(d):
    """四个方向各检查两个位置，避免在遮挡边沿保留孤立的深度跳变。"""
    count = np.zeros(d.shape, np.uint8)
    for v, out in ((d, count), (d.T, count.T)):
        for offset in (2, 3):
            a, b = v[:-offset], v[offset:]
            close = (a > 0) & (b > 0) & (np.abs(a-b) < 1.25)
            out[:-offset] += close
            out[offset:] += close
    return count


def census_disparity(lib, left, right, fb, p):
    if left.ndim != 2 or left.shape != right.shape or not np.isfinite(fb) or fb <= 0:
        raise ValueError("需要同尺寸的左右灰度图和有效的焦距基线积")
    h, w = left.shape
    low, count, minimum, maximum = _search(w, fb, p)
    d = np.empty((h, w), np.float32)
    error = ct.create_string_buffer(512)
    if not lib.imaging_census5(
        left, right, w, h, low, count, p["census"], p["box"], p["p1"], p["p2"],
        p["uniqueness_pct"], p["lr_threshold"], d, error,
    ):
        raise ValueError(error.value.decode(errors="replace"))

    # 只细化原先通过左右检查的点。拟合失败或跨越深度边界时保留原视差。
    if p["plane_radius"]:
        plane = _fit_plane(d, (d > 0).astype(np.float32), p["plane_radius"], .7)
        use = (d > 0) & (plane > 0) & (np.abs(plane-d) < 1.)
        d[use] = plane[use]
    normalized = [_normalize(gray, 13) for gray in (left, right)]
    d, corr, energy = _photometric(d, normalized, None)
    valid = (corr > p["min_correlation"]) & (energy > .003)
    if p["min_support"]:
        valid &= _support(d) >= p["min_support"]
    if p["quantize_disparity"]:
        d = np.rint(d * 32) / 32
    valid &= (d >= minimum) & (d <= maximum) & (d <= np.arange(w))
    d[~valid] = 0.
    _remove_islands(d, p["speckle_window_size"], 1.)
    return d
