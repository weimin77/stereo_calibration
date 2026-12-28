"""用 Middlebury trainingH 比较工作台的传统立体匹配算法。输出 CSV，误差单位为 640 宽图像的像素。

    .venv/bin/python tools/evaluate_stereo.py --check-only
    .venv/bin/python tools/evaluate_stereo.py [--data /path/to/trainingH] [--scene Pipes]
    .venv/bin/python tools/evaluate_stereo.py --matchers stereo sgbm_detail

各算法均搜索 0–159 px，关闭深度过滤，保留各自的默认匹配前 ISP 和其他参数。
合成内参和基线仅用于通过 XYZ 接口测视差，不能用于推断实物测距精度。
比例列取值 0–1。bad1_valid 只统计有效预测，hit1 和 bad1_or_missing 覆盖全部
非遮挡参考像素。common_epe_px 只统计两档都有预测的参考像素，TOTAL 按像素汇总。
"""

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import AppConfig
from app.imaging import Imaging

DATA = ROOT.parent / "MiddEval3-SDK-1.6/MiddEval3/trainingH"
MATCHERS = ("stereo", "stereo_precision", "sgbm", "sgbm_detail", "rgb_near")
WIDTH = 640


def read_disparity(path):
    # Middlebury 已按像素存储真实视差。PFM 的 scale 只取符号判断字节序。
    # OpenCV 读取本地的 -0.003922 文件会额外将视差放大约 255 倍。
    with path.open("rb") as f:
        if f.readline().strip() != b"Pf":
            raise ValueError(f"需要单通道 PFM 文件 {path}")
        w, h = map(int, f.readline().split())
        dtype = "<f4" if float(f.readline()) < 0 else ">f4"
        return np.fromfile(f, dtype).reshape(h, w)[::-1].astype(np.float32)


class Scene:
    """将已校正的左右图按原尺寸交给 Imaging，真值单独映射到输出网格。"""

    def __init__(self, folder):
        self.name = folder.name
        self.left, self.right = [cv2.imread(str(folder / f"im{i}.png")) for i in (0, 1)]
        mask = cv2.imread(str(folder / "mask0nocc.png"), cv2.IMREAD_GRAYSCALE)
        gt = read_disparity(folder / "disp0GT.pfm")
        if any(a is None or a.shape[:2] != gt.shape for a in (self.left, self.right, mask)):
            raise ValueError(f"图像缺失或与真值尺寸不一致 {folder}")
        h, w = gt.shape
        if w < WIDTH:
            raise ValueError(f"原图宽度不足 {WIDTH} px {folder}")
        size = (WIDTH, round(h * WIDTH / w))
        # 固定输出焦距约 250 px，水平基线 40 mm，实际 fB 由校正矩阵给出。
        f = 250. * w / WIDTH
        k = np.array([[f, 0, (w - 1) / 2], [0, f, (h - 1) / 2], [0., 0., 1.]])
        d, r, t = np.zeros(5), np.eye(3), np.array([[-.04], [0.], [0.]])
        self.result = {
            "created_at": self.name, "image_size": (w, h), "rectify_alpha": 0.,
            "K_left": k, "K_right": k, "D_left": d, "D_right": d, "R": r, "T": t * 1000,
        }
        r1, _, self.p, p2, *_ = cv2.stereoRectify(
            k, d, k, d, (w, h), r, t, flags=cv2.CALIB_ZERO_DISPARITY, alpha=0, newImageSize=size)
        self.fb = -p2[0, 3]
        mx, my = cv2.initUndistortRectifyMap(k, d, r1, self.p, size, cv2.CV_32FC1)
        # 像素中心逆映射，视差与遮挡标签取同一个最近邻，不跨轮廓混合前后景。
        self.truth = cv2.remap(gt, mx, my, cv2.INTER_NEAREST) * (self.p[0, 0] / f)
        nocc = cv2.remap(mask, mx, my, cv2.INTER_NEAREST) == 255
        self.ref = nocc & np.isfinite(self.truth) & (self.truth > 0)
        self.truth[~self.ref] = np.nan
        if not self.ref.any():
            raise ValueError(f"没有非遮挡真值 {folder}")
        # 3×3 邻域内的有效视差跨度超过 2 px，作为物体边界评测区。
        hi = cv2.dilate(np.where(self.ref, self.truth, 0.), None)
        lo = cv2.erode(np.where(self.ref, self.truth, np.inf), None)
        self.edge = self.ref & (hi - lo > 2)

    def imaging_pair(self, sample_id):
        return self.result, AppConfig(isp_enabled=False), self.left, self.right, None, None

    def predict(self, imaging, matcher):
        data, headers = imaging.frame(
            self, sample_id=self.name, width=WIDTH, matcher=matcher,
            params={"min_disparity": 0, "num_disparities": 160, "depth_min_m": 0, "depth_max_m": 0},
        )
        shape = int(headers["X-Height"]), int(headers["X-Width"])
        if shape != self.truth.shape or headers["X-Reference-Camera"] != "left":
            raise ValueError(f"返回的深度与参考坐标系不一致 {self.name}")
        xyz = np.frombuffer(data, "<f4", count=self.truth.size * 3).reshape(*shape, 3)
        z = xyz[..., 2]
        valid = np.isfinite(z) & (z > 0)
        # 独立验证原生库的 XYZ 与计算真值网格时的投影矩阵一致。
        y, x = np.where(valid)
        for axis, pixels in enumerate((x, y)):
            projected = self.p[axis, axis] * xyz[..., axis][valid] / z[valid] + self.p[axis, 2]
            if not np.allclose(projected, pixels, rtol=0, atol=.001):
                raise ValueError(f"投影矩阵与原生库不一致 {self.name}")
        return np.divide(self.fb, z, out=np.full_like(z, np.nan), where=valid)


def scores(scene, predictions):
    common = scene.ref & np.isfinite(predictions[0]) & np.isfinite(predictions[1])
    for prediction in predictions:
        error = np.abs(prediction - scene.truth)
        valid = scene.ref & np.isfinite(prediction)
        hit = valid & (error <= 1.)
        yield Counter(ref=scene.ref.sum(), valid=valid.sum(), hit=hit.sum(),
                      common=common.sum(), error=error[common].sum(dtype=np.float64),
                      edge=scene.edge.sum(), edge_hit=(scene.edge & hit).sum())


def row(name, matcher, s):
    def ratio(a, b):
        return f"{a / b:.6f}" if b else ""

    return (name, matcher, s["ref"], s["valid"], ratio(s["valid"], s["ref"]),
            ratio(s["valid"] - s["hit"], s["valid"]), ratio(s["ref"] - s["hit"], s["ref"]),
            ratio(s["hit"], s["ref"]), s["common"], ratio(s["error"], s["common"]),
            s["edge"], ratio(s["edge_hit"], s["edge"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--scene", action="append", help="场景名，可多次指定，默认全部")
    parser.add_argument("--matchers", choices=MATCHERS, nargs=2, default=("stereo", "stereo_precision"),
                        help="待比较的两个算法，默认 stereo stereo_precision")
    parser.add_argument("--check-only", action="store_true", help="只检查数据和参考网格，不执行匹配")
    args = parser.parse_args()
    if args.matchers[0] == args.matchers[1]:
        parser.error("请指定两种不同的匹配算法")
    names = args.scene or sorted(p.parent.name for p in args.data.glob("*/disp0GT.pfm"))
    if not names:
        parser.error(f"未找到 Middlebury 场景 {args.data}")
    out = csv.writer(sys.stdout, lineterminator="\n")
    if args.check_only:
        out.writerow(("scene", "ref_px", "edge_px", "median_disp_px", "fb_px_m"))
        for name in names:
            s = Scene(args.data / name)
            out.writerow((name, s.ref.sum(), s.edge.sum(), np.median(s.truth[s.ref]), s.fb))
        return

    out.writerow(("scene", "matcher", "ref_px", "valid_px", "coverage", "bad1_valid",
                  "bad1_or_missing", "hit1", "common_px", "common_epe_px", "edge_px", "edge_hit1"))
    totals = {m: Counter() for m in args.matchers}
    imaging = Imaging()
    try:
        for name in names:
            scene = Scene(args.data / name)
            predictions = [scene.predict(imaging, m) for m in args.matchers]
            for matcher, score in zip(args.matchers, scores(scene, predictions)):
                totals[matcher].update(score)
                out.writerow(row(name, matcher, score))
            sys.stdout.flush()
    finally:
        imaging.close()
    for matcher, score in totals.items():
        out.writerow(row("TOTAL", matcher, score))


if __name__ == "__main__":
    main()
