"""棋盘格检测、角点亚像素细化与可视化。"""

from __future__ import annotations

import time
from dataclasses import dataclass

import cv2
import numpy as np

SUBPIX_CRITERIA = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 40, 1e-4)
MAX_DETECT_DIM = 1280

TRANSFORMS = ("identity", "reverse", "flip_u", "flip_v")


def object_points(cols: int, rows: int, square_size_mm: float) -> np.ndarray:
    """棋盘格内角点在棋盘格坐标系下的三维坐标（单位 mm，Z=0）。"""
    return np.array(
        [[i * square_size_mm, j * square_size_mm, 0.0]
         for j in range(rows) for i in range(cols)],
        np.float32,
    )


@dataclass
class Detection:
    ok: bool
    corners: np.ndarray | None = None       # (N, 2) float32，图像像素坐标
    method: str = "none"
    elapsed_ms: float = 0.0
    message: str = ""

    def to_dict(self, expected: int | None = None, age_ms: float | None = None,
                image_size: tuple[int, int] | None = None) -> dict:
        out = {
            "ok": bool(self.ok),
            "corners": int(len(self.corners)) if self.corners is not None else 0,
            "expected": expected,
            "method": self.method,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "message": self.message,
        }
        if age_ms is not None:
            out["age_ms"] = round(age_ms, 1)
        if image_size is not None:
            out["image_size"] = list(image_size)
        return out


def _to_gray(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return image
    if image.shape[2] == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def _subpixel_radius(raw: np.ndarray, cols: int, rows: int) -> int:
    """根据横纵相邻角点间距估计 cornerSubPix 的半窗口。"""
    grid = raw.reshape(rows, cols, 2)
    spacing = np.concatenate([
        np.linalg.norm(np.diff(grid, axis=axis), axis=2).ravel()
        for axis in (0, 1)
    ])
    # 取较小的典型格距，兼顾透视压缩的一侧，避免窗口覆盖相邻交点。
    pitch = np.percentile(spacing, 10)
    # 格距超过原窗口的半对角线时，保留大窗口的抗噪能力。
    if pitch > 11 * np.sqrt(2):
        return 11
    return max(2, int(pitch / 2))


def detect_checkerboard(gray: np.ndarray, cols: int, rows: int) -> Detection:
    """在灰度图上检测棋盘格内角点，返回亚像素角点（像素坐标）。"""
    t0 = time.perf_counter()
    if gray.ndim != 2:
        gray = _to_gray(gray)
    pattern = (cols, rows)
    corners = None
    method = "none"

    flags = cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE
    found, raw = cv2.findChessboardCorners(gray, pattern, flags)
    if found:
        raw = raw.astype(np.float32)
        radius = _subpixel_radius(raw, cols, rows)
        corners = cv2.cornerSubPix(gray, raw, (radius, radius), (-1, -1), SUBPIX_CRITERIA).reshape(-1, 2)
        method = "cornerSubPix"

    if corners is None:
        sb_flags = cv2.CALIB_CB_NORMALIZE_IMAGE | cv2.CALIB_CB_EXHAUSTIVE
        found, raw = cv2.findChessboardCornersSB(gray, pattern, sb_flags)
        if found:
            corners = raw.reshape(-1, 2).astype(np.float32)
            method = "SB"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    expected = cols * rows
    if corners is None:
        return Detection(False, None, method, elapsed_ms, "未检测到棋盘格")
    if len(corners) != expected or not np.all(np.isfinite(corners)):
        return Detection(False, None, method, elapsed_ms, "角点数量异常")
    h, w = gray.shape[:2]
    if (corners[:, 0].min() < -1 or corners[:, 1].min() < -1
            or corners[:, 0].max() > w or corners[:, 1].max() > h):
        return Detection(False, None, method, elapsed_ms, "角点超出图像范围")
    return Detection(True, corners.astype(np.float32), method, elapsed_ms, "")


def detect_in_image(image: np.ndarray, cols: int, rows: int,
                    max_dim: int = MAX_DETECT_DIM) -> Detection:
    """缩图定位大图中的棋盘，再在原始灰度图上精修角点。"""
    start = time.perf_counter()
    h, w = image.shape[:2]
    gray = _to_gray(image)
    if max(h, w) <= max_dim:
        return detect_in_gray(gray, cols, rows)
    scale = max_dim / float(max(h, w))
    size = (round(w * scale), round(h * scale))
    det = detect_in_gray(cv2.resize(gray, size, interpolation=cv2.INTER_AREA), cols, rows)
    if det.ok:
        # 两个维度独立取整，按像素中心坐标反向映射。
        ratio = np.array([w / size[0], h / size[1]], np.float32)
        seed = (det.corners + 0.5) * ratio - 0.5
        radius = _subpixel_radius(seed, cols, rows)
        refined = cv2.cornerSubPix(gray, seed.copy(), (radius, radius), (-1, -1), SUBPIX_CRITERIA)
        # 不接受弱纹理或反光导致的异常跳点。
        valid = np.linalg.norm(refined - seed, axis=1) <= radius * 0.5
        det.corners = np.where(valid[:, None], refined, seed)
    det.elapsed_ms = (time.perf_counter() - start) * 1000
    return det


def detect_in_gray(gray: np.ndarray, cols: int, rows: int) -> Detection:
    return detect_checkerboard(gray, cols, rows)


def transform_indices(cols: int, rows: int, name: str) -> np.ndarray:
    """返回角点重排索引，对应棋盘格的 4 种对称变换。"""
    grid = np.arange(cols * rows).reshape(rows, cols)
    if name == "identity":
        out = grid
    elif name == "reverse":
        out = grid[::-1, ::-1]
    elif name == "flip_u":
        out = grid[:, ::-1]
    elif name == "flip_v":
        out = grid[::-1, :]
    else:
        raise ValueError(f"unknown transform: {name}")
    return out.reshape(-1)


def apply_transform(corners: np.ndarray, cols: int, rows: int, name: str) -> np.ndarray:
    return corners[transform_indices(cols, rows, name)]


def sampson_distance(F: np.ndarray, pts1: np.ndarray, pts2: np.ndarray) -> np.ndarray:
    """点对应 (pts1, pts2) 关于基础矩阵 F 的 Sampson 距离（像素近似）。"""
    p1 = np.hstack([pts1, np.ones((len(pts1), 1))]).astype(np.float64)
    p2 = np.hstack([pts2, np.ones((len(pts2), 1))]).astype(np.float64)
    Fx1 = p1 @ F.T
    Ftx2 = p2 @ F
    num = np.sum(p2 * Fx1, axis=1) ** 2
    den = Fx1[:, 0] ** 2 + Fx1[:, 1] ** 2 + Ftx2[:, 0] ** 2 + Ftx2[:, 1] ** 2
    den = np.where(den < 1e-12, 1e-12, den)
    return np.sqrt(num / den)


def annotate_frame(frame: np.ndarray, det: Detection, cols: int, rows: int,
                   side_label: str, extra: str | None = None) -> np.ndarray:
    """在原图副本上绘制角点、网格连线与状态面板，返回 BGR 图像。"""
    img = frame.copy()
    h, w = img.shape[:2]
    color_ok = (60, 215, 120)
    color_bad = (0, 165, 255)

    if det.ok and det.corners is not None:
        pts = det.corners.reshape(rows, cols, 2)
        grid = np.round(pts).astype(np.int32)
        for j in range(rows):
            line = np.ascontiguousarray(grid[j]).reshape(-1, 1, 2)
            cv2.polylines(img, [line], False, (80, 230, 140), 1, cv2.LINE_AA)
        for i in range(cols):
            line = np.ascontiguousarray(grid[:, i]).reshape(-1, 1, 2)
            cv2.polylines(img, [line], False, (80, 230, 140), 1, cv2.LINE_AA)
        for k in range(cols * rows):
            x, y = int(round(float(det.corners[k, 0]))), int(round(float(det.corners[k, 1])))
            cv2.circle(img, (x, y), 4, (20, 20, 20), -1, cv2.LINE_AA)
            cv2.circle(img, (x, y), 3, (40, 220, 255), -1, cv2.LINE_AA)
        # 起点标记
        x0, y0 = int(round(float(det.corners[0, 0]))), int(round(float(det.corners[0, 1])))
        cv2.circle(img, (x0, y0), 9, (30, 60, 255), 2, cv2.LINE_AA)
        cv2.putText(img, "START", (min(x0 + 12, w - 60), max(y0 - 10, 16)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (30, 60, 255), 1, cv2.LINE_AA)
        border = color_ok
    else:
        border = color_bad

    # 状态面板
    lines = [f"{side_label}  {'DETECTED' if det.ok else 'NO BOARD'}  {cols}x{rows}"]
    if det.ok:
        lines.append(f"corners={cols * rows}  {det.method}  {det.elapsed_ms:.1f}ms")
    else:
        lines.append("show full board and hold still")
    if extra:
        lines.append(extra)
    panel_w = min(w - 8, max(cv2.getTextSize(t, cv2.FONT_HERSHEY_SIMPLEX, 0.48, 1)[0][0] for t in lines) + 16)
    panel_h = 10 + len(lines) * 20
    panel = img[4:5 + panel_h, 4:5 + panel_w]
    cv2.addWeighted(np.full_like(panel, (18, 22, 28)), 0.72, panel, 0.28, 0, panel)
    cv2.rectangle(img, (4, 4), (4 + panel_w, 4 + panel_h), border, 1, cv2.LINE_AA)
    for idx, text in enumerate(lines):
        color = color_ok if idx == 0 and det.ok else (color_bad if idx == 0 else (225, 230, 235))
        cv2.putText(img, text, (12, 24 + idx * 20), cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA)

    cv2.rectangle(img, (0, 0), (w - 1, h - 1), border, 3)
    return img
