"""六组固定视角的双目对照，两个匹配器共用输入，在预测完成后读取深度参考。"""

import csv
import json
import platform
from datetime import date
from time import perf_counter

import cv2
import numpy as np

from app.imaging import Imaging
from app.matcher_params import SCHEMAS
from tools.evaluate_census import inputs, score

SCENES = {
    "01_bare_tray_enamel": "黑色烤漆托盘",
    "02_a4_paper": "A4 白纸与胶带",
    "03_foil_smooth": "平滑锡纸",
    "04_baking_paper_smooth": "平滑烘焙纸",
    "05_foil_crumpled": "褶皱锡纸",
    "06_baking_paper_crumpled": "褶皱烘焙纸",
}
MODES = ("stereo", "census5")


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def describe(raw, z):
    info = score(raw, z)
    near = (raw >= 700) & (raw <= 5000)
    present = (raw > 0) & (raw < 65535)
    valid = (z > 0) & np.isfinite(z)
    both = near & valid
    delta = z.astype(float) * 1000 - raw * 0.1
    err = np.abs(delta[both])
    full = delta[present & valid]
    ref = raw[present] * 0.1
    # Same order statistic as percentile() in the original eval_oven3.cpp.
    p05, p50, p95 = np.percentile(ref, [5, 50, 95], method="inverted_cdf")
    median, q95, q99 = np.percentile(err, [50, 95, 99], method="inverted_cdf")
    return dict(
        pixels=raw.size,
        ref_valid=int(present.sum()),
        ref_invalid=int((~present).sum()),
        ref_near=info["reference"],
        ref_far=int(((raw > 5000) & present).sum()),
        ref_min_mm=float(ref.min()),
        ref_p05_mm=float(p05),
        ref_p50_mm=float(p50),
        ref_p95_mm=float(p95),
        pred_valid_on_ref_valid=full.size,
        pred_valid_on_ref_invalid=info["extra"],
        coverage_ref_valid=100 * full.size / ref.size,
        coverage_near=100 * info["coverage"],
        near_pred_valid=err.size,
        near_missing=info["reference"] - err.size,
        near_mae=info["mae_mm"],
        near_rmse=info["rmse_mm"],
        near_bias=float(delta[both].mean()),
        near_median=float(median),
        near_p95=float(q95),
        near_p99=float(q99),
        near_max_err=float(err.max()),
        within5_of_near_ref=100 * info["within_5mm"],
        **{f"near_within{k}": int((err <= k).sum()) for k in (2, 5, 10)},
        **{f"near_over{k}": int((err > k).sum()) for k in (10, 20, 50, 100)},
        all_mae=float(np.abs(full).mean()),
        all_rmse=float(np.sqrt(np.mean(full**2))),
        false_near=int(((raw > 5000) & present & valid & (z <= 0.5)).sum()),
        valid_iou_pct=100 * info["valid_iou"],
        same_z16_pct=100 * info["same_z16"],
    )


def compare(raw, old, new):
    near = (raw >= 700) & (raw <= 5000)
    a, b = near & (old > 0), near & (new > 0)
    common = a & b
    da, db = [np.abs(z.astype(float) * 1000 - raw * 0.1) for z in (old, new)]
    first, second = a & (da <= 5), b & (db <= 5)
    large = a & (da > 100)
    return {
        "common": int(common.sum()),
        "stereo_mae": float(da[common].mean()),
        "census5_mae": float(db[common].mean()),
        "added": int((b & ~a).sum()),
        "dropped": int((a & ~b).sum()),
        "gained5": int((second & ~first).sum()),
        "lost5": int((first & ~second).sum()),
        "old_over100_dropped": int((large & ~b).sum()),
        "old_over100_hit5": int((large & second).sum()),
        "old_over100_still_over100": int((large & b & (db > 100)).sum()),
    }


def trial(imaging, session, mode):
    start = perf_counter()
    buf, headers = imaging.frame(session, matcher=mode, width=640)
    elapsed = (perf_counter() - start) * 1000
    if headers["X-Matcher"] != mode or headers["X-Match-ISP"] != "off" or headers["X-Temporal"] != "off":
        raise RuntimeError("匹配器或预处理设置与评测方案不符")
    z = np.frombuffer(buf, "<f4", 640 * 360 * 3).reshape(360, 640, 3)[:, :, 2].copy()
    if not np.isfinite(z).all() or np.any(z < 0):
        raise ValueError("工作台返回了非法深度值")
    return z, elapsed


def run(data, out, runs=5):
    out.mkdir(exist_ok=True, parents=True)
    depths = out / "depth_out"
    depths.mkdir(exist_ok=True)
    baseline = data.parent / "eval/depth_out"
    # The text extrinsics in individual captures have fewer digits than stereo.yml.
    # Match the original float-to-mm rounding even for values right on a half mm.
    calib = data.parents[2] / "test_package/resources/D405/stereo.yml"
    fs = cv2.FileStorage(str(calib), cv2.FILE_STORAGE_READ)
    try:
        k = fs.getNode("M1").mat()
        baseline_mm = float(np.linalg.norm(fs.getNode("T").mat()) * 1000)
    finally:
        fs.release()
    engines = [Imaging(), Imaging()]
    names = list(SCENES)
    all_raw, all_z, records = [], [[], []], []
    try:
        for tag in names:
            folder = data / tag
            session = inputs(folder)
            result = session.imaging_pair(None)[0]
            np.testing.assert_allclose(k, result["K_left"], atol=1e-8, rtol=0)
            np.testing.assert_allclose(-result["T"][0][0], baseline_mm, atol=1e-5, rtol=0)
            result["T"] = [[-baseline_mm], [0], [0]]
            # Each matcher has its own warm rectification cache. Alternate measured runs.
            results = [trial(e, session, m)[0] for e, m in zip(engines, MODES)]
            times = [[], []]
            for i in range(runs):
                for j in (0, 1) if i % 2 == 0 else (1, 0):
                    z, ms = trial(engines[j], session, MODES[j])
                    np.testing.assert_array_equal(z, results[j], err_msg=f"{tag} {MODES[j]}")
                    times[j].append(ms)
            raw = cv2.imread(str(folder / f"depth_{tag}.png"), cv2.IMREAD_UNCHANGED)
            if raw is None or raw.dtype != np.uint16 or raw.shape != (360, 640):
                raise ValueError(f"无效的 Z16 参考图 {tag}")
            original = cv2.imread(str(baseline / f"{tag}_depth.png"), cv2.IMREAD_UNCHANGED)
            mm = np.floor(results[0].astype(float) * 1000 + 0.5).astype(np.uint16)
            np.testing.assert_array_equal(mm, original, err_msg=f"原报告的整毫米结果不一致 {tag}")
            np.savez_compressed(depths / f"{tag}.npz", stereo=results[0], census5=results[1], reference_z16=raw)
            z16 = np.floor(results[1].astype(float) * 10000 + 0.5).astype(np.uint16)
            if not cv2.imwrite(str(depths / f"{tag}_census5_z16.png"), z16):
                raise OSError(f"写入深度失败 {tag}")
            rec = {"scene": tag, "name": SCENES[tag], "common": compare(raw, *results)}
            for j, key in enumerate(MODES):
                rec[key] = dict(**describe(raw, results[j]), frame_ms=float(np.median(times[j])), runs_ms=times[j])
                all_z[j].append(results[j])
            records.append(rec)
            all_raw.append(raw)
            print(tag, "median ms", *[round(rec[k]["frame_ms"], 1) for k in MODES], flush=True)
    finally:
        for engine in engines:
            engine.close()
    raw = np.stack(all_raw)
    arrays = [np.stack(arr) for arr in all_z]
    total = {"scene": "TOTAL", "name": "全部像素合并", "common": compare(raw, *arrays)}
    for key, z in zip(MODES, arrays):
        times = [ms for r in records for ms in r[key]["runs_ms"]]
        total[key] = dict(**describe(raw, z), frame_ms=float(np.median(times)))
    result = {
        "date": str(date.today()),
        "host": platform.machine(),
        "runs": runs,
        "width": 640,
        "height": 360,
        "baseline_mm": baseline_mm,
        "intrinsics": k.tolist(),
        "settings": {m: SCHEMAS[m]["defaults"] for m in MODES},
        "scenes": records,
        "pooled": total,
    }
    dump(out / "metrics.json", result)
    with (out / "metrics.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, ["scene", "name", "matcher", *total["stereo"]], extrasaction="ignore")
        writer.writeheader()
        for r in [*records, total]:
            for m in MODES:
                writer.writerow(dict(scene=r["scene"], name=r["name"], matcher=m, **r[m]))
    return result
