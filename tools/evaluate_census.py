"""通过工作台成像管线对比同帧 D405 原生深度，输出逐场景与像素合并的 JSON 行。

    .venv/bin/python tools/evaluate_census.py
    .venv/bin/python tools/evaluate_census.py --data /path/to/data_oven3

只读左右灰度图和采集元数据进行预测。原生深度只在两档计算完成后读取。
"""

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import AppConfig
from app.imaging import Imaging
from tools.evaluate_pico import IR_ROOT


def inputs(folder):
    sid = folder.name
    streams = json.loads((folder / "capture.json").read_text(encoding="utf-8"))["streams"]
    size = (640, 360)
    meta = streams["ir_left"]
    for stream in ("ir_left", "ir_right", "depth"):
        current = streams[stream]
        if ((current["width"], current["height"]) != size or any(current["coeffs"]) or
                any(current[k] != meta[k] for k in ("fx", "fy", "ppx", "ppy"))):
            raise ValueError(f"{sid} 需要同一校正网格下的 640×360 左右图和深度图")
    if not np.isclose(streams["depth"]["depth_scale_m"], .0001):
        raise ValueError(f"{sid} 深度单位应为 0.1 mm")
    images, offsets = [], []
    for side in ("left", "right"):
        path = folder / f"ir_{side}_{sid}"
        lines = path.with_suffix(".txt").read_text(encoding="utf-8").splitlines()
        offsets.append(np.fromstring(next(s[4:] for s in lines if s.startswith("T_m:")), sep=" "))
        image = cv2.imread(str(path.with_suffix(".png")), cv2.IMREAD_UNCHANGED)
        if image is None or image.shape != size[::-1] or image.dtype != np.uint8:
            raise ValueError(f"{sid} 左右输入应为 8 位灰度")
        images.append(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR))
    baseline = np.linalg.norm(offsets[0] - offsets[1]) * 1000.
    k = [[meta["fx"], 0., meta["ppx"]], [0., meta["fy"], meta["ppy"]], [0., 0., 1.]]
    result = dict(created_at=sid, image_size=size, rectify_alpha=0., K_left=k, K_right=k,
                  D_left=[0.]*5, D_right=[0.]*5, R=np.eye(3).tolist(), T=[[-baseline], [0], [0]])
    pair = result, AppConfig(isp_enabled=False), *images, None, None
    return SimpleNamespace(imaging_pair=lambda _: pair)


def score(raw, z):
    valid = np.isfinite(z) & (z > 0)
    present = (raw != 0) & (raw != 65535)
    near = (raw >= 700) & (raw <= 5000)
    both = near & valid
    error = np.abs(z[both].astype(float)*1000 - raw[both]*.1)
    total = int(near.sum())
    if not total:
        raise ValueError("没有 70–500 mm 范围内的参考像素")
    return dict(reference=total, coverage=error.size/total, within_5mm=int((error <= 5).sum())/total,
                p95_mm=float(np.percentile(error, 95)) if error.size else None,
                mae_mm=float(np.mean(error)) if error.size else None,
                rmse_mm=float(np.sqrt(np.mean(error**2))) if error.size else None,
                over_10mm=int((error > 10).sum()),
                same_z16=int((np.floor(z[both].astype(float)*10000 + .5) == raw[both]).sum())/total,
                valid_iou=int((present & valid).sum())/int((present | valid).sum()),
                extra=int((valid & ~present).sum()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=IR_ROOT)
    args = parser.parse_args()
    paths = sorted(args.data.glob("*/capture.json"))
    if not paths:
        parser.error(f"找不到 capture.json，检查数据目录 {args.data}")
    modes = ("stereo", "census5")
    imaging = Imaging()
    refs, outputs = [], {name: [] for name in modes}
    try:
        for path in paths:
            sid = path.parent.name
            session = inputs(path.parent)
            for name in modes:
                data, _ = imaging.frame(session, matcher=name, width=640)
                z = np.frombuffer(data, "<f4", 640*360*3).reshape(360, 640, 3)[:, :, 2]
                outputs[name].append(z.copy())
            raw = cv2.imread(str(path.parent / f"depth_{sid}.png"), cv2.IMREAD_UNCHANGED)
            if raw is None or raw.shape != (360, 640) or raw.dtype != np.uint16:
                raise ValueError(f"{sid} 原生深度应为 640×360 Z16")
            refs.append(raw)
            for name in modes:
                print(json.dumps(dict(sample=sid, matcher=name, **score(raw, outputs[name][-1]))), flush=True)
    finally:
        imaging.close()
    raw = np.stack(refs)
    for name in modes:
        print(json.dumps(dict(sample="TOTAL", matcher=name, **score(raw, np.stack(outputs[name])))))


if __name__ == "__main__":
    main()
