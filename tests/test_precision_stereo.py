from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import pytest

from app.imaging import Imaging
from app.matcher_params import validate
from app.precision_stereo import _bidirectional, _fuse, _remove_islands, _search


@pytest.mark.parametrize("matcher", ["stereo_precision", "sgbm", "sgbm_detail"])
def test_3way_rejects_unsafe_uniqueness(matcher):
    mode = {} if matcher == "stereo_precision" else {"mode": "3way"}
    with pytest.raises(ValueError, match="唯一性"):
        validate(matcher, {**mode, "uniqueness_ratio": 100})
    assert validate(matcher, {**mode, "uniqueness_ratio": 99})["uniqueness_ratio"] == 99


def test_unavailable_reverse_uses_python_pair(monkeypatch):
    p = validate("stereo_precision", {})
    a = np.random.default_rng(14).integers(0, 256, (90, 160), np.uint8)
    args = a, np.roll(a, -16, axis=1), 0, 32, 1., 3, p
    reference = _bidirectional(*args)
    calls = []

    def unavailable(*params):
        calls.append(params[2:])

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(cv2, "__version__", "5.1.0")
        np.testing.assert_array_equal(_bidirectional(*args, unavailable, pool), reference)
        monkeypatch.setattr(cv2, "__version__", "4.11.0")
        np.testing.assert_array_equal(_bidirectional(*args, unavailable, pool), reference)
    assert calls == [(0, 32, 3, p["p1_factor"], p["p2_factor"], p["uniqueness_ratio"])]


@pytest.mark.parametrize("width,low,count,block", [(960, 0, 160, 3), (480, 5, 64, 5)])
def test_native_reverse_matches_python_pair(width, low, count, block):
    imaging = Imaging()
    try:
        if not (cv2.__version__.startswith("5.1.") and imaging.has_precision()
                and hasattr(imaging._lib, "imaging_sgbm_reverse")):
            pytest.skip("需要支持并行 SGBM 的 OpenCV 及成像库")
        p = validate("stereo_precision", {"block_size": block})
        a = np.random.default_rng(207).integers(0, 256, (width * 9 // 16, width), np.uint8)
        b = np.roll(a, -37, axis=1)
        b[:, width//3:width//2] = 60
        args = a, b, low, count, 1.5, block, p
        reference = _bidirectional(*args)
        assert np.any(reference)
        calls = []

        def reverse(*params):
            raw = imaging._reverse_disparity(*params)
            assert raw is not None
            calls.append(raw.shape)
            return raw

        with ThreadPoolExecutor(max_workers=1) as pool:
            np.testing.assert_array_equal(_bidirectional(*args, reverse, pool), reference)
        assert calls == [a.shape]
    finally:
        imaging.close()


def test_auto_search_competes_with_far_background():
    p = validate("stereo_precision", {})
    low, count, minimum, maximum = _search(640, 14.6, p)
    assert (low, count) == (0, 160)
    assert minimum == pytest.approx(14.6)
    assert maximum == pytest.approx(146)
    manual = validate("stereo_precision", {"min_disparity": 7, "num_disparities": 32})
    assert _search(640, 14.6, manual) == (7, 32, 7, 38)
    with pytest.raises(ValueError):
        _search(640, 14.6, {**manual, "min_disparity": 620})


@pytest.mark.parametrize("width", [320, 640])
def test_island_mask_preserves_float_values_and_connected_detail(width):
    scale = width // 320
    d = np.zeros((100, width), np.float32)
    d[20:60, 100:140] = 17.654321
    d[30, 140:150] = 17.941
    # 连接到大面但深度突变的小块，与完全孤立的小块都应消失。
    d[40:40+3*scale, 140:140+4*scale] = 23.11
    d[70:70+3*scale, 20:20+4*scale] = 12.06
    original = d.copy()
    _remove_islands(d, 0, 1.)
    np.testing.assert_array_equal(d, original)
    _remove_islands(d, 80, 1.)
    assert not d[40:, 140:].any() and not d[70:].any()
    np.testing.assert_array_equal(d[:, 100:140], original[:, 100:140])
    np.testing.assert_array_equal(d[30, 140:150], original[30, 140:150])


def test_temporal_consistency_checks_the_corresponding_right_pixel():
    new = np.full((40, 160), 24.3, np.float32)
    images = [np.full(new.shape, 120, np.uint8) for _ in range(2)]
    old_images = [im.copy() for im in images]
    old_images[1][:, 70:85] = 15
    old_d = np.full_like(new, 24.)
    out = _fuse(new, images, (old_d, old_images))
    assert out[20, 77] == pytest.approx(24.135)
    assert out[20, 101] == new[20, 101]
