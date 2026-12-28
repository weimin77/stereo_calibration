"""在主机上导出 640 宽双目输入并离线评测 Pico 的视差文件。

    .venv/bin/python tools/evaluate_pico.py --prepare
    .venv/bin/python tools/evaluate_pico.py --mode joint --sample s0001
    .venv/bin/python tools/evaluate_pico.py --mode compact --dataset ir --prepare
    .venv/bin/python tools/evaluate_pico.py --mode compact --score-only
    .venv/bin/python tools/evaluate_pico.py --mode compact --sample s0001 --file result.f32

更换标定后请重新执行 --prepare 并重跑匹配。--score-only 使用上次的视差。
输出为逐样本 JSON 行和汇总行，运行时间只统计计算过程，各比例为 0–1。
棋盘覆盖率以全部相邻边为分母，IR 覆盖率和 5 mm 内比例以 D405 同步深度
在 70–500 mm 内的参考像素为分母。参考深度本身存在测量误差。
所有模式都不会连接相机或开发板。
"""

import argparse
import ctypes as ct
import json
import os
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.calibration import prepare_stereo_vision
from app.checkerboard import detect_in_image
from app.config import data_root
from app.imaging import _library
from app.matcher_params import ACCURACY
from app.precision_calibration import refine_calibration
from app.samples import SampleStore
from tools.evaluate_spacing import lengths_mm, metrics, reference_camera

IR_ROOT = ROOT.parent / "stereo_vision/workspace/d405_oven3_6scenes/data_oven3"
CACHE = ROOT / "build/speed/calib"
SIZE = (640, 360)


def save(path, image):
    if not cv2.imwrite(str(path), image):
        raise OSError(f"无法写入 {path}")


def prepare_board(root, cache):
    raw = json.loads((root / "results/calibration_latest.json").read_text(encoding="utf-8"))
    store = SampleStore(root)
    result, report = refine_calibration(raw, store)
    w, h = result["image_size"]
    if w < 1280 or h < 720 or w * 9 != h * 16:
        raise ValueError("需要至少 1280×720 的 16:9 标定")
    text, swapped = prepare_stereo_vision(result, allow_swap=True)
    sides = ("right", "left") if swapped else ("left", "right")
    camera = reference_camera(result, sides[0])
    calib = cache / "stereo.json"
    calib.write_text(text, encoding="utf-8")
    lib = _library()
    error = ct.create_string_buffer(512)
    handle = lib.imaging_open_profile(
        os.fsencode(calib), os.fsencode(ACCURACY), w, h, *SIZE, result["rectify_alpha"], error)
    if not handle:
        raise ValueError(error.value.decode(errors="replace"))
    board = result["board"]
    coarse = [np.empty((360, 640, 3), np.uint8) for _ in sides]
    dense = [np.empty((720, 1280, 3), np.uint8) for _ in sides]
    geo = (ct.c_double * 5)()
    corners = {}
    try:
        for sid in result["samples_used"]:
            sample = store.get(sid)
            if not sample:
                raise ValueError(f"缺少标定样本 {sid}")
            images = [store.load_image(sample, side) for side in sides]
            if any(im.shape != (h, w, 3) for im in images):
                raise ValueError(f"标定尺寸不匹配 {sid}")
            det = detect_in_image(images[0], board["cols"], board["rows"])
            if not det.ok:
                raise ValueError(f"无法复现棋盘角点 {sid}")
            corners[sid] = det.corners.tolist()
            # 第一个 ABI 只读出原生校正的 BGR 对，关闭 ISP，不做任何模型推理。
            if not lib.imaging_rectify_ffs(handle, *images, False, *coarse, error):
                raise ValueError(error.value.decode(errors="replace"))
            if not lib.imaging_rectify_precision(handle, *images, 1280, 720, *dense, geo, error):
                raise ValueError(error.value.decode(errors="replace"))
            for side, lo, hi in zip(("L", "R"), coarse, dense):
                # 参考分支与 sv::image_to_gray 保持相同的整数亮度系数。
                b, g, r = cv2.split(lo.astype(np.uint16))
                gray = ((29*b + 150*g + 77*r + 128) >> 8).astype(np.uint8)
                save(cache / f"{sid}-{side}.png", gray)
                save(cache / f"{sid}-hi{side}.png", cv2.cvtColor(hi, cv2.COLOR_BGR2GRAY))
            if len(corners) == 1:
                print(f"{sid} fB={geo[4]:.12f} geometry={list(geo)} refined={report['used']}", file=sys.stderr)
    finally:
        lib.imaging_close(handle)
    return {"geometry": list(geo), "camera": [m.tolist() for m in camera], "board": board,
            "corners": corners, "samples": list(corners), "fb": geo[4], "refined": report["used"]}


def prepare_ir(root, cache):
    # 由两路 IR 到同一彩色相机的平移向量之差求基线。
    samples, fb = [], None
    for capture in sorted(root.glob("*/capture.json")):
        folder, sid = capture.parent, capture.parent.name
        streams = json.loads(capture.read_text(encoding="utf-8"))["streams"]
        if not np.isclose(streams["depth"]["depth_scale_m"], .0001):
            raise ValueError("IR 评测要求 0.1 mm 深度单位")
        offsets = []
        for side, label in (("left", "L"), ("right", "R")):
            src = folder / f"ir_{side}_{sid}"
            lines = src.with_suffix(".txt").read_text(encoding="utf-8").splitlines()
            offsets.append(np.fromstring(next(s[4:] for s in lines if s.startswith("T_m:")), sep=" "))
            im = cv2.imread(str(src.with_suffix(".png")), cv2.IMREAD_UNCHANGED)
            if im is None or im.shape != SIZE[::-1] or im.dtype != np.uint8:
                raise ValueError(f"IR 输入不符合要求 {sid}")
            save(cache / f"{sid}-{label}.png", im)
        current = streams["ir_left"]["fx"] * np.linalg.norm(offsets[0] - offsets[1])
        if not current > 0 or (fb and not np.isclose(fb, current)):
            raise ValueError(f"IR 基线或焦距不一致 {sid}")
        fb = current
        depth = cv2.imread(str(folder / f"depth_{sid}.png"), cv2.IMREAD_UNCHANGED)
        if depth is None or depth.shape != SIZE[::-1] or depth.dtype != np.uint16:
            raise ValueError(f"深度参考不符合要求 {sid}")
        save(cache / f"{sid}-depth.png", depth)
        samples.append(sid)
    if not samples:
        raise ValueError(f"未找到 IR 样本 {root}")
    return {"samples": samples, "fb": fb}


def run(args, sid, fb, output):
    files = [args.cache / f"{sid}-{suffix}.png" for suffix in ("L", "R", "hiL", "hiR")]
    dense = args.dataset == "board" and args.mode == "joint"
    cmd = [args.exe, args.mode, *files[:2], str(args.count), str(fb), str(args.runs), output]
    if dense:
        cmd.extend(files[2:])
    records = subprocess.check_output(cmd, text=True).splitlines()
    if len(records) != args.runs:
        raise ValueError(f"运行次数不匹配 {sid}")
    return [json.loads(row) for row in records]


def measure(path, meta, sid, cache):
    if path.stat().st_size != SIZE[0] * SIZE[1] * 4:
        raise ValueError(f"视差应为 640×360 float32 {path}")
    d = np.fromfile(path, dtype="<f4").reshape(SIZE[::-1])
    valid = (d > 0) & np.isfinite(d) & (d <= np.arange(SIZE[0]))
    z = np.divide(meta["fb"], d, out=np.zeros_like(d), where=valid)
    if "board" in meta:
        fx, fy, cx, cy, _ = meta["geometry"]
        y, x = np.indices(z.shape, dtype=np.float32)
        xyz = np.dstack(((x-cx)*z/fx, (y-cy)*z/fy, z))
        board = meta["board"]
        return lengths_mm(xyz, np.asarray(meta["corners"][sid]), tuple(map(np.asarray, meta["camera"])),
                          board["rows"], board["cols"])
    # 与原评测相同，分母包括 70–500 mm 内全部参考像素，漏测保留为 NaN。
    raw = cv2.imread(str(cache / f"{sid}-depth.png"), cv2.IMREAD_UNCHANGED)
    near = (raw >= 700) & (raw <= 5000)
    return np.where(valid[near], z[near].astype(float)*1000 - raw[near]*.1, np.nan)


def report(values, meta, runs):
    if "board" in meta:
        keys = ("total", "valid", "coverage", "median_mm", "median_abs_mm", "p95_abs_mm",
                "over_0.5_mm", "over_0.5_rate")
        result = dict(zip(keys, metrics(values, meta["board"]["square_size_mm"])))
    else:
        errors = np.abs(values[np.isfinite(values)])
        result = {"total": values.size, "valid": errors.size, "coverage": errors.size / values.size,
                  "within_5mm": np.count_nonzero(errors <= 5) / values.size}
        if errors.size:
            result.update(median_abs_mm=np.median(errors), p95_abs_mm=np.percentile(errors, 95),
                          mae_mm=errors.mean(), rmse_mm=np.sqrt(np.mean(errors**2)))
    if runs:
        times = [r["compute_ms"] for r in runs]
        result.update(median_compute_ms=np.median(times), p95_compute_ms=np.percentile(times, 95),
                      max_rss_kib=max(r["rss_kib"] for r in runs))
        for key in ("stereo_ms", "sgbm_ms", "other_ms"):
            result[f"median_{key}"] = np.median([r[key] for r in runs])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("board", "ir"), default="board")
    parser.add_argument("--data", type=Path, help="工作台数据目录或 IR 场景根目录")
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--prepare", action="store_true", help="重新导出输入和元数据")
    parser.add_argument("--mode", choices=("joint", "compact"))
    parser.add_argument("--exe", type=Path, default=ROOT / "build/speed/pico/pico_stereo")
    parser.add_argument("--count", type=int, choices=range(16, 257, 16))
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--sample", action="append")
    parser.add_argument("--score-only", action="store_true", help="读取已缓存的视差")
    parser.add_argument("--file", type=Path, help="读取指定 .f32 文件，配合单个 --sample")
    args = parser.parse_args()
    if args.runs < 1 or (args.file and len(args.sample or []) != 1):
        parser.error("--runs 必须为正数，--file 需要一个 --sample")
    if not args.mode and not args.prepare:
        parser.error("请选择 --mode 或使用 --prepare 导出图像")
    args.cache.mkdir(parents=True, exist_ok=True)
    manifest = args.cache / f"{args.dataset}.json"
    if args.prepare:
        if args.dataset == "board":
            meta = prepare_board(args.data or data_root(), args.cache)
        else:
            meta = prepare_ir(args.data or IR_ROOT, args.cache)
        manifest.write_text(json.dumps(meta), encoding="utf-8")
        print(f"{manifest}  samples={len(meta['samples'])}  fB={meta['fb']:.12f}", file=sys.stderr)
    elif not manifest.is_file():
        parser.error(f"未找到 {manifest}，请先用 --prepare 导出")
    else:
        meta = json.loads(manifest.read_text(encoding="utf-8"))
    if not args.mode:
        return
    args.count = args.count or (160 if args.dataset == "board" else 64)
    selected = args.sample or meta["samples"]
    if not set(selected) <= set(meta["samples"]):
        parser.error("指定样本不存在")
    rows, timings = [], []
    info = {"dataset": args.dataset, "mode": args.mode, "count": args.count}
    for sid in selected:
        path = args.file or args.cache / f"{sid}-{args.mode}-{args.count}.f32"
        runs = [] if args.score_only or args.file else run(args, sid, meta["fb"], path)
        values = measure(path, meta, sid, args.cache)
        print(json.dumps({**info, "sample": sid, **report(values, meta, runs)}), flush=True)
        rows.append(values)
        timings.extend(runs)
    print(json.dumps({**info, "sample": "TOTAL", **report(np.concatenate(rows), meta, timings)}))


if __name__ == "__main__":
    main()
