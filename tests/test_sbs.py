"""单台 DirectShow 双目相机应当只取一次合帧，按单目尺寸保存标定样本。"""

import time

import cv2
import numpy as np
import pytest

from app.camera import Frame
from app.config import validate_update
from app.session import CalibrationSession, SessionError
from app.windows_camera import WindowsCameraStream

DEVICE = "dshow:stereo"
PAIR = {"camera_layout": "sbs", "left_device": DEVICE, "right_device": DEVICE}


def test_layout_must_be_explicit():
    for overrides in ({"camera_layout": "dual"}, {"camera_layout": "auto"},
                      {"right_device": "dshow:other"}, {"left_device": "0", "right_device": "0"}):
        with pytest.raises(ValueError):
            validate_update({**PAIR, **overrides})


def test_single_capture_calibration(tmp_path, rendered, monkeypatch):
    monkeypatch.setattr("app.session.windows_cameras", lambda exe: {DEVICE: ("PC Camera", "usb")})
    monkeypatch.setattr("app.windows_devices._video_modes", lambda *args: {
        ("mjpeg", "1280x480", 30, 30), ("mjpeg", "2560x720", 30, 30),
        ("mjpeg", "1280x720", 30, 30), ("mjpeg", "1280x712", 30, 30),
        ("yuyv422", "1280x480", 5, 5), ("mjpeg", "1282x480", 30, 30),
    })
    opened, stopped, reads = [], [], []
    images = rendered[0]

    def start(cam):
        opened.append(cam)
        cam._state, cam.control_id = "connected", "stream1"
        cam._width, cam._height = cam.requested_width, cam.requested_height
        cam._frame = Frame(np.hstack(images), time.monotonic(), 42)

    def latest(cam):
        reads.append(cam)
        return cam._frame

    monkeypatch.setattr(WindowsCameraStream, "start", start)
    monkeypatch.setattr(WindowsCameraStream, "latest", latest)
    monkeypatch.setattr(WindowsCameraStream, "stop", lambda cam: stopped.append(cam))
    controls = []
    monkeypatch.setattr("app.session.driver_controls", lambda paths, changes: controls.append(paths) or {"left": {}})
    session = CalibrationSession(tmp_path)
    old = session.store.root
    with pytest.raises(SessionError):
        session.camera_modes(DEVICE, DEVICE)
    assert session.camera_modes(DEVICE, DEVICE, "sbs") == [
        {"format": "mjpeg", "size": "1280x720", "rates": [30]},
        {"format": "mjpeg", "size": "640x480", "rates": [30]},
        {"format": "yuyv422", "size": "640x480", "rates": [5]},
    ]
    with pytest.raises(SessionError):
        session.connect(dict(PAIR, width=640, height=360))
    assert not opened and session.store.root == old
    status = session.connect(PAIR)
    cam, = opened
    assert "1280x480" in cam._args()
    assert status["both_connected"] and session.store.root != old
    for side, info in status["cameras"].items():
        assert info["side"] == side and info["width"] == info["requested_width"] == 640
        assert info["shared"]
    session.camera_controls()
    assert controls == [{"left": "usb"}]
    session._process_once()
    assert reads == [cam]
    sample = session.capture()["sample"]
    assert session.status()["last_capture"]["sync_diff_ms"] == 0
    for side, image in zip(("left", "right"), images):
        assert np.array_equal(session.store.load_image(sample, side), image)
        preview = cv2.imdecode(np.frombuffer(session.get_stream_jpeg(side), np.uint8), 1)
        assert preview.shape == image.shape
    assert CalibrationSession(tmp_path).store.count() == 1
    session.connect(dict(PAIR, width=1280, height=720))
    assert session.store.count() == 0 and session.status()["last_capture"] is None
    session.connect(PAIR | {"width": 640, "height": 480})
    assert session.store.count() == 1
    session.shutdown()
    assert stopped == opened
