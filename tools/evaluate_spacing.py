"""离线评估标定样本的棋盘相邻角点间距，使用工作台实际输出的米制 XYZ。

    .venv/bin/python tools/evaluate_spacing.py --width 640
    .venv/bin/python tools/evaluate_spacing.py --matchers stereo sgbm_detail --per-sample

all 按各算法有效边统计，common 只比较各算法共同测到的同一条棋盘边。
覆盖率的分母为所有应有边数，超差率的分母为参与统计的有效边数。
这是标定样本上的间距复核，不能据此估算其他物体的绝对深度误差。
"""

import argparse
import csv
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.calibration import prepare_stereo_vision
from app.checkerboard import apply_transform, detect_in_image
from app.config import data_root
from app.imaging import Imaging
from app.precision_calibration import refine_calibration
from app.session import CalibrationSession


def reference_camera(result, side):
    """复用标定导出对内外参的换序和反向变换，R1 与成像输出尺寸无关。"""
    text, swapped = prepare_stereo_vision(result, allow_swap=True)
    if side != ("right" if swapped else "left"):
        raise ValueError("成像参考相机与所用标定不一致")
    fs = cv2.FileStorage(text, cv2.FILE_STORAGE_READ | cv2.FILE_STORAGE_MEMORY)
    try:
        return tuple(fs.getNode(k).mat() for k in ("M1", "D1", "R1"))
    finally:
        fs.release()


def output_intrinsics(xyz):
    # 不同 OpenCV 版本对含畸变相机校正后的裁剪焦距略有差异。
    # 从工作台反投影的射线反求该帧真实内参，拟合过程不使用棋盘位置和格距。
    y, x = np.where(np.isfinite(xyz).all(axis=2) & (xyz[..., 2] > 0))
    if not len(x) or np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    step = max(1, len(x) // 4096)
    x, y = x[::step], y[::step]
    points = xyz[y, x].astype(float)
    k = np.eye(3)
    for i, pixels in enumerate((x, y)):
        ray = points[:, i] / points[:, 2]
        f, c = np.polyfit(ray, pixels, 1)
        if f <= 0 or not np.allclose(f * ray + c, pixels, atol=.001, rtol=0):
            raise ValueError("无法从输出 XYZ 还原投影矩阵")
        k[i, i], k[i, 2] = f, c
    return k


def lengths_mm(xyz, corners, camera, rows, cols):
    out = output_intrinsics(xyz)
    if out is None:
        return np.full(rows * (cols - 1) + cols * (rows - 1), np.nan)
    k, d, r = camera
    undistort = getattr(cv2, "undistortPointsIter", cv2.undistortPoints)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, 1e-6)
    uv = undistort(corners.astype(float), k, d, R=r, P=out, criteria=criteria).reshape(-1, 2)
    # 全精度双线性采样。四邻点有缺测时，该角点及其相接的边均标记为缺测。
    h, w = xyz.shape[:2]
    inside = np.all((uv >= 0) & (uv < (w - 1, h - 1)), axis=1)
    xy = np.floor(np.where(inside[:, None], uv, 0)).astype(int)
    x, y = xy.T
    dx, dy = (uv - xy).T[:, :, None]
    patch = np.stack([xyz[y, x], xyz[y, x + 1], xyz[y + 1, x], xyz[y + 1, x + 1]])
    valid = inside & (patch[..., 2] > 0).all(axis=0) & np.isfinite(patch).all(axis=(0, 2))
    a, b, c, d = patch
    points = ((1 - dx) * a + dx * b) * (1 - dy) + ((1 - dx) * c + dx * d) * dy
    points[~valid] = np.nan
    board = points.reshape(rows, cols, 3) * 1000
    return np.concatenate([np.linalg.norm(np.diff(board, axis=i), axis=2).ravel() for i in (0, 1)])


def measure(session, imaging, result, matcher, width, detections):
    cols, rows = result["board"]["cols"], result["board"]["rows"]
    align = {v["sample_id"]: v["alignment"] for v in result["per_view"]}
    camera = None
    edges = []
    for sid in result["samples_used"]:
        data, headers = imaging.frame(session, sample_id=sid, width=width, matcher=matcher)
        side = headers["X-Reference-Camera"]
        refined = headers.get("X-Geometry-Refined", "off")
        if camera is None:
            calibration = result
            if refined == "on":
                cached = getattr(imaging, "_precision_calibration", None)
                calibration, report = cached[1:] if cached else refine_calibration(result, session.store)
                if not report["used"]:
                    raise ValueError("无法复现当前成像使用的精调标定")
            camera = reference_camera(calibration, side)
            geometry = (side, refined)
        elif (side, refined) != geometry:
            raise ValueError("评测期间成像几何发生变化")
        if (sid, side) not in detections:
            image = session.store.load_image(session.store.get(sid), side)
            det = detect_in_image(image, cols, rows)
            if not det.ok:
                raise ValueError(f"{sid} {side} 无法复现标定角点")
            # 按标定左目统一编号，允许两档算法分别选择不同的参考相机。
            detections[sid, side] = (apply_transform(det.corners, cols, rows, align[sid])
                                     if side == "right" else det.corners)
        h, w = int(headers["X-Height"]), int(headers["X-Width"])
        xyz = np.frombuffer(data, "<f4", count=h * w * 3).reshape(h, w, 3)
        edges.append(lengths_mm(xyz, detections[sid, side], camera, rows, cols))
    return geometry, np.stack(edges)


def metrics(lengths, target):
    values = lengths[np.isfinite(lengths)]
    n = values.size
    if not n:
        return (lengths.size, 0, 0., "", "", "", 0, "")
    err = np.abs(values - target)
    over = int(np.count_nonzero(err > .5))
    return (lengths.size, n, n / lengths.size, np.median(values), np.median(err),
            np.percentile(err, 95), over, over / n)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=data_root())
    parser.add_argument("--width", type=int, choices=(320, 640), default=640)
    parser.add_argument("--matchers", nargs=2, default=("stereo", "stereo_precision"),
                        choices=("stereo", "stereo_precision", "census5", "sgbm", "sgbm_detail", "rgb_near"))
    parser.add_argument("--per-sample", action="store_true", help="在总表之前逐样本输出")
    args = parser.parse_args()
    if args.matchers[0] == args.matchers[1]:
        parser.error("请指定两种不同的匹配算法")
    if not (args.data / "results/calibration_latest.json").is_file():
        parser.error("未找到已保存的标定结果")
    session = CalibrationSession(root=args.data)
    imaging = Imaging()
    try:
        status = session.get_calibration()
        result = status["result"]
        if not result or status["stale"] or not result["samples_used"]:
            parser.error("缺少有效标定或原始样本")
        detections = {}
        results = [measure(session, imaging, result, m, args.width, detections) for m in args.matchers]
    finally:
        imaging.close()
        session.shutdown()

    target = result["board"]["square_size_mm"]
    common = np.isfinite(results[0][1]) & np.isfinite(results[1][1])
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(("sample", "matcher", "width", "camera", "refined", "target_mm", "scope",
                  "total", "valid", "coverage", "median_mm", "median_abs_err_mm", "p95_abs_err_mm",
                  "over_0.5_mm", "over_0.5_rate"))
    samples = list(enumerate(result["samples_used"])) if args.per_sample else []
    for index, sid in [*samples, (slice(None), "TOTAL")]:
        for mode, ((side, refined), edges) in zip(args.matchers, results):
            selected = edges[index]
            for scope, values in (("all", selected), ("common", np.where(common[index], selected, np.nan))):
                out.writerow((sid, mode, args.width, side, refined, target, scope, *metrics(values, target)))


if __name__ == "__main__":
    main()
