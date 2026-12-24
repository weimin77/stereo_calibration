"""合成双目场景：用于虚拟相机演示与无硬件条件下的算法验证。

渲染时对每个像素的归一化视线做畸变校正，再与棋盘格平面求交并采样纹理，
因此成像严格符合针孔 + 径向/切向畸变模型，与真实相机标定模型一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np


@dataclass(frozen=True)
class BoardSpec:
    cols: int
    rows: int
    square_size_mm: float
    margin_squares: float = 1.0

    @property
    def margin_mm(self) -> float:
        return self.margin_squares * self.square_size_mm

    @property
    def size_mm(self) -> tuple[float, float]:
        sq = self.square_size_mm
        return (
            2 * self.margin_mm + (self.cols + 1) * sq,
            2 * self.margin_mm + (self.rows + 1) * sq,
        )


@lru_cache(maxsize=16)
def _board_texture(cols: int, rows: int, square_size_mm: float, margin_squares: float,
                   px_per_mm: int = 3):
    board = BoardSpec(cols, rows, square_size_mm, margin_squares)
    w_mm, h_mm = board.size_mm
    tw, th = int(round(w_mm * px_per_mm)), int(round(h_mm * px_per_mm))
    tex = np.full((th, tw, 3), 242, np.uint8)
    sq = square_size_mm * px_per_mm
    m = board.margin_mm * px_per_mm
    for i in range(cols + 1):
        for j in range(rows + 1):
            if (i + j) % 2 == 0:
                x0 = int(round(m + i * sq))
                x1 = int(round(m + (i + 1) * sq))
                y0 = int(round(m + j * sq))
                y1 = int(round(m + (j + 1) * sq))
                tex[y0:y1, x0:x1] = 18
    tex.setflags(write=False)
    return tex, px_per_mm, board.margin_mm


def _rays_for(K: np.ndarray, D: np.ndarray, image_size: tuple[int, int]) -> np.ndarray:
    w, h = image_size
    u, v = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    pix = np.stack([u.ravel(), v.ravel()], axis=1).reshape(-1, 1, 2)
    und = cv2.undistortPoints(pix, K, D).reshape(-1, 2)
    return np.concatenate([und, np.ones((und.shape[0], 1), np.float32)], axis=1)


def _scaled_intrinsics(K: np.ndarray, scale: float) -> np.ndarray:
    K = np.asarray(K, np.float64)
    return np.array([
        [K[0, 0] * scale, 0.0, (K[0, 2] + 0.5) * scale - 0.5],
        [0.0, K[1, 1] * scale, (K[1, 2] + 0.5) * scale - 0.5],
        [0.0, 0.0, 1.0],
    ], np.float64)


def render_board(
    K: np.ndarray,
    D: np.ndarray,
    rvec: np.ndarray,
    tvec: np.ndarray,
    board: BoardSpec,
    image_size: tuple[int, int],
    scale: float = 1.0,
    rays: np.ndarray | None = None,
    bg_color: tuple[int, int, int] = (64, 72, 82),
    noise_sigma: float = 0.0,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """渲染棋盘格在给定位姿下的图像（BGR）。

    rvec/tvec 将棋盘格坐标系（原点在左上内角点，Z=0 平面）变换到相机坐标系。
    为避免实时场景下逐像素计算过慢，可先在较低分辨率渲染再放大（scale < 1），
    内参按像素中心对齐规则精确缩放，投影关系保持不变。
    """
    w, h = image_size
    iw, ih = int(round(w * scale)), int(round(h * scale))
    texture, px_per_mm, margin_mm = _board_texture(
        board.cols, board.rows, board.square_size_mm, board.margin_squares
    )
    if rays is None:
        rays = _rays_for(_scaled_intrinsics(K, scale), D, (iw, ih))

    R = cv2.Rodrigues(np.asarray(rvec, np.float64))[0].astype(np.float32)
    t = np.asarray(tvec, np.float32).reshape(3)
    # 射线方向在棋盘格坐标系下：dR = d @ R，其中 R^T 将相机坐标转到棋盘格坐标
    dR = rays @ R
    normal_z = dR[:, 2]
    num = float(R[:, 2] @ t)
    safe = np.where(np.abs(normal_z) < 1e-6, 1e-6, normal_z)
    s = num / safe
    valid = (np.abs(normal_z) >= 1e-6) & (s > 0)
    tR = t @ R
    offset = margin_mm + board.square_size_mm
    # 纹理方格边界位于纹素中心之间的 -0.5 处（像素中心为整数坐标）
    tex_x = (s * dR[:, 0] - tR[0] + offset) * px_per_mm - 0.5
    tex_y = (s * dR[:, 1] - tR[1] + offset) * px_per_mm - 0.5
    map_x = tex_x.reshape(ih, iw).astype(np.float32)
    map_y = tex_y.reshape(ih, iw).astype(np.float32)
    try:
        fixed_x, fixed_y = cv2.convertMaps(map_x, map_y, cv2.CV_16SC2)
        img = cv2.remap(
            texture, fixed_x, fixed_y, cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT, borderValue=bg_color,
        )
    except cv2.error:
        img = cv2.remap(
            texture, map_x, map_y, cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT, borderValue=bg_color,
        )
    img[~valid.reshape(ih, iw)] = bg_color
    if (iw, ih) != (w, h):
        img = cv2.resize(img, (w, h), interpolation=cv2.INTER_LINEAR)
    if noise_sigma > 0:
        if rng is None:
            rng = np.random.default_rng()
        amp = max(1, int(round(noise_sigma * 1.5)))
        noise = rng.integers(-amp, amp + 1, size=img.shape, dtype=np.int16)
        img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        img = cv2.GaussianBlur(img, (3, 3), 0.5)
    return img


class VirtualStereoRig:
    """带真值的虚拟双目相机，位姿随时间的平滑轨迹变化。"""

    BASE_SIZE = (640, 480)

    def __init__(self, width: int = 640, height: int = 480):
        sx = width / self.BASE_SIZE[0]
        sy = height / self.BASE_SIZE[1]
        self.image_size = (width, height)
        self.K_left = np.array([
            [620.0 * sx, 0.0, 320.0 * sx],
            [0.0, 620.0 * sy, 240.0 * sy],
            [0.0, 0.0, 1.0],
        ], np.float64)
        self.D_left = np.array([-0.12, 0.05, 0.0008, -0.0006, -0.01], np.float64)
        self.K_right = np.array([
            [628.0 * sx, 0.0, 316.0 * sx],
            [0.0, 624.0 * sy, 244.0 * sy],
            [0.0, 0.0, 1.0],
        ], np.float64)
        self.D_right = np.array([-0.10, 0.03, -0.0005, 0.0007, 0.0], np.float64)
        self.R = cv2.Rodrigues(np.array([0.015, -0.022, 0.008]))[0]
        self.T = np.array([-120.0, 1.5, -1.0], np.float64)
        self.render_scale = 1.0
        iw, ih = int(round(width * self.render_scale)), int(round(height * self.render_scale))
        self._rays = {
            "left": _rays_for(_scaled_intrinsics(self.K_left, self.render_scale), self.D_left, (iw, ih)),
            "right": _rays_for(_scaled_intrinsics(self.K_right, self.render_scale), self.D_right, (iw, ih)),
        }
        self._rng = np.random.default_rng(2024)

    def pose_at(self, t: float) -> tuple[np.ndarray, np.ndarray]:
        rvec = np.array([
            0.30 * np.sin(0.85 * t + 0.2),
            0.32 * np.sin(0.65 * t + 1.4),
            0.22 * np.sin(0.45 * t + 2.3),
        ])
        tvec = np.array([
            90.0 * np.sin(0.75 * t + 0.4),
            65.0 * np.sin(0.95 * t + 1.0),
            760.0 + 130.0 * np.sin(0.55 * t + 2.6),
        ])
        return rvec, tvec

    def board(self, cols: int, rows: int, square_size_mm: float) -> BoardSpec:
        return BoardSpec(cols, rows, square_size_mm)

    def render_side(self, side: str, rvec: np.ndarray, tvec: np.ndarray,
                    board: BoardSpec, add_noise: bool = True) -> np.ndarray:
        if side == "left":
            K, D = self.K_left, self.D_left
        else:
            K, D = self.K_right, self.D_right
            R_l = cv2.Rodrigues(np.asarray(rvec, np.float64))[0]
            rvec = cv2.Rodrigues(self.R @ R_l)[0].ravel()
            tvec = self.R @ np.asarray(tvec, np.float64) + self.T
        return render_board(
            K, D, rvec, tvec, board, self.image_size,
            scale=self.render_scale,
            rays=self._rays[side],
            noise_sigma=1.6 if add_noise else 0.0,
            rng=self._rng,
        )

    def render_pair_at(self, t: float, board: BoardSpec, add_noise: bool = True):
        rvec, tvec = self.pose_at(t)
        return (
            self.render_side("left", rvec, tvec, board, add_noise),
            self.render_side("right", rvec, tvec, board, add_noise),
        )

    def _projected_ok(self, rvec, tvec, board: BoardSpec, margin: float) -> bool:
        objp = board_object_points(board.cols, board.rows, board.square_size_mm)
        corners = []
        for side, K, D in (("left", self.K_left, self.D_left), ("right", self.K_right, self.D_right)):
            rv, tv = rvec, tvec
            if side == "right":
                R_l = cv2.Rodrigues(np.asarray(rvec, np.float64))[0]
                rv = cv2.Rodrigues(self.R @ R_l)[0].ravel()
                tv = self.R @ np.asarray(tvec, np.float64) + self.T
            pts, _ = cv2.projectPoints(objp, rv, tv, K, D)
            pts = pts.reshape(-1, 2)
            w, h = self.image_size
            if (pts[:, 0].min() < margin or pts[:, 1].min() < margin
                    or pts[:, 0].max() > w - 1 - margin or pts[:, 1].max() > h - 1 - margin):
                return False
            corners.append(pts)
        return True

    def sample_poses(self, board: BoardSpec, n: int, seed: int = 0,
                     margin: float = 14.0) -> list[tuple[np.ndarray, np.ndarray]]:
        """采样 n 组左右相机均完整可见的多样化位姿，用于测试与合成标定。"""
        rng = np.random.default_rng(seed)
        poses: list[tuple[np.ndarray, np.ndarray]] = []
        attempts = 0
        while len(poses) < n and attempts < n * 200:
            attempts += 1
            rx = rng.uniform(-0.34, 0.34)
            ry = rng.uniform(-0.34, 0.34)
            rz = rng.uniform(-0.25, 0.25)
            tx = rng.uniform(-95.0, 95.0)
            ty = rng.uniform(-65.0, 65.0)
            tz = rng.uniform(620.0, 930.0)
            rvec = np.array([rx, ry, rz])
            tvec = np.array([tx, ty, tz])
            if self._projected_ok(rvec, tvec, board, margin):
                poses.append((rvec, tvec))
        if len(poses) < n:
            raise RuntimeError("无法生成足够的有效位姿")
        return poses


def board_object_points(cols: int, rows: int, square_size_mm: float) -> np.ndarray:
    pts = np.array(
        [[i * square_size_mm, j * square_size_mm, 0.0]
         for j in range(rows) for i in range(cols)],
        np.float32,
    )
    return pts
