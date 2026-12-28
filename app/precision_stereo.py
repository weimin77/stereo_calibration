"""传统双目精度档。视差和容差统一以输出图像的像素为单位，0 表示无效。"""

import math
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import cv2
import numpy as np


def _mean(a, radius):
    return cv2.boxFilter(a, -1, (2 * radius + 1,) * 2, borderType=cv2.BORDER_CONSTANT)


def _normalize(gray, window):
    # 对两路独立的自动曝光和照明渐变不敏感，限制平坦区域的噪声放大。
    v = gray.astype(np.float32)
    mu = cv2.blur(v, (window, window))
    variance = cv2.blur(v * v, (window, window)) - mu * mu
    return (v - mu) / np.sqrt(np.maximum(variance, 0) + 36.)


@lru_cache(maxsize=4)
def _grid(shape):
    grid = np.indices(shape, dtype=np.float32)
    grid.flags.writeable = False
    return grid


def _warp(a, d, interpolation=cv2.INTER_LINEAR):
    y, x = _grid(d.shape)
    return cv2.remap(a, x - d, y, interpolation)


def _search(width, fb, p):
    # 自动模式特意保留远端至零视差作为竞争候选，避免将远背景强制匹配到工作范围内。
    low, count = p["min_disparity"], p["num_disparities"]
    if count:
        if count >= width or low + count > width:
            raise ValueError("视差搜索范围超出输出宽度")
        return low, count, low, low + count - 1
    near, far = fb / p["working_near_m"], fb / p["working_far_m"]
    count = min(math.ceil((near + 3) / 16), (width - 1) // 16) * 16
    if far >= count:
        raise ValueError("匹配距离超出双目重叠范围，请增大匹配远限")
    return 0, count, far, near


def _bidirectional(left, right, low, count, scale, block, p, reverse=None, pool=None):
    start = math.floor(low * scale)
    span = math.ceil(((low + count) * scale - start) / 16) * 16
    pad = start + span
    matcher = cv2.StereoSGBM_create(
        minDisparity=start, numDisparities=span, blockSize=block,
        P1=p["p1_factor"] * block ** 2, P2=p["p2_factor"] * block ** 2,
        disp12MaxDiff=1, preFilterCap=31, uniquenessRatio=p["uniqueness_ratio"],
        speckleWindowSize=48, speckleRange=2, mode=cv2.STEREO_SGBM_MODE_SGBM_3WAY,
    )

    def pixels(raw):
        d = raw.astype(np.float32) / 16
        d[d < start] = 0
        return d

    def compute(a, b):
        # 补边只解除 OpenCV 左侧无效条带，随后检查真实对应点是否越界。
        inputs = [cv2.copyMakeBorder(i, 0, 0, pad, 0, cv2.BORDER_REPLICATE) for i in (a, b)]
        return pixels(matcher.compute(*inputs)[:, pad:])

    # 同一 OpenCV 运行库中的两个并发匹配会让其中一路的条带计算串行化。
    # 仅在已验证的版本组合中将反向匹配交给独立的原生运行库。
    pending = None
    if reverse is not None and pool is not None and cv2.__version__.startswith("5.1."):
        pending = pool.submit(reverse, left, right, start, span, block,
                              p["p1_factor"], p["p2_factor"], p["uniqueness_ratio"])
    d = compute(left, right)
    raw = pending.result() if pending is not None else None
    backward = pixels(raw) if raw is not None else compute(right[:, ::-1], left[:, ::-1])[:, ::-1].copy()
    back = _warp(backward, d)
    # 不在深度跳变或无效点之间插值。
    nearest = _warp(backward, d, cv2.INTER_NEAREST)
    back = np.where(np.abs(back - nearest) < .7, back, nearest)
    valid = ((d > 0) & (back > 0) & (d <= np.arange(d.shape[1]))
             & (np.abs(d - back) <= p["lr_max_diff_px"] * scale))
    return np.where(valid, (d + back) * (.5 / scale), 0.)


def _fit_plane(d, weight, radius, tolerance):
    """局部最小二乘拟合视差平面。邻域支持不足、残差大或斜率过高时拒绝。"""
    y, x = _grid(d.shape)
    mass = _mean(weight, radius)
    denom = np.maximum(mass, 1e-5)

    def moment(a):
        return _mean(a * weight, radius) / denom

    u, v, z = moment(x), moment(y), moment(d)
    xx, yy, xy = moment(x*x) - u*u + .125, moment(y*y) - v*v + .125, moment(x*y) - u*v
    xz, yz = moment(x*d) - u*z, moment(y*d) - v*z
    det = np.maximum(xx * yy - xy * xy, .001)
    a, b = (yy * xz - xy * yz) / det, (xx * yz - xy * xz) / det
    residual = moment(d*d) - z*z - a*xz - b*yz
    estimate = z + a * (x-u) + b * (y-v)
    ok = (mass >= .35) & (residual < tolerance**2) & (a*a + b*b < .36) & (estimate > 0)
    return np.where(ok, estimate, 0.)


def _surface(d):
    local = _fit_plane(d, (d > 0).astype(np.float32), 3, .85)
    support = (local > 0) & (d > 0) & (np.abs(local - d) < 1.25)
    wide = _fit_plane(d, support.astype(np.float32), 9, .7)
    plane = np.where((wide > 0) & (np.abs(wide - local) < 1.), wide, local)
    # 只细化已有一致候选或小缺口。新点也必须通过后续光度验证。
    return np.where((plane > 0) & ((d == 0) | (np.abs(d - plane) < 1.4)), plane, d)


def _photometric(d, normalized, gradient):
    """在更密的原图采样网格上检验相关性，沿极线做一步带阻尼的亚像素更新。"""
    h, w = d.shape
    left, right = normalized
    size = left.shape[::-1]
    scale = size[0] / w
    high = cv2.resize(d, size)
    nearest = cv2.resize(d, size, interpolation=cv2.INTER_NEAREST)
    shift = np.where(np.abs(high - nearest) > .7, nearest, high) * scale
    valid = ((shift > 0) & (nearest > 0) & (shift <= np.arange(size[0]))).astype(np.float32)
    warped = _warp(right, shift)

    def aggregate(a):
        return _mean(cv2.resize(valid * a, (w, h), interpolation=cv2.INTER_AREA), 4)

    l2, r2 = aggregate(left * left), aggregate(warped * warped)
    corr = aggregate(left * warped) / np.sqrt(l2 * r2 + 1e-5)
    if gradient is not None:
        grad = _warp(gradient, shift)
        delta = aggregate(grad * (warped - left)) / (aggregate(grad * grad) + .008 * aggregate(1.) + .0001)
        d = np.where((d > 0) & (corr > .2), d + np.clip(delta * (.9 / scale), -.35, .35), d)
    median = cv2.medianBlur(d, 5)
    smooth = (median > 0) & (d > 0) & (np.abs(median - d) < .7)
    return np.where(smooth, median, d), corr, np.minimum(l2, r2)


def _fuse(d, images, previous):
    old_d, old_images = previous
    # 两侧对应位置均静止且都有一致的新测量时才做递归平均，绝不沿用消失的点。
    change = [cv2.blur(cv2.absdiff(a, b), (7, 7)) for a, b in zip(images, old_images)]
    static = (change[0] < 6) & (_warp(change[1], d) < 6)
    keep = static & (old_d > 0) & (d > 0) & (np.abs(d - old_d) < .75)
    return np.where(keep, .55 * old_d + .45 * d, d)


def _remove_islands(d, area, tolerance):
    # 匹配器各自的斑点检查不能消除联合校验后新形成的孤立块。
    # OpenCV 只用定点副本判定连通性，输出保留原始浮点值。
    if area:
        pixels = max(1, round(area * (d.shape[1] / 640) ** 2))
        labels = np.rint(d * 32).astype(np.int16)
        cv2.filterSpeckles(labels, 0, pixels, round(tolerance * 32))
        d[labels == 0] = 0


def _confidence(d, normalized, fine, coarse, corr):
    """检查附近的其他位移是否也能解释该纹理，降低重复图案和跨轮廓误配的权重。"""
    left, right = normalized
    valid = (d > 0).astype(np.float32)
    l2 = _mean(valid * left * left, 4)

    def score(delta):
        warped = _warp(right, d + delta)
        r2 = _mean(valid * warped * warped, 4)
        return _mean(valid * left * warped, 4) / np.sqrt(l2 * r2 + 1e-5)

    center = score(0)
    margin = np.clip(center - np.maximum(score(-2), score(2)), 0, .3)
    both = (fine > 0) & (coarse > 0)
    agree = both & (np.abs(fine - coarse) < 1.25)
    support = _mean(agree.astype(np.float32), 3)
    # 两个不同代价函数、相邻像素与相邻视差共同提供佐证。
    return (.55 * corr + .45 * center + .4 * support + .4 * agree
            + .8 * margin - .16 * (both & ~agree))


def precision_disparity(first, second, size, fb, p, match_isp, reference, previous=None, reverse=None):
    """原生 Stereo 与较细网格上的双向 SGBM 独立运行，最后联合校验。"""
    low, count, minimum, maximum = _search(size[0], fb, p)
    # 待工作线程完成后才允许原生句柄用于重投影，异常离开时也等待。
    with ThreadPoolExecutor(max_workers=2) as pool:
        native = pool.submit(reference, size, low, count)
        gray = [cv2.cvtColor(im, cv2.COLOR_BGR2GRAY) for im in (first, second)]
        images = [cv2.resize(im, size, interpolation=cv2.INTER_AREA) for im in gray]
        scale = min(1.5, gray[0].shape[1] / size[0])
        fine_size = tuple(round(n * scale) for n in size)
        fine = [cv2.resize(im, fine_size, interpolation=cv2.INTER_AREA) for im in gray]
        if match_isp:
            clahe = cv2.createCLAHE(2., (8, 8))
            fine = [clahe.apply(im) for im in fine]
        fine = _bidirectional(*fine, low, count, fine_size[0] / size[0], p["block_size"], p, reverse, pool)
        # 优先保留细网格的轮廓，跨越遮挡边界时只取最近的实际测量。
        mean = cv2.resize(fine, size, interpolation=cv2.INTER_AREA)
        nearest = cv2.resize(fine, size, interpolation=cv2.INTER_NEAREST_EXACT)
        fine = np.where(np.abs(nearest - mean) < 1., mean, nearest)
        # 在等待原生 Stereo 的间隙准备光度校验，复用同一帧的归一化结果。
        window = 2 * round(5 * (gray[0].shape[1] / size[0])) + 1
        photo = [_normalize(i, window) for i in gray]
        gradient = cv2.Sobel(photo[1], cv2.CV_32F, 1, 0, ksize=3, scale=.125) if p["photo_refine"] else None
        normalized = [_normalize(i, 15) for i in images]
        coarse = native.result()
    d = _surface(np.where(fine > 0, fine, coarse))
    d, corr, energy = _photometric(d, photo, gradient)
    confidence = _confidence(d, normalized, fine, coarse, corr)
    valid = ((energy > .005) & (corr > p["min_correlation"]) & (confidence > p["min_confidence"])
             & (d >= minimum) & (d <= maximum))
    d = np.where(valid, d, 0.)
    _remove_islands(d, p["speckle_window_size"], p["speckle_diff"])
    if previous is not None:
        d = _fuse(d, images, previous)
    return d, (d, images)
