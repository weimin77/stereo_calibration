"""单目与双目标定、立体校正、误差评估与参数导出。"""

from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np

from .checkerboard import (
    TRANSFORMS,
    apply_transform,
    detect_in_image,
    object_points,
    sampson_distance,
    transform_indices,
)
from .config import AppConfig

CALIB_CRITERIA = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 100, 1e-6)
MIN_SAMPLES = 3
RECOMMENDED_SAMPLES = 10


class CalibrationError(Exception):
    pass


# ---------------------------------------------------------------------------
# 角点顺序对齐
# ---------------------------------------------------------------------------

def align_corner_order(left_list: list[np.ndarray], right_list: list[np.ndarray],
                       cols: int, rows: int) -> tuple[list[np.ndarray], dict]:
    """统一每对样本的右图角点顺序。

    棋盘格具有 180° 对称性，左右相机检测出的起始角点可能相差 180°。
    利用跨样本的基础矩阵迭代：先用多数样本拟合 F，再为每对样本在 4 种
    网格对称变换中选择 Sampson 距离最小的对应关系。整体统一变换等价于
    重新定义棋盘格坐标系，不影响标定结果；只有个别样本顺序不一致时才会被纠正。
    """
    n = len(left_list)
    n_pts = cols * rows
    info = {
        "method": "identity",
        "transforms": ["identity"] * n,
        "median_sampson_px": [0.0] * n,
        "iterations": 0,
    }
    if n_pts < 8:
        info["method"] = "identity-small-board"
        return [r.copy() for r in right_list], info

    idx = {name: transform_indices(cols, rows, name) for name in TRANSFORMS}
    current = ["identity"] * n
    meds = [0.0] * n
    F = None
    for it in range(4):
        pts1 = np.concatenate(left_list, axis=0).astype(np.float64)
        pts2 = np.concatenate(
            [right_list[k][idx[current[k]]] for k in range(n)], axis=0
        ).astype(np.float64)
        F, _mask = cv2.findFundamentalMat(pts1, pts2, cv2.FM_RANSAC, 2.0, 0.999, maxIters=5000)
        if F is None or F.shape != (3, 3):
            F = None
            break
        new_names: list[str] = []
        new_meds: list[float] = []
        for k in range(n):
            p1 = left_list[k].astype(np.float64)
            best_name = current[k]
            best_med = float("inf")
            for name in TRANSFORMS:
                d = sampson_distance(F, p1, right_list[k][idx[name]].astype(np.float64))
                med = float(np.median(d))
                if med < best_med - 1e-6:
                    best_med = med
                    best_name = name
            new_names.append(best_name)
            new_meds.append(best_med)
        info["iterations"] = it + 1
        changed = new_names != current
        current, meds = new_names, new_meds
        if not changed:
            break

    aligned = [right_list[k][idx[current[k]]].copy() for k in range(n)]
    info["transforms"] = current
    info["median_sampson_px"] = [round(m, 4) for m in meds]
    info["method"] = "fundamental-iterative" if F is not None else "identity"
    return aligned, info


# ---------------------------------------------------------------------------
# 标定主流程
# ---------------------------------------------------------------------------

def _view_rms(objp: np.ndarray, imgp: np.ndarray, K: np.ndarray, D: np.ndarray,
              rvec: np.ndarray, tvec: np.ndarray) -> float:
    proj, _ = cv2.projectPoints(objp, rvec, tvec, K, D)
    err = proj.reshape(-1, 2) - imgp.reshape(-1, 2)
    return float(np.sqrt(np.mean(np.sum(err ** 2, axis=1))))


def _pnp_view_rms(objp: np.ndarray, imgp: np.ndarray, K: np.ndarray, D: np.ndarray) -> float:
    try:
        ok, rvec, tvec = cv2.solvePnP(objp, imgp.reshape(-1, 1, 2), K, D,
                                      flags=cv2.SOLVEPNP_ITERATIVE)
        if ok:
            return _view_rms(objp, imgp, K, D, rvec, tvec)
    except cv2.error:
        pass
    return float("nan")


def _pose_statistics(rvecs: list[np.ndarray], tvecs: list[np.ndarray]) -> dict:
    r = np.array([np.asarray(v, float).ravel() for v in rvecs]) if rvecs else np.zeros((0, 3))
    t = np.array([np.asarray(v, float).ravel() for v in tvecs]) if tvecs else np.zeros((0, 3))
    deg = np.degrees(r)
    tz = t[:, 2]
    depth_ratio = float((tz.max() - tz.min()) / max(abs(tz.mean()), 1e-9)) if len(tz) > 1 else 0.0
    return {
        "rot_range_deg": [round(float(np.ptp(deg[:, i])), 2) for i in range(3)],
        "trans_range_mm": [round(float(np.ptp(t[:, i])), 2) for i in range(3)],
        "depth_ratio": round(depth_ratio, 4),
    }


def _corner_coverage(corner_sets: list[np.ndarray], image_size: tuple[int, int],
                     gx: int = 5, gy: int = 4) -> float:
    w, h = image_size
    occupied = np.zeros((gy, gx), dtype=bool)
    for pts in corner_sets:
        cx = np.clip((pts[:, 0] / max(w - 1, 1) * gx).astype(int), 0, gx - 1)
        cy = np.clip((pts[:, 1] / max(h - 1, 1) * gy).astype(int), 0, gy - 1)
        occupied[cy, cx] = True
    return float(occupied.mean())


def _rectified_epipolar(
    left_corners: list[np.ndarray], right_corners: list[np.ndarray],
    K1: np.ndarray, D1: np.ndarray, K2: np.ndarray, D2: np.ndarray,
    R1: np.ndarray, R2: np.ndarray, P1: np.ndarray, P2: np.ndarray,
) -> dict:
    dys: list[np.ndarray] = []
    disps: list[np.ndarray] = []
    for lc, rc in zip(left_corners, right_corners):
        ul = cv2.undistortPoints(lc.reshape(-1, 1, 2).astype(np.float32), K1, D1, R=R1, P=P1).reshape(-1, 2)
        ur = cv2.undistortPoints(rc.reshape(-1, 1, 2).astype(np.float32), K2, D2, R=R2, P=P2).reshape(-1, 2)
        dy = np.abs(ul[:, 1] - ur[:, 1])
        dys.append(dy)
        disps.append(ul[:, 0] - ur[:, 0])
    dy_all = np.concatenate(dys) if dys else np.array([0.0])
    disp_all = np.concatenate(disps) if disps else np.array([0.0])
    return {
        "after_mean_px": round(float(np.mean(dy_all)), 4),
        "after_median_px": round(float(np.median(dy_all)), 4),
        "after_max_px": round(float(np.max(dy_all)), 4),
        "mean_disparity_px": round(float(np.mean(disp_all)), 3),
    }


def calibrate_stereo(
    samples: list[dict],
    store,
    cfg: AppConfig,
    fix_intrinsics: bool | None = None,
    alpha: float | None = None,
    use_k3: bool | None = None,
    progress_cb=None,
) -> dict:
    """对样本执行单目 + 双目标定，返回可直接 JSON 序列化的结果字典。"""
    cols, rows = cfg.board_cols, cfg.board_rows
    square = float(cfg.square_size_mm)
    if fix_intrinsics is None:
        fix_intrinsics = bool(cfg.fix_intrinsics)
    if alpha is None:
        alpha = float(cfg.rectify_alpha)
    if use_k3 is None:
        use_k3 = bool(cfg.use_k3)
    alpha = float(np.clip(alpha, 0.0, 1.0))
    if not samples:
        raise CalibrationError("没有可用样本，请先采集图像")

    def report(stage: str, current: int, total: int) -> None:
        if progress_cb:
            try:
                progress_cb(stage, current, total)
            except Exception:
                pass

    report("检测棋盘格角点", 0, len(samples))

    skipped: list[dict] = []
    used_samples: list[dict] = []
    left_corners: list[np.ndarray] = []
    right_corners: list[np.ndarray] = []
    det_methods: list[tuple[str, str]] = []
    image_size: tuple[int, int] | None = None

    for i, sample in enumerate(samples):
        sid = sample.get("id", f"#{i + 1}")
        report("检测棋盘格角点", i, len(samples))
        s_cols, s_rows = sample.get("board_cols"), sample.get("board_rows")
        if s_cols is not None and s_rows is not None and (
                int(s_cols) != cols or int(s_rows) != rows):
            skipped.append({
                "sample_id": sid,
                "reason": f"采集时的棋盘格配置（{int(s_cols)}×{int(s_rows)}）与当前配置（{cols}×{rows}）不一致",
            })
            continue
        try:
            img_l = store.load_image(sample, "left")
            img_r = store.load_image(sample, "right")
        except Exception as exc:
            skipped.append({"sample_id": sid, "reason": f"图像读取失败: {exc}"})
            continue
        hl, wl = img_l.shape[:2]
        hr, wr = img_r.shape[:2]
        if (wl, hl) != (wr, hr):
            skipped.append({"sample_id": sid, "reason": f"左右图像分辨率不一致 ({wl}x{hl} vs {wr}x{hr})"})
            continue
        if image_size is None:
            image_size = (wl, hl)
        elif (wl, hl) != image_size:
            skipped.append({
                "sample_id": sid,
                "reason": f"分辨率 {wl}x{hl} 与首对有效样本 {image_size[0]}x{image_size[1]} 不一致",
            })
            continue

        det_l = detect_in_image(img_l, cols, rows)
        det_r = detect_in_image(img_r, cols, rows)
        if not det_l.ok and not det_r.ok:
            skipped.append({"sample_id": sid, "reason": f"左右均未检测到棋盘格（当前配置 {cols}x{rows}）"})
            continue
        if not det_l.ok:
            skipped.append({"sample_id": sid, "reason": f"左侧未检测到棋盘格（当前配置 {cols}x{rows}）"})
            continue
        if not det_r.ok:
            skipped.append({"sample_id": sid, "reason": f"右侧未检测到棋盘格（当前配置 {cols}x{rows}）"})
            continue
        assert det_l.corners is not None and det_r.corners is not None
        used_samples.append(sample)
        left_corners.append(det_l.corners.astype(np.float32))
        right_corners.append(det_r.corners.astype(np.float32))
        det_methods.append((det_l.method, det_r.method))

    n = len(used_samples)
    if n < MIN_SAMPLES:
        raise CalibrationError(
            f"有效样本仅 {n} 对（共 {len(samples)} 对），至少需要 {MIN_SAMPLES} 对，建议采集 {RECOMMENDED_SAMPLES}~15 对"
        )
    assert image_size is not None

    report("对齐左右角点顺序", 0, 1)
    aligned_right, align_info = align_corner_order(left_corners, right_corners, cols, rows)

    objp = object_points(cols, rows, square)
    obj_pts = [objp] * n

    report("单目标定", 0, 2)
    mono_flags = 0 if use_k3 else cv2.CALIB_FIX_K3
    try:
        rms_l, K_l, D_l, rvecs_l, tvecs_l = cv2.calibrateCamera(
            obj_pts, left_corners, image_size, None, None, flags=mono_flags, criteria=CALIB_CRITERIA
        )
        report("单目标定", 1, 2)
        rms_r, K_r, D_r, rvecs_r, tvecs_r = cv2.calibrateCamera(
            obj_pts, right_corners, image_size, None, None, flags=mono_flags, criteria=CALIB_CRITERIA
        )
        report("单目标定", 2, 2)
    except cv2.error as exc:
        raise CalibrationError(f"单目标定失败: {exc}")

    report("双目标定", 0, 1)
    if fix_intrinsics:
        flags = cv2.CALIB_FIX_INTRINSIC
    else:
        flags = cv2.CALIB_USE_INTRINSIC_GUESS | mono_flags
    K1_in, D1_in = K_l.copy(), D_l.copy()
    K2_in, D2_in = K_r.copy(), D_r.copy()
    try:
        try:
            out = cv2.stereoCalibrate(
                obj_pts, left_corners, aligned_right,
                K1_in, D1_in, K2_in, D2_in, image_size,
                None, None, None, None, None, flags, CALIB_CRITERIA,
            )
        except TypeError:
            # 兼容不提供 perViewErrors 位置参数的旧版 OpenCV
            out = cv2.stereoCalibrate(
                obj_pts, left_corners, aligned_right,
                K1_in, D1_in, K2_in, D2_in, image_size,
                flags=flags, criteria=CALIB_CRITERIA,
            )
    except cv2.error as exc:
        raise CalibrationError(f"双目标定失败: {exc}")
    if len(out) >= 10:
        stereo_rms, K_lf, D_lf, K_rf, D_rf, R, T, E, F, per_view_errors = out[:10]
    else:
        stereo_rms, K_lf, D_lf, K_rf, D_rf, R, T, E, F = out[:9]
        per_view_errors = None

    K_l = np.asarray(K_lf, np.float64)
    D_l = np.asarray(D_lf, np.float64).reshape(1, -1)
    K_r = np.asarray(K_rf, np.float64)
    D_r = np.asarray(D_rf, np.float64).reshape(1, -1)
    R = np.asarray(R, np.float64).reshape(3, 3)
    T = np.asarray(T, np.float64).reshape(3, 1)
    E = np.asarray(E, np.float64).reshape(3, 3)
    F = np.asarray(F, np.float64).reshape(3, 3)
    report("双目标定", 1, 1)

    # 逐对误差：优先使用 stereoCalibrate 的每视角误差，否则用 PnP 重投影误差
    pve = None
    if per_view_errors is not None:
        arr = np.asarray(per_view_errors, np.float64)
        if arr.ndim == 2 and arr.shape[0] == n and arr.shape[1] == 2 and np.any(arr > 0):
            pve = arr.reshape(n, 2)
    per_view: list[dict] = []
    for k in range(n):
        if pve is not None:
            err_l, err_r = float(pve[k, 0]), float(pve[k, 1])
        else:
            err_l = _pnp_view_rms(objp, left_corners[k], K_l, D_l)
            err_r = _pnp_view_rms(objp, aligned_right[k], K_r, D_r)
            if not np.isfinite(err_l) or not np.isfinite(err_r):
                err_l = _view_rms(objp, left_corners[k], K_l, D_l, rvecs_l[k], tvecs_l[k])
                err_r = _view_rms(objp, aligned_right[k], K_r, D_r, rvecs_r[k], tvecs_r[k])
        err_st = float(np.sqrt((err_l ** 2 + err_r ** 2) / 2.0))
        per_view.append({
            "sample_id": used_samples[k]["id"],
            "rms_left": round(err_l, 4),
            "rms_right": round(err_r, 4),
            "rms_stereo": round(err_st, 4),
            "alignment": align_info["transforms"][k],
            "alignment_sampson_px": align_info["median_sampson_px"][k],
            "left_method": det_methods[k][0],
            "right_method": det_methods[k][1],
        })

    # 立体校正
    report("计算立体校正参数", 0, 1)
    try:
        R1, R2, P1, P2, Q, roi1, roi2 = cv2.stereoRectify(
            K_l, D_l, K_r, D_r, image_size, R, T,
            flags=cv2.CALIB_ZERO_DISPARITY, alpha=alpha,
        )
    except cv2.error as exc:
        raise CalibrationError(f"立体校正计算失败: {exc}")

    epipolar = _rectified_epipolar(
        left_corners, aligned_right, K_l, D_l, K_r, D_r, R1, R2, P1, P2
    )
    # 校正前：用最终 F 的 Sampson 距离衡量极线一致性
    all_l = np.concatenate(left_corners, axis=0).astype(np.float64)
    all_r = np.concatenate(aligned_right, axis=0).astype(np.float64)
    sampson = sampson_distance(F, all_l, all_r)
    epipolar["before_mean_px"] = round(float(np.mean(sampson)), 4)
    epipolar["before_median_px"] = round(float(np.median(sampson)), 4)
    report("计算立体校正参数", 1, 1)

    baseline = float(np.linalg.norm(T))
    mono_left_views = [_view_rms(objp, left_corners[k], K_l, D_l, rvecs_l[k], tvecs_l[k]) for k in range(n)]
    mono_right_views = [_view_rms(objp, right_corners[k], K_r, D_r, rvecs_r[k], tvecs_r[k]) for k in range(n)]
    # 单目逐对误差附加到 per_view 中（使用原始右图角点顺序，单目不依赖左右对应）
    for k in range(n):
        per_view[k]["mono_left_rms"] = round(mono_left_views[k], 4)
        per_view[k]["mono_right_rms"] = round(mono_right_views[k], 4)

    pose_stats = _pose_statistics(rvecs_l, tvecs_l)
    coverage = _corner_coverage(left_corners, image_size)
    pose_stats["coverage"] = round(coverage, 3)

    warnings: list[str] = []
    if n < RECOMMENDED_SAMPLES:
        warnings.append(
            f"有效样本仅 {n} 对，样本偏少，标定结果可能不稳定，建议采集 {RECOMMENDED_SAMPLES}~15 对以上不同姿态的图像"
        )
    if pose_stats["depth_ratio"] < 0.12:
        warnings.append(
            f"棋盘格距离变化偏小（深度变化约 {pose_stats['depth_ratio'] * 100:.0f}%），建议在远近距离上都采集"
        )
    max_tilt = max(pose_stats["rot_range_deg"][0], pose_stats["rot_range_deg"][1])
    if max_tilt < 8.0:
        warnings.append(f"棋盘格倾斜角度变化偏小（最大倾角变化约 {max_tilt:.1f}°），建议增加左右/上下倾斜")
    if coverage < 0.4:
        warnings.append(f"棋盘格覆盖画面区域偏少（约 {coverage * 100:.0f}%），建议覆盖画面中心与四周")
    if float(rms_l) > 1.0:
        warnings.append(f"左目重投影 RMS 偏高（{float(rms_l):.3f} px），请检查样本清晰度或删除误差大的样本")
    if float(rms_r) > 1.0:
        warnings.append(f"右目重投影 RMS 偏高（{float(rms_r):.3f} px），请检查样本清晰度或删除误差大的样本")
    if float(stereo_rms) > 1.0:
        warnings.append(f"双目重投影 RMS 偏高（{float(stereo_rms):.3f} px），建议检查角点对应关系并重采样本")
    outlier_threshold = max(1.0, 2.0 * float(np.median([v["rms_stereo"] for v in per_view])))
    outliers = [v["sample_id"] for v in per_view if v["rms_stereo"] > outlier_threshold]
    if outliers:
        warnings.append(f"样本 {', '.join(outliers)} 的双目误差明显偏大，建议删除后重新标定")
    suspicious = [
        v["sample_id"] for v in per_view
        if v["alignment_sampson_px"] > 3.0
    ]
    if suspicious:
        warnings.append(
            f"样本 {', '.join(suspicious)} 的左右角点对应关系可疑（极线距离偏大），请检查该对图像"
        )
    if T[0, 0] > 0:
        warnings.append("平移向量 T 的 X 分量为正，左右相机顺序可能与常规相反，请确认左右相机连接是否正确")
    if baseline <= 1e-6:
        warnings.append("基线长度接近 0，双目标定结果异常，请检查左右相机是否为不同视角")
    if epipolar["after_mean_px"] > 0.5:
        warnings.append(f"立体校正后极线对齐误差偏大（平均 {epipolar['after_mean_px']:.3f} px），请检查标定质量")
    if epipolar["mean_disparity_px"] <= 0:
        warnings.append("校正后平均视差非正，左右相机顺序或外参方向可能异常")

    created = time.time()
    result = {
        "version": 1,
        "created_at": created,
        "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created)),
        "image_size": [int(image_size[0]), int(image_size[1])],
        "board": {"cols": cols, "rows": rows, "square_size_mm": square},
        "fix_intrinsics": bool(fix_intrinsics),
        "use_k3": bool(use_k3),
        "rectify_alpha": round(alpha, 4),
        "num_samples_total": len(samples),
        "num_samples_used": n,
        "num_skipped": len(skipped),
        "skipped": skipped,
        "samples_used": [s["id"] for s in used_samples],
        "rms_mono_left": round(float(rms_l), 4),
        "rms_mono_right": round(float(rms_r), 4),
        "rms_stereo": round(float(stereo_rms), 4),
        "baseline_mm": round(baseline, 4),
        "K_left": K_l.tolist(),
        "D_left": D_l.reshape(-1).tolist(),
        "K_right": K_r.tolist(),
        "D_right": D_r.reshape(-1).tolist(),
        "R": R.tolist(),
        "T": T.reshape(3, 1).tolist(),
        "E": E.tolist(),
        "F": F.tolist(),
        "R1": R1.tolist(),
        "R2": R2.tolist(),
        "P1": P1.tolist(),
        "P2": P2.tolist(),
        "Q": Q.tolist(),
        "roi_left": [int(v) for v in roi1],
        "roi_right": [int(v) for v in roi2],
        "epipolar": epipolar,
        "per_view": per_view,
        "pose_stats": pose_stats,
        "corner_alignment": align_info["method"],
        "warnings": warnings,
    }
    return result


# ---------------------------------------------------------------------------
# 结果持久化与导出
# ---------------------------------------------------------------------------

def save_result(result: dict, results_dir: Path) -> Path:
    import json

    results_dir = Path(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / "calibration_latest.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_result(results_dir: Path) -> dict | None:
    import json

    path = Path(results_dir) / "calibration_latest.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "K_left" in data and "R" in data:
            return data
    except Exception:
        pass
    return None


def export_json_text(result: dict) -> str:
    import json

    return json.dumps(result, ensure_ascii=False, indent=2)


def stereo_vision_json(result: dict) -> str:
    """外部调用者按采集顺序传图，禁止静默更改导出标定的左右顺序。"""
    text, _ = prepare_stereo_vision(result, allow_swap=False)
    return text


def prepare_stereo_vision(result: dict, *, allow_swap: bool) -> tuple[str, bool]:
    """返回米制标定及所需的输入交换标志。只在调用者能同时交换图像时允许换序。"""
    size = tuple(result["image_size"])
    alpha = float(result["rectify_alpha"])
    matrices = {
        "M1": np.asarray(result["K_left"], np.float64),
        "D1": np.asarray(result["D_left"], np.float64).reshape(1, -1),
        "M2": np.asarray(result["K_right"], np.float64),
        "D2": np.asarray(result["D_right"], np.float64).reshape(1, -1),
        "R": np.asarray(result["R"], np.float64),
        "T": np.asarray(result["T"], np.float64).reshape(3, 1) / 1000.0,
    }
    def rectify():
        # 用米制外参重算投影与反投影矩阵，避免沿用旧视图的 P2、Q。
        return cv2.stereoRectify(
            matrices["M1"], matrices["D1"], matrices["M2"], matrices["D2"],
            size, matrices["R"], matrices["T"], flags=cv2.CALIB_ZERO_DISPARITY, alpha=alpha,
        )

    if not np.isfinite(matrices["T"]).all() or np.linalg.norm(matrices["T"]) <= 1e-9:
        raise CalibrationError("双目标定基线无效，请检查标定结果")
    r1, r2, p1, p2, q, _, _ = rectify()
    swapped = allow_swap and float(p2[0, 3]) > 0
    if swapped:
        # X2 = R X1 + T 反向为 X1 = Rᵀ X2 - Rᵀ T。保持原始标定和设备选择不变。
        matrices["M1"], matrices["M2"] = matrices["M2"], matrices["M1"]
        matrices["D1"], matrices["D2"] = matrices["D2"], matrices["D1"]
        matrices["R"] = matrices["R"].T.copy()
        matrices["T"] = -matrices["R"] @ matrices["T"]
        r1, r2, p1, p2, q, _, _ = rectify()
    if not p2[0, 3] < 0:
        raise CalibrationError("stereo_vision 需要水平正视差，请检查左右相机顺序及安装方向")
    matrices.update(R1=r1, R2=r2, P1=p1, P2=p2, Q=q)
    storage = cv2.FileStorage("stereo.json", cv2.FILE_STORAGE_WRITE | cv2.FILE_STORAGE_MEMORY
                              | cv2.FILE_STORAGE_FORMAT_JSON)
    storage.write("image_width", size[0])
    storage.write("image_height", size[1])
    storage.write("length_unit", "m")
    if "camera_layout" in result:
        storage.write("camera_layout", result["camera_layout"])
    for key, matrix in matrices.items():
        storage.write(key, matrix)
    return storage.releaseAndGetString(), swapped


def export_stereo_vision(result: dict) -> bytes:
    """导出 stereo_cli 配置及其相对路径引用的 OpenCV JSON 标定文件。"""
    import io
    import json
    import zipfile

    size = tuple(result["image_size"])
    alpha = float(result["rectify_alpha"])
    # SGBM 以 16 为步长，默认补边时搜索上限加 5 必须小于宽和高。
    span = min(size[0] // 2, size[1] - 6) // 16 * 16
    if span < 16:
        raise CalibrationError("图像尺寸过小，无法生成 stereo_vision 视差搜索范围")
    config = {
        "calibration": {"stereo_yml": "stereo.json"},
        "min_disparity": 0,
        "num_disparities": span,
        "rectify": {"enabled": True, "alpha": alpha, "crop_to_common_roi": False},
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("stereo.json", stereo_vision_json(result))
        bundle.writestr("stereo_config.json", json.dumps(config, indent=2))
    return buffer.getvalue()


def export_opencv_yaml(result: dict, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fs = cv2.FileStorage(str(path), cv2.FILE_STORAGE_WRITE)
    if not fs.isOpened():
        raise CalibrationError("无法写入 YAML 文件")

    def mat(name: str, key: str, shape: tuple[int, ...] | None = None) -> None:
        arr = np.asarray(result[key], np.float64)
        if shape is not None:
            arr = arr.reshape(shape)
        fs.write(name, arr)

    w, h = result["image_size"]
    fs.write("image_width", int(w))
    fs.write("image_height", int(h))
    fs.write("board_cols", int(result["board"]["cols"]))
    fs.write("board_rows", int(result["board"]["rows"]))
    fs.write("square_size_mm", float(result["board"]["square_size_mm"]))
    fs.write("fix_intrinsics", bool(result["fix_intrinsics"]))
    fs.write("use_k3", bool(result.get("use_k3", False)))
    fs.write("rectify_alpha", float(result["rectify_alpha"]))
    fs.write("baseline_mm", float(result["baseline_mm"]))
    fs.write("rms_mono_left", float(result["rms_mono_left"]))
    fs.write("rms_mono_right", float(result["rms_mono_right"]))
    fs.write("rms_stereo", float(result["rms_stereo"]))
    fs.write("created_at", str(result.get("created_str", "")))
    mat("K_left", "K_left", (3, 3))
    mat("D_left", "D_left", (1, -1))
    mat("K_right", "K_right", (3, 3))
    mat("D_right", "D_right", (1, -1))
    mat("R", "R", (3, 3))
    mat("T", "T", (3, 1))
    mat("E", "E", (3, 3))
    mat("F", "F", (3, 3))
    mat("R1", "R1", (3, 3))
    mat("R2", "R2", (3, 3))
    mat("P1", "P1", (3, 4))
    mat("P2", "P2", (3, 4))
    mat("Q", "Q", (4, 4))
    fs.write("roi_left", np.asarray(result["roi_left"], np.int32))
    fs.write("roi_right", np.asarray(result["roi_right"], np.int32))
    fs.release()
    return path


# ---------------------------------------------------------------------------
# 立体校正预览
# ---------------------------------------------------------------------------

def rectification_geometry(result: dict, alpha: float | None = None):
    if alpha is None:
        alpha = float(result.get("rectify_alpha", 0.0))
    alpha = float(np.clip(alpha, 0.0, 1.0))
    K_l = np.asarray(result["K_left"], np.float64)
    D_l = np.asarray(result["D_left"], np.float64).reshape(1, -1)
    K_r = np.asarray(result["K_right"], np.float64)
    D_r = np.asarray(result["D_right"], np.float64).reshape(1, -1)
    R = np.asarray(result["R"], np.float64)
    T = np.asarray(result["T"], np.float64).reshape(3, 1)
    image_size = (int(result["image_size"][0]), int(result["image_size"][1]))
    R1, R2, P1, P2, Q, roi1, roi2 = cv2.stereoRectify(
        K_l, D_l, K_r, D_r, image_size, R, T,
        flags=cv2.CALIB_ZERO_DISPARITY, alpha=alpha,
    )
    return {
        "K_left": K_l, "D_left": D_l, "K_right": K_r, "D_right": D_r,
        "R1": R1, "R2": R2, "P1": P1, "P2": P2, "Q": Q,
        "roi_left": tuple(int(v) for v in roi1), "roi_right": tuple(int(v) for v in roi2),
        "image_size": image_size, "alpha": alpha,
    }


def _draw_rectified_guides(img: np.ndarray, roi: tuple[int, int, int, int], label: str) -> np.ndarray:
    h, w = img.shape[:2]
    out = img.copy()
    overlay = out.copy()
    step = max(40, h // 10)
    for y in range(step // 2, h, step):
        cv2.line(overlay, (0, y), (w - 1, y), (0, 220, 255), 1, cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.55, out, 0.45, 0, out)
    x, y, rw, rh = roi
    if rw > 0 and rh > 0:
        cv2.rectangle(out, (x, y), (x + rw - 1, y + rh - 1), (70, 230, 130), 2, cv2.LINE_AA)
    cv2.rectangle(out, (0, h - 28), (min(w, 260), h), (18, 22, 28), -1)
    cv2.putText(out, label, (8, h - 9), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (230, 235, 240), 1, cv2.LINE_AA)
    return out


def rectify_preview(store, sample: dict, result: dict, alpha: float | None = None) -> dict:
    """生成样本对的立体校正预览与极线/视差检查指标。"""
    geo = rectification_geometry(result, alpha)
    image_size = geo["image_size"]
    img_l = store.load_image(sample, "left")
    img_r = store.load_image(sample, "right")
    if img_l.shape[1] != image_size[0] or img_l.shape[0] != image_size[1] \
            or img_r.shape[1] != image_size[0] or img_r.shape[0] != image_size[1]:
        raise CalibrationError(
            f"样本分辨率 {img_l.shape[1]}x{img_l.shape[0]} 与标定分辨率 {image_size[0]}x{image_size[1]} 不一致"
        )
    map_lx, map_ly = cv2.initUndistortRectifyMap(
        geo["K_left"], geo["D_left"], geo["R1"], geo["P1"], image_size, cv2.CV_16SC2
    )
    map_rx, map_ry = cv2.initUndistortRectifyMap(
        geo["K_right"], geo["D_right"], geo["R2"], geo["P2"], image_size, cv2.CV_16SC2
    )
    rect_l = cv2.remap(img_l, map_lx, map_ly, cv2.INTER_LINEAR)
    rect_r = cv2.remap(img_r, map_rx, map_ry, cv2.INTER_LINEAR)
    a = geo["alpha"]
    rect_l = _draw_rectified_guides(rect_l, geo["roi_left"], f"LEFT  alpha={a:.2f}")
    rect_r = _draw_rectified_guides(rect_r, geo["roi_right"], f"RIGHT  alpha={a:.2f}")

    # 在样本上检测角点并计算校正后的极线误差与视差
    cols = int(result["board"]["cols"])
    rows = int(result["board"]["rows"])
    epipolar = {
        "after_mean_px": None, "after_median_px": None, "after_max_px": None,
        "mean_disparity_px": None, "detected": False, "alignment": None, "corners": 0,
    }
    det_l = detect_in_image(img_l, cols, rows)
    det_r = detect_in_image(img_r, cols, rows)
    if det_l.ok and det_r.ok and det_l.corners is not None and det_r.corners is not None:
        F = np.asarray(result["F"], np.float64).reshape(3, 3)
        best_name, best_med, best_corners = "identity", None, det_r.corners
        for name in TRANSFORMS:
            cand = apply_transform(det_r.corners, cols, rows, name)
            med = float(np.median(sampson_distance(F, det_l.corners.astype(np.float64),
                                                  cand.astype(np.float64))))
            if best_med is None or med < best_med:
                best_name, best_med, best_corners = name, med, cand
        epi = _rectified_epipolar(
            [det_l.corners], [best_corners], geo["K_left"], geo["D_left"],
            geo["K_right"], geo["D_right"], geo["R1"], geo["R2"], geo["P1"], geo["P2"],
        )
        epipolar.update(epi)
        epipolar.update({
            "detected": True, "alignment": best_name,
            "corners": int(len(det_l.corners)),
            "sampson_px": round(best_med, 4),
        })

    def encode(img: np.ndarray) -> bytes:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 86])
        if not ok:
            raise CalibrationError("校正预览图编码失败")
        return buf.tobytes()

    return {
        "left_jpeg": encode(rect_l),
        "right_jpeg": encode(rect_r),
        "info": {
            "sample_id": sample["id"],
            "alpha": a,
            "baseline_mm": float(result["baseline_mm"]),
            "roi_left": list(geo["roi_left"]),
            "roi_right": list(geo["roi_right"]),
            "epipolar": epipolar,
        },
    }
