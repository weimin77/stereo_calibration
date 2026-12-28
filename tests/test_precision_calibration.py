"""精度模式的背景检查、几何约束和降级路径。"""

import copy
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from app import precision_calibration as pc
from app.checkerboard import Detection, object_points


def _data(sign=-1):
    """用已知基线生成多姿态棋盘，以及不参与标定的立体特征点。"""
    rng = np.random.default_rng(50)
    k = np.array([[440., 0, 320.], [0, 440., 240.], [0, 0, 1.]])
    d = np.array([-.17, .045, 0, 0, -.006])
    t = np.array([sign * 38., 0, 0])
    points = object_points(9, 6, 7.)
    lc, rc = [], []

    def project(xyz, rot, pos):
        return cv2.projectPoints(xyz, rot, pos, k, d)[0].reshape(-1, 2)

    for _ in range(14):
        rot = rng.uniform(-.5, .5, 3)
        pos = rng.uniform([-65, -44, 160], [40, 24, 350])
        lc.append(project(points, rot, pos))
        rc.append(project(points, rot, pos + t))
    xyz = rng.uniform([-100, -80, 280], [100, 80, 510], size=(100, 3))
    zero = np.zeros(3)
    bg = np.column_stack((project(xyz, zero, zero), project(xyz, zero, t)))
    # 模拟原标定纵向偏差。水平顺序由 T 自身决定。
    biased = k.copy()
    biased[1, 2] += 2
    result = {"K_left": k.tolist(), "K_right": biased.tolist(), "D_left": d.tolist(), "D_right": d.tolist(),
              "T": t[:, None].tolist(), "R": np.eye(3).tolist(), "image_size": [640, 480], "rectify_alpha": 0.,
              "rms_stereo": 1.5, "baseline_mm": 38., "samples_used": list(range(len(lc))),
              "board": {"cols": 9, "rows": 6, "square_size_mm": 7.}}
    return result, (lc, rc, bg)


@pytest.mark.parametrize("sign", [-1, 1])
def test_refine_uses_separate_geometry_and_both_input_orders(monkeypatch, sign):
    result, observations = _data(sign)
    original = copy.deepcopy(result)
    monkeypatch.setattr(pc, "_observations", lambda *_: observations)
    candidate, report = pc.refine_calibration(result, object())
    assert result == original and candidate is not result
    assert report["used"] and report["matches"] >= 80
    assert report["before_px"] > 1 and report["after_px"] < .05
    assert candidate["baseline_mm"] == pytest.approx(38, abs=.02)
    assert candidate["use_k3"] and candidate["D_left"][2:4] == [0., 0.]
    assert np.sign(candidate["T"][0][0]) == sign


@pytest.mark.parametrize("issue", ["empty", "few", "unchanged", "baseline", "order", "rms", "lens", "fold"])
def test_refine_rejects_unverified_or_unstable_candidate(monkeypatch, issue):
    result, (lc, rc, bg) = _data()
    if issue in ("empty", "few"):
        bg = bg[:0 if issue == "empty" else 12]
    if issue == "unchanged":
        result["K_right"] = result["K_left"]
    monkeypatch.setattr(pc, "_observations", lambda *_: (lc, rc, bg))
    fit = pc._fit

    def tampered(*args):
        candidate = fit(*args)
        if issue == "baseline":
            candidate["baseline_mm"] *= 1.05
            candidate["T"][0][0] *= 1.05
        if issue == "order":
            candidate["T"][0][0] *= -1
        if issue == "rms":
            candidate["rms_stereo"] = 3.
        if issue == "lens":
            candidate["K_right"][0][0] *= 1.5
        if issue == "fold":
            candidate["D_right"][4] = -5.
        return candidate

    monkeypatch.setattr(pc, "_fit", tampered)
    actual, report = pc.refine_calibration(result, object())
    assert actual is result and not report["used"]


def test_refine_rejects_missing_or_wrong_samples():
    result, _ = _data()
    store = Mock()
    result["per_view"] = [{"sample_id": sid, "alignment": "identity"} for sid in result["samples_used"]]
    for sample in (None, {"width": 320, "height": 240, "board_cols": 9, "board_rows": 6},
                   {"width": 640, "height": 480, "board_cols": 7, "board_rows": 6}):
        store.get.return_value = sample
        actual, report = pc.refine_calibration(result, store)
        assert actual is result and not report["used"]
    store.load_image.assert_not_called()


def test_observations_replay_corner_order_by_sample_id(monkeypatch):
    result, _ = _data()
    result["per_view"] = [{"sample_id": sid, "alignment": "reverse" if sid == 1 else "identity"}
                          for sid in reversed(result["samples_used"])]
    store = Mock()
    store.get.return_value = {"width": 640, "height": 480, "board_cols": 9, "board_rows": 6}
    store.load_image.return_value = np.zeros((480, 640, 3), np.uint8)
    xy = np.arange(108, dtype=np.float32).reshape(54, 2)
    monkeypatch.setattr(pc, "detect_in_image", lambda *_: Detection(True, xy))
    monkeypatch.setattr(pc, "_background", lambda *_: np.zeros((10, 4)))
    lc, rc, bg = pc._observations(result, store)
    np.testing.assert_array_equal(lc[1], rc[1][::-1])
    np.testing.assert_array_equal(lc[0], rc[0])
    assert len(bg) == 50


def test_background_tracks_known_disparity_and_excludes_checkerboard():
    rng = np.random.default_rng(35)
    a = rng.integers(0, 256, size=(300, 500, 3), dtype=np.uint8)
    b = np.zeros_like(a)
    b[:, :-12] = a[:, 12:]
    xy = np.array([[210., 120.], [290., 120.], [290., 180.], [210., 180.]])
    pts = pc._background((a, b), (xy, xy - [12, 0]))
    assert len(pts) >= 40
    assert not np.any((abs(pts[:, 0] - 250) < 59) & (abs(pts[:, 1] - 150) < 44))
    np.testing.assert_allclose(np.median(pts[:, :2] - pts[:, 2:], axis=0), [12., 0.], atol=.02)
