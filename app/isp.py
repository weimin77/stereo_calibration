"""双目预览的亮度增强。左右共用固定曲线，避免逐帧自动曝光引起闪烁。"""

from functools import lru_cache

import cv2
import numpy as np

from .config import AppConfig


@lru_cache(maxsize=32)
def _gamma_lut(gamma: float) -> np.ndarray:
    x = np.arange(256, dtype=np.float32) / 255
    return np.rint(255 * x ** (1 / gamma)).astype(np.uint8)


def enhance(image: np.ndarray, cfg: AppConfig) -> np.ndarray:
    """只处理显示副本，保留采集帧的像素和几何坐标。"""
    if not cfg.isp_enabled:
        return image
    y, cr, cb = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2YCrCb))
    if cfg.isp_denoise:
        # 提亮前降噪，保留棋盘边界，平滑暗处的彩色噪点。
        y = cv2.bilateralFilter(y, 5, 10, 2)
        cr = cv2.GaussianBlur(cr, (3, 3), 0)
        cb = cv2.GaussianBlur(cb, (3, 3), 0)
    y = cv2.LUT(y, _gamma_lut(cfg.isp_gamma))
    if cfg.isp_contrast:
        local = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(y)
        weight = cfg.isp_contrast / 100
        enhanced = cv2.addWeighted(y, 1 - weight, local, weight, 0)
        # 保持纯黑和纯白端点，避免局部均衡让黑场变灰。
        cv2.copyTo(enhanced, cv2.inRange(y, 1, 254), y)
    return cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2BGR)
