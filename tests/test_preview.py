import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import pytest

from app.camera import Frame
from app.checkerboard import Detection
from app.session import CalibrationSession, _preview_detection


@pytest.fixture
def session(tmp_path):
    sess = CalibrationSession(root=tmp_path)
    sess.connect({
        "left_device": "browser:l", "right_device": "browser:r",
        "width": 1920, "height": 1080, "isp_enabled": False,
        "board_cols": 9, "board_rows": 6,
    })
    yield sess
    sess.shutdown()


def test_preview_advances_during_parallel_detection_and_capture_uses_originals(session, monkeypatch):
    # 同时阻塞两个检测任务，在它们返回之前更新相机、读取预览。
    started = threading.Barrier(3, timeout=5)
    release = threading.Event()
    corners = np.mgrid[0:9, 0:6].reshape(2, -1).T.astype(np.float32) * 60 + 300

    def detect(image, cols, rows):
        started.wait()
        assert release.wait(5)
        return Detection(True, corners)

    monkeypatch.setattr("app.session.detect_in_image", detect)
    ts = time.monotonic()
    levels = {"left": 30, "right": 80}
    for side, level in levels.items():
        session._cameras[side].push(np.full((1080, 1920, 3), level, np.uint8), ts)

    with ThreadPoolExecutor(3) as pool:
        batch = pool.submit(session._process_once, pool)
        try:
            started.wait()
            first = session.get_stream_jpeg("left")
            assert session.get_stream_jpeg("left") is first
            for cam in session._cameras.values():
                cam.push(np.full((1080, 1920, 3), 160, np.uint8), time.monotonic())
            latest = session.get_stream_jpeg("left")
            assert latest != first
            preview = cv2.imdecode(np.frombuffer(latest, np.uint8), cv2.IMREAD_COLOR)
            assert preview.shape == (540, 960, 3)
            assert preview[200, 200, 0] == 160
            status = session.status()["cameras"]
            assert status["left"]["preview_fps"] > 0
            assert status["right"]["preview_fps"] == 0
        finally:
            release.set()
        batch.result()

    sample = session.capture()["sample"]
    assert (sample["width"], sample["height"]) == (1920, 1080)
    for side, level in levels.items():
        np.testing.assert_array_equal(session.store.load_image(sample, side), level)
    session.disconnect_cameras()
    assert session.status()["cameras"]["left"]["preview_fps"] == 0


def test_expired_or_moving_board_drops_overlay():
    img = np.zeros((480, 640, 3), np.uint8)
    det = Detection(True, np.array([[50, 50], [250, 250]], np.float32))
    entry = {"image": img, "seq": 1, "ts": 1.0, "det": det}
    changed = img.copy()
    changed[300:] = 200
    assert _preview_detection(Frame(changed, 1.05, 2), entry) is det
    assert _preview_detection(Frame(changed, 1.5, 3), entry) is None
    changed[100:200, 100:200] = 255
    assert _preview_detection(Frame(changed, 1.1, 4), entry) is None


def test_disconnected_camera_cannot_publish_inflight_preview(session, monkeypatch):
    def disconnect_during_encode(image):
        session.disconnect_cameras()
        return b"stale"

    session._cameras["left"].push(np.zeros((480, 640, 3), np.uint8), time.monotonic())
    monkeypatch.setattr("app.session._encode_jpeg", disconnect_during_encode)
    assert session.get_stream_jpeg("left") is None
    assert not session._stream_jpeg
