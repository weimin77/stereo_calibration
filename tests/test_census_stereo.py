import cv2
import numpy as np
import pytest

from app.census_stereo import _support, census_disparity
from app.imaging import Imaging, _library
from app.matcher_params import validate
from tools.evaluate_census import score

needs_census = pytest.mark.skipif(not Imaging().has_census5(), reason="需先编译包含五路径 Census 的成像库")


def test_support_does_not_wrap_or_count_missing_pixels():
    d = np.full((10, 10), 24., np.float32)
    count = _support(d)
    assert count[0, 0] == 4 and count[5, 5] == 8
    d[5, 3] = 0.
    d[5, 8] = 30.
    count = _support(d)
    assert count[5, 5] == 6
    assert count[5, 8] == count[5, 3] == 0


def test_score_penalizes_missing_depth_and_distinguishes_exact_codes():
    raw = np.array([[0, 65535, 1000, 2000, 2000, 2600]], np.uint16)
    z = np.array([[.42, 0., 0., .2, .204, .28]], np.float32)
    s = score(raw, z)
    assert s["reference"] == 4
    assert s["coverage"] == .75
    assert s["within_5mm"] == .5
    assert s["same_z16"] == .25
    assert s["extra"] == 1 and s["valid_iou"] == .6
    assert score(raw, np.zeros_like(z))["p95_mm"] is None


@needs_census
@pytest.mark.parametrize("census,box", [(5, 3), (7, 5), (9, 7)])
def test_fractional_shift_manual_search_and_quantization(census, box):
    lib = _library()
    left = np.random.default_rng(0).integers(0, 256, (151, 307), dtype=np.uint8)
    left = cv2.GaussianBlur(left, (5, 5), 1.)
    right = cv2.warpAffine(left, np.float32([[1, 0, -24.375], [0, 1, 0]]), (307, 151))
    params = validate("census5", dict(min_disparity=17, num_disparities=32, census=census, box=box))
    d = census_disparity(lib, left, right, 14.4, params)
    assert np.all(d <= np.arange(307))
    assert not d[:, :17].any()
    assert np.all(np.rint(32*d) == 32*d)
    middle = d[12:-12, 50:-12]
    assert (np.abs(middle-24.375) < .25).mean() > .95
    unrounded = census_disparity(lib, left, right, 14.4, params | {"quantize_disparity": False})
    assert np.any(np.rint(32*unrounded) != 32*unrounded)
    assert np.array_equal(d, census_disparity(lib, left, right, 14.4, params))


@needs_census
def test_no_texture_or_missing_correspondence_is_not_a_surface():
    lib = _library()
    image = np.full((128, 160), 97, np.uint8)
    p = validate("census5", {})
    assert not census_disparity(lib, image, image, 4., p).any()
    left = np.random.default_rng(8).integers(0, 256, image.shape, dtype=np.uint8)
    assert not census_disparity(lib, left, image, 4., p).any()
    with pytest.raises(ValueError, match="超出输出宽度"):
        census_disparity(lib, image, image, 4., p | {"min_disparity": 150, "num_disparities": 16})
