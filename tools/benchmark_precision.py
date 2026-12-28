"""离线计时多尺度精度档，输出 JSON。仅使用当前标定的原始样本。

    .venv/bin/python tools/benchmark_precision.py --samples 0 --runs 1 > before.json
    .venv/bin/python tools/benchmark_precision.py --samples 0 --runs 1 --compare before.json

首次校正和预热单独计时。frame 包含读取 PNG 和打包，compute 对应网页计算耗时。
Stereo 与 SGBM 并行，阶段耗时不可相加。样本不使用时域融合，不计网络和绘制。
"""

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import imaging, precision_stereo
from app.config import data_root
from app.session import CalibrationSession


def timed(function, durations):
    def call(*args, **kwargs):
        start = perf_counter()
        result = function(*args, **kwargs)
        durations.append((perf_counter() - start) * 1000)
        return result

    return call


def benchmark(session, engine, ids, width, runs):
    def frame(sid):
        return engine.frame(session, sample_id=sid, matcher="stereo_precision", width=width)

    times = defaultdict(list)
    hashes = {}
    start = perf_counter()
    _, headers = frame(ids[0])
    warmup_ms = (perf_counter() - start) * 1000
    size = [int(headers["X-Width"]), int(headers["X-Height"])]
    split = size[0] * size[1] * 12
    stages = [
        (session, "imaging_pair"), (engine._lib, "imaging_rectify_precision"),
        (engine, "_reference_disparity"), (precision_stereo, "_bidirectional"),
        (precision_stereo, "_surface"), (precision_stereo, "_photometric"),
        (precision_stereo, "_confidence"), (precision_stereo, "_remove_islands"),
        (engine._lib, "imaging_reproject_disparity"), (imaging, "enhance"),
    ]
    with ExitStack() as stack:
        for obj, name in stages:
            fn = getattr(obj, name, None)
            if fn is not None:
                stack.enter_context(patch.object(obj, name, timed(fn, times[name])))
        measure = timed(frame, times["frame"])
        for _ in range(runs):
            for sid in ids:
                data, h = measure(sid)
                times["compute"].append(float(h["X-Compute-Ms"]))
                raw = memoryview(data)
                digest = {"xyz": hashlib.sha256(raw[:split]).hexdigest(),
                          "rgb": hashlib.sha256(raw[split:]).hexdigest()}
                if hashes.setdefault(sid, digest) != digest:
                    raise SystemExit(f"同一样本重复计算结果不一致 {sid}")

    return {
        "output_size": size, "runs": runs, "frames": runs * len(ids),
        "geometry_refined": headers.get("X-Geometry-Refined"), "warmup_ms": round(warmup_ms, 2),
        "timings_ms": {name: {"median": round(float(np.median(ms)), 2),
                              "p95": round(float(np.percentile(ms, 95)), 2)}
                       for name, ms in times.items() if ms},
        "sha256": hashes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=data_root())
    parser.add_argument("--width", type=int, choices=(320, 640), default=640)
    parser.add_argument("--samples", type=int, default=3, help="均匀选取的样本数，0 表示全部")
    parser.add_argument("--runs", type=int, default=3, help="每个样本重复次数")
    parser.add_argument("--compare", type=Path, help="对照之前的 JSON，XYZ 或 RGB 不同时返回非零退出码")
    args = parser.parse_args()
    if args.runs < 1 or args.samples < 0:
        parser.error("重复次数须为正数，样本数须为非负数")
    if not (args.data / "results/calibration_latest.json").is_file():
        parser.error("未找到标定结果")
    session = CalibrationSession(root=args.data)
    engine = imaging.Imaging()
    try:
        status = session.get_calibration()
        if status["stale"] or not status["result"] or not status["result"]["samples_used"]:
            parser.error("缺少有效标定或原始样本")
        ids = status["result"]["samples_used"]
        if 0 < args.samples < len(ids):
            ids = [ids[i] for i in np.linspace(0, len(ids) - 1, args.samples, dtype=int)]
        result = benchmark(session, engine, ids, args.width, args.runs)
    finally:
        engine.close()
        session.shutdown()
    if args.compare:
        old = json.loads(args.compare.read_text(encoding="utf-8"))
        if old["output_size"] != result["output_size"] or old["sha256"].keys() != result["sha256"].keys():
            parser.error("前后输出尺寸或样本集合不同")
        result["changed"] = [sid for sid in ids if old["sha256"][sid] != result["sha256"][sid]]
    print(json.dumps(result, indent=2))
    return int(bool(result.get("changed")))


if __name__ == "__main__":
    raise SystemExit(main())
