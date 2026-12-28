"""用主机版 CLI 验证与 Pico 共用的立体匹配代码和二进制输出。"""

import json
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest

CLI = Path(__file__).resolve().parents[1] / "build/speed/pico/pico_stereo"
pytestmark = pytest.mark.skipif(not CLI.is_file(), reason="需要先编译主机版 pico_stereo")


def run_pair(folder, mode, *dense):
    disparity = folder / "out.f32"
    result = subprocess.run(
        [CLI, mode, "left.png", "right.png", "64", "14.721167", "1", disparity, *dense],
        cwd=folder, capture_output=True, text=True, timeout=30, check=True,
    )
    info = json.loads(result.stdout)
    assert info["mode"] == mode and info["size"] == [640, 360] and info["count"] == 64
    d = np.fromfile(disparity, dtype="<f4").reshape(360, 640)
    assert np.all((d >= 0) & (d < 64) & (d <= np.arange(640)))
    assert np.count_nonzero(d) == info["valid"]
    return d


@pytest.mark.parametrize("mode", ["compact", "joint"])
def test_pico_fractional_disparity(tmp_path, mode):
    # 在两倍分辨率的连续纹理上平移 71 px，输出网格的真实视差为 35.5 px。
    texture = np.random.default_rng(6).integers(0, 256, (720, 1280 + 71), np.uint8)
    texture = cv2.GaussianBlur(texture, (9, 9), 1.5)
    dense = []
    for name, image in (("left", texture[:, :1280]), ("right", texture[:, 71:])):
        small = cv2.resize(image, (640, 360), interpolation=cv2.INTER_AREA)
        assert cv2.imwrite(str(tmp_path / f"{name}.png"), small)
        if mode == "joint":
            dense.append(tmp_path / f"{name}2.png")
            assert cv2.imwrite(str(dense[-1]), image)
    roi = run_pair(tmp_path, mode, *dense)[20:-20, 80:-20]
    assert np.mean(roi > 0) > .9
    assert np.percentile(np.abs(roi[roi > 0] - 35.5), 95) < .15


@pytest.mark.parametrize("mode", ["compact", "joint"])
def test_pico_flat_pair_has_no_valid_depth(tmp_path, mode):
    for side in ("left", "right"):
        assert cv2.imwrite(str(tmp_path / f"{side}.png"), np.full((360, 640), 121, np.uint8))
    assert not run_pair(tmp_path, mode).any()


@pytest.mark.parametrize("count,fb,runs", [(0, 14, 1), (17, 14, 1), (272, 14, 1),
                                            (64, -1, 1), (64, "nan", 1), (64, 14, 0)])
def test_pico_rejects_bad_settings_before_reading_images(tmp_path, count, fb, runs):
    result = subprocess.run(
        [CLI, "compact", "left.png", "right.png", str(count), str(fb), str(runs), "-"],
        cwd=tmp_path, capture_output=True, text=True, timeout=5, check=False,
    )
    assert result.returncode == 1 and "invalid" in result.stderr


@pytest.mark.parametrize("left,right", [((360, 640), (480, 640)), ((240, 320), (240, 320))])
def test_pico_rejects_bad_dimensions(tmp_path, left, right):
    for side, shape in (("left", left), ("right", right)):
        assert cv2.imwrite(str(tmp_path / f"{side}.png"), np.zeros(shape, np.uint8))
    result = subprocess.run(
        [CLI, "joint", "left.png", "right.png", "64", "14.721167", "1", "-"],
        cwd=tmp_path, capture_output=True, text=True, timeout=5, check=False,
    )
    assert result.returncode == 1 and "640" in result.stderr


def test_pico_stream_handles_scene_changes_and_partial_input(tmp_path):
    rng = np.random.default_rng(25)
    l = rng.integers(0, 256, (360, 640), np.uint8)
    r = np.roll(l, -32, axis=1)
    for name, image in (("left", l), ("right", r)):
        assert cv2.imwrite(str(tmp_path / f"{name}.png"), image)
    expected = run_pair(tmp_path, "compact")
    assert np.count_nonzero(expected) > l.size // 2
    cmd = [CLI, "stream", "360", "64", "14.721167"]
    raw = l.tobytes() + r.tobytes()
    result = subprocess.run(cmd, input=raw + bytes(len(raw)), capture_output=True, check=True, timeout=10)
    assert json.loads(result.stderr)["frames"] == 2
    frames = np.frombuffer(result.stdout, "<f4").reshape(2, 360, 640)
    np.testing.assert_array_equal(frames[0], expected)
    assert not frames[1].any()
    result = subprocess.run(cmd, input=raw[:-1], capture_output=True, timeout=10, check=False)
    assert result.returncode == 1 and b"incomplete" in result.stderr and not result.stdout
