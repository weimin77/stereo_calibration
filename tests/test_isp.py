import cv2
import numpy as np
import pytest

from app.config import AppConfig, ConfigStore, validate_update
from app.isp import enhance


def test_low_light_lift_preserves_input_and_extremes():
    image = np.full((240, 320, 3), 17, np.uint8)
    image[:, :80] = 0
    image[:, -80:] = 255
    before = image.copy()
    result = enhance(image, AppConfig())
    assert result.dtype == image.dtype and result.shape == image.shape
    assert result[100, 150, 0] > 50
    assert result[100, 20, 0] == 0
    assert result[100, -20, 0] == 255
    np.testing.assert_array_equal(image, before)
    np.testing.assert_array_equal(enhance(image, AppConfig(isp_enabled=False)), before)


def test_denoise_reduces_dark_noise_and_preserves_edge():
    gray = np.random.default_rng(42).normal(18, 3, (100, 200)).astype(np.uint8)
    gray[:, 100:] += 100
    image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    cfg = AppConfig(isp_contrast=0)
    filtered = enhance(image, cfg)
    cfg.isp_denoise = False
    raw = enhance(image, cfg)
    assert filtered[:, :95].std() < raw[:, :95].std()
    assert filtered[:, 100].mean() - filtered[:, 99].mean() > 80


@pytest.mark.parametrize("invalid", [{"isp_gamma": 0}, {"isp_contrast": 101}, {"isp_denoise": 5}])
def test_isp_validation(invalid):
    with pytest.raises(ValueError):
        validate_update(invalid)


def test_isp_settings_persist(tmp_path):
    ConfigStore(tmp_path).update({"isp_gamma": 2.4, "isp_contrast": 40, "isp_denoise": False})
    cfg = ConfigStore(tmp_path).get()
    assert (cfg.isp_gamma, cfg.isp_contrast, cfg.isp_denoise) == (2.4, 40, False)
