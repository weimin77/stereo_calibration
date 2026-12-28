import io
import json
import zipfile

import cv2
import numpy as np
import pytest

from app.calibration import (
    CalibrationError,
    align_corner_order,
    calibrate_stereo,
    export_json_text,
    export_opencv_yaml,
    export_stereo_vision,
    load_result,
    prepare_stereo_vision,
    rectify_preview,
    save_result,
)
from app.checkerboard import Detection, detect_in_image, transform_indices
from app.config import AppConfig
from app.samples import SampleStore

COLS, ROWS, SQ = 9, 6, 25.0


def test_align_corner_order_detects_reversed_and_flipped_pairs(sample_store):
    samples = sample_store.list()
    left_corners, right_corners = [], []
    for s in samples:
        cl = detect_in_image(sample_store.load_image(s, "left"), COLS, ROWS).corners
        cr = detect_in_image(sample_store.load_image(s, "right"), COLS, ROWS).corners
        left_corners.append(cl)
        right_corners.append(cr)

    # 人为打乱：偶数对旋转 180°，第 3 对 V 向翻转，第 5 对 U 向翻转
    scrambled = []
    for k, cr in enumerate(right_corners):
        if k % 2 == 0:
            scrambled.append(cr[transform_indices(COLS, ROWS, "reverse")])
        elif k == 3:
            scrambled.append(cr[transform_indices(COLS, ROWS, "flip_v")])
        elif k == 5:
            scrambled.append(cr[transform_indices(COLS, ROWS, "flip_u")])
        else:
            scrambled.append(cr.copy())

    aligned, info = align_corner_order(left_corners, scrambled, COLS, ROWS)
    assert info["method"] == "fundamental-iterative"
    for k in range(len(samples)):
        # 对齐后的右图角点应与原右图角点顺序一致（旋转类变换等价于整体重定义棋盘坐标系）
        np.testing.assert_allclose(aligned[k], right_corners[k], atol=1e-3)


def test_align_corner_order_keeps_consistent_reversal(sample_store):
    """所有样本都整体旋转 180° 时保持统一，不破坏标定。"""
    samples = sample_store.list()
    left_corners, right_corners = [], []
    for s in samples:
        left_corners.append(detect_in_image(sample_store.load_image(s, "left"), COLS, ROWS).corners)
        cr = detect_in_image(sample_store.load_image(s, "right"), COLS, ROWS).corners
        right_corners.append(cr[transform_indices(COLS, ROWS, "reverse")])
    aligned, info = align_corner_order(left_corners, right_corners, COLS, ROWS)
    names = set(info["transforms"])
    assert names == {"identity"} or names == {"reverse"}
    assert all(m < 1.5 for m in info["median_sampson_px"])


def test_calibrate_fixed_intrinsics_accuracy(sample_store, rig):
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(sample_store.list(), sample_store, cfg, fix_intrinsics=True, alpha=0.0)
    assert res["num_samples_used"] == 14
    assert res["num_skipped"] == 0
    assert res["rms_mono_left"] < 0.5
    assert res["rms_mono_right"] < 0.5
    assert res["rms_stereo"] < 0.5
    assert res["baseline_mm"] == pytest.approx(float(np.linalg.norm(rig.T)), abs=1.5)
    T = np.asarray(res["T"]).reshape(3)
    assert np.allclose(T, rig.T, atol=3.0)
    assert np.allclose(res["R"], rig.R, atol=0.01)
    assert res["K_left"][0][0] == pytest.approx(rig.K_left[0, 0], rel=0.05)
    assert res["fix_intrinsics"] is True
    assert res["image_size"] == [640, 480]
    assert len(res["per_view"]) == 14
    for v in res["per_view"]:
        assert set(v) >= {"sample_id", "rms_left", "rms_right", "rms_stereo", "alignment", "mono_left_rms", "mono_right_rms"}
        assert v["rms_stereo"] < 1.0
    epi = res["epipolar"]
    assert epi["after_mean_px"] < 0.5
    assert epi["after_mean_px"] < epi["before_mean_px"]
    assert epi["mean_disparity_px"] > 50
    assert res["pose_stats"]["coverage"] > 0.3
    assert res["warnings"] == []


def test_calibrate_joint_refine_recovers_intrinsics(sample_store, rig):
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(sample_store.list(), sample_store, cfg, fix_intrinsics=False, alpha=0.0)
    assert res["fix_intrinsics"] is False
    assert res["rms_stereo"] < 0.5
    assert res["baseline_mm"] == pytest.approx(float(np.linalg.norm(rig.T)), abs=1.0)
    assert np.allclose(res["K_left"], rig.K_left, atol=4.0)
    assert np.allclose(res["K_right"], rig.K_right, atol=4.0)
    # 联合优化后，标定内参与单目内参不再相同
    assert res["D_left"][0] == pytest.approx(-0.12, abs=0.05)
    assert res["D_right"][0] == pytest.approx(-0.10, abs=0.05)


def test_calibrate_warns_when_too_few_samples(sample_store):
    samples = sample_store.list()[:3]
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(samples, sample_store, cfg)
    assert res["num_samples_used"] == 3
    assert any("样本偏少" in w for w in res["warnings"])


def test_calibrate_requires_minimum_samples(sample_store):
    samples = sample_store.list()[:2]
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    with pytest.raises(CalibrationError, match="有效样本仅 2 对"):
        calibrate_stereo(samples, sample_store, cfg)


def test_calibrate_no_samples(sample_store):
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    with pytest.raises(CalibrationError, match="没有可用样本"):
        calibrate_stereo([], sample_store, cfg)


def test_calibrate_skips_samples_with_wrong_board_size(sample_store, tmp_path, rendered):
    store = SampleStore(tmp_path / "other")
    dummy = Detection(True, np.zeros((COLS * ROWS, 2), np.float32))
    for left, right in rendered[:8]:
        store.add(left, right, dummy, dummy, COLS, ROWS)
    # 追加 2 对“配置不匹配”的样本：保存时记录为 7x5 棋盘格，但图像实际为当前棋盘格
    for left, right in rendered[8:10]:
        store.add(left, right, dummy, dummy, 7, 5)
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(store.list(), store, cfg)
    assert res["num_samples_used"] == 8
    assert res["num_skipped"] == 2
    assert all(s["sample_id"] in {"s0009", "s0010"} for s in res["skipped"])
    assert all("棋盘格配置" in s["reason"] for s in res["skipped"])
    # 换一个与图像不符的棋盘格配置会导致全部跳过
    wrong_cfg = AppConfig(board_cols=7, board_rows=5, square_size_mm=SQ)
    with pytest.raises(CalibrationError):
        calibrate_stereo(store.list(), store, wrong_cfg)


def test_calibrate_skips_mismatched_resolution_pairs(sample_store, tmp_path, rendered):
    store = SampleStore(tmp_path / "res")
    dummy = Detection(True, np.zeros((COLS * ROWS, 2), np.float32))
    for left, right in rendered[:6]:
        store.add(left, right, dummy, dummy, COLS, ROWS)
    left, right = rendered[6]
    small_right = cv2.resize(right, (320, 240))
    store.add(left, small_right, dummy, dummy, COLS, ROWS)
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(store.list(), store, cfg)
    assert res["num_samples_used"] == 6
    assert any("分辨率不一致" in s["reason"] for s in res["skipped"])


def test_calibrate_detects_large_outlier_and_warns(sample_store, tmp_path, rendered):
    """将一对样本的右图替换为另一姿态的右图，应被识别为异常样本。"""
    store = SampleStore(tmp_path / "outlier")
    dummy = Detection(True, np.zeros((COLS * ROWS, 2), np.float32))
    for left, right in rendered:
        store.add(left, right, dummy, dummy, COLS, ROWS)
    samples = store.list()
    # 用第 12 对的右图覆盖第 0 对
    store._write_png(store.image_path(samples[0], "right"), rendered[12][1])
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(samples, store, cfg)
    outlier = next(v for v in res["per_view"] if v["sample_id"] == "s0001")
    assert outlier["rms_stereo"] > 1.0
    assert any("s0001" in w and "误差明显偏大" in w for w in res["warnings"])


def test_save_load_and_exports(tmp_path, sample_store):
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(sample_store.list(), sample_store, cfg)
    results_dir = tmp_path / "results"
    path = save_result(res, results_dir)
    assert path.exists()
    loaded = load_result(results_dir)
    assert loaded is not None
    assert loaded["created_at"] == res["created_at"]
    assert load_result(tmp_path / "missing") is None

    text = export_json_text(res)
    parsed = json.loads(text)
    assert parsed["baseline_mm"] == res["baseline_mm"]

    yaml_path = export_opencv_yaml(res, results_dir / "calib.yaml")
    fs = cv2.FileStorage(str(yaml_path), cv2.FILE_STORAGE_READ)
    assert fs.isOpened()
    try:
        K = fs.getNode("K_left").mat()
        D = fs.getNode("D_left").mat()
        T = fs.getNode("T").mat()
        assert K.shape == (3, 3)
        assert D.size == 5
        assert T.shape == (3, 1)
        assert np.allclose(K, res["K_left"], atol=1e-6)
        assert np.allclose(T, res["T"], atol=1e-6)
        assert fs.getNode("image_width").real() == 640
        assert fs.getNode("board_cols").real() == COLS
        assert fs.getNode("rectify_alpha").real() == res["rectify_alpha"]
        assert fs.getNode("baseline_mm").real() == pytest.approx(res["baseline_mm"])
    finally:
        fs.release()


def test_rectify_preview_metrics(sample_store):
    samples = sample_store.list()
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(samples, sample_store, cfg, alpha=0.0)
    prev = rectify_preview(sample_store, samples[0], res, 0.0)
    assert set(prev) == {"left_jpeg", "right_jpeg", "info"}
    assert prev["left_jpeg"][:2] == b"\xff\xd8"
    assert prev["right_jpeg"][:2] == b"\xff\xd8"
    info = prev["info"]
    assert info["sample_id"] == samples[0]["id"]
    assert info["roi_left"][2] > 0
    epi = info["epipolar"]
    assert epi["detected"] is True
    assert epi["after_mean_px"] < 0.6
    assert epi["mean_disparity_px"] > 50
    assert epi["corners"] == COLS * ROWS
    # alpha 变化应改变有效像素范围
    prev1 = rectify_preview(sample_store, samples[0], res, 1.0)
    assert prev1["info"]["alpha"] == 1.0


def test_rectify_preview_rejects_wrong_resolution(sample_store, rendered, tmp_path):
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    samples = sample_store.list()
    res = calibrate_stereo(samples, sample_store, cfg)
    left, right = rendered[0]
    other_store = SampleStore(tmp_path / "small")
    s = other_store.add(cv2.resize(left, (320, 240)), cv2.resize(right, (320, 240)),
                        Detection(True), Detection(True), COLS, ROWS)
    with pytest.raises(CalibrationError, match="分辨率"):
        rectify_preview(other_store, s, res, 0.0)


def test_rectify_geometry_alpha_range(sample_store):
    from app.calibration import rectification_geometry
    cfg = AppConfig(board_cols=COLS, board_rows=ROWS, square_size_mm=SQ)
    res = calibrate_stereo(sample_store.list(), sample_store, cfg)
    g0 = rectification_geometry(res, 0.0)
    g1 = rectification_geometry(res, 1.0)
    assert g0["roi_left"][2] >= g1["roi_left"][2]  # alpha=1 保留更多视野，ROI 更大
    assert g0["alpha"] == 0.0 and g1["alpha"] == 1.0


def test_stereo_vision_export_uses_opencv_matrices_in_metres(sample_store):
    result = calibrate_stereo(sample_store.list(), sample_store, AppConfig())
    original = json.dumps(result)
    with zipfile.ZipFile(io.BytesIO(export_stereo_vision(result))) as bundle:
        text = bundle.read("stereo.json").decode()
    assert json.dumps(result) == original
    fs = cv2.FileStorage(text, cv2.FILE_STORAGE_READ | cv2.FILE_STORAGE_MEMORY)
    try:
        for name, key in (("M1", "K_left"), ("M2", "K_right"), ("D1", "D_left"), ("D2", "D_right"), ("R", "R")):
            expected = np.asarray(result[key])
            if name.startswith("D"):
                expected = expected.reshape(1, -1)
            np.testing.assert_allclose(fs.getNode(name).mat(), expected)
        np.testing.assert_allclose(fs.getNode("T").mat() * 1000, result["T"])
        projection = fs.getNode("P2").mat()
        assert projection[0, 3] < 0
        assert -projection[0, 3] / projection[0, 0] == pytest.approx(result["baseline_mm"] / 1000)
        assert fs.getNode("Q").mat()[3, 2] == pytest.approx(1000 / result["baseline_mm"])
    finally:
        fs.release()
    result["T"] = (-np.asarray(result["T"])).tolist()
    with pytest.raises(CalibrationError, match="正视差"):
        export_stereo_vision(result)


def test_reverse_horizontal_imaging_geometry_and_vertical_guard():
    rot = cv2.Rodrigues(np.array([0.015, 0.02, -0.01]))[0]
    t = np.array([[41.], [-0.15], [1.45]])
    result = {
        "image_size": [640, 480], "rectify_alpha": 0.,
        "K_left": [[450, 0, 305], [0, 452, 250], [0, 0, 1]],
        "K_right": [[455, 0, 310], [0, 456, 242], [0, 0, 1]],
        "D_left": [-0.32, 0.12, 0., 0., 0.], "D_right": [-0.29, 0.1, 0., 0., 0.],
        "R": rot.tolist(), "T": t.tolist(),
    }
    original = json.dumps(result)
    text, swapped = prepare_stereo_vision(result, allow_swap=True)
    assert swapped and json.dumps(result) == original
    fs = cv2.FileStorage(text, cv2.FILE_STORAGE_READ | cv2.FILE_STORAGE_MEMORY)
    try:
        np.testing.assert_allclose(fs.getNode("R").mat(), rot.T)
        np.testing.assert_allclose(fs.getNode("T").mat() * 1000, -rot.T @ t)
        for index, side in [(1, "right"), (2, "left")]:
            np.testing.assert_allclose(fs.getNode(f"M{index}").mat(), result[f"K_{side}"])
            np.testing.assert_allclose(fs.getNode(f"D{index}").mat().ravel(), result[f"D_{side}"])
        assert fs.getNode("P2").mat()[0, 3] < 0
        assert fs.getNode("Q").mat()[3, 2] == pytest.approx(1000 / np.linalg.norm(t))
    finally:
        fs.release()
    with pytest.raises(CalibrationError, match="水平正视差"):
        prepare_stereo_vision({**result, "T": [0, 41, 0]}, allow_swap=True)
    with pytest.raises(CalibrationError, match="基线"):
        prepare_stereo_vision({**result, "T": [0, 0, 0]}, allow_swap=True)
