import base64
import json
import re
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import windows_controls as controls
from app import windows_devices as devices
from app.server import create_app
from app.windows_camera import WindowsCameraStream, yuy2_frames


def test_mode_intersection_deduplicates_and_keeps_common_endpoints(monkeypatch):
    def run(args, **kwargs):
        options = (
            "vcodec=mjpeg min s=1280x960 fps=30 max s=1280x960 fps=60.0002\n"
            "pixel_format=yuyv422 min s=640x480 fps=30 max s=640x480 fps=30\n"
        )
        if args[-1] == "video=right":
            options = options.replace("60.0002", "30")
        else:
            options += "vcodec=mjpeg min s=320x240 fps=30 max s=320x240 fps=60\n"
        return SimpleNamespace(stderr=(options * 2).encode())

    monkeypatch.setattr(devices.subprocess, "run", run)
    assert devices.common_modes("ffmpeg.exe", "left", "right") == [
        {"format": "mjpeg", "size": "1280x960", "rates": [30]},
        {"format": "yuyv422", "size": "640x480", "rates": [30]},
    ]


def test_raw_frames_drop_incomplete_tail():
    assert list(yuy2_frames(BytesIO(b"abcd1234xx"), 2, 1)) == [b"abcd", b"1234"]


def test_driver_fps_and_raw_mode_are_opt_in():
    args = ("left", "dshow:1", 640, 480, 20, "ffmpeg.exe", "path")
    original = WindowsCameraStream(*args)._args()
    assert "-framerate" not in original and "-vcodec" in original
    raw = WindowsCameraStream(*args, "yuyv422", 30)._args()
    assert raw[raw.index("-framerate") + 1] == "30"
    assert raw[raw.index("-pixel_format") + 1] == "yuyv422"
    assert raw[-2] == "rawvideo"


@pytest.fixture
def hardware(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path)
    sess = app.state.session
    with TestClient(app) as client:
        assert client.get("/api/cameras/controls").status_code == 409
        for side in ("left", "right"):
            cam = WindowsCameraStream(side, "dshow:" + side, 640, 480, 20, "ffmpeg", side + "'$path")
            cam.control_id = "session-" + side
            monkeypatch.setattr(cam, "status", lambda c=cam: {"connected": True, "control_id": c.control_id})
            sess._cameras[side] = cam
        yield client, sess


def test_driver_read_edit_and_stale_connection(hardware, monkeypatch):
    client, sess = hardware
    calls = []

    def driver(script, timeout):
        assert "'$path" not in script
        data = re.search(r"FromBase64String\('(.+?)'\)", script)[1]
        calls.append(json.loads(base64.b64decode(data)))
        return json.dumps({"controls": {
            "left": {"Gain": {"value": 1 if len(calls) > 1 else 0}},
            "right": {"Gain": {"value": 0}},
        }})

    monkeypatch.setattr(controls, "run_powershell", driver)
    url = "/api/cameras/controls"
    data = client.get(url).json()
    assert data["labels"]["Gain"] == "增益"
    assert all(item["changes"] == [] for item in calls[0])
    changes = {"left": {"Gain": {"auto": False, "value": 1}}}
    payload = {"connection": data["connection"], "changes": changes}
    result = client.put(url, json=payload)
    assert result.status_code == 200
    assert result.json()["controls"]["left"]["Gain"]["value"] == 1
    assert calls[-1] == [
        {"side": "left", "path": "left'$path", "changes": [{"name": "Gain", "value": 1, "auto": False}]},
        {"side": "right", "path": "right'$path", "changes": []},
    ]
    sess._cameras["left"].control_id = "new"
    assert client.put(url, json=payload).status_code == 409
    assert len(calls) == 2


@pytest.mark.parametrize("changes", [
    {}, {"other": {}}, {"left": {}}, {"right": {"Other": {"value": 1, "auto": False}}},
    {"left": {"Gain": {"value": True, "auto": False}}},
    {"left": {"Gain": {"value": "2", "auto": False}}},
    {"left": {"Gain": {"value": 2, "auto": "false"}}},
    {"left": {"Gain": {"value": 2, "auto": False, "path": "wrong"}}},
])
def test_bad_control_rejected_before_powershell(monkeypatch, changes):
    monkeypatch.setattr(controls, "run_powershell", lambda *a, **kw: pytest.fail("unexpected write"))
    with pytest.raises(ValueError):
        controls.driver_controls({"left": "a", "right": "b"}, changes)


def test_invalid_range_and_unavailable_driver(hardware, monkeypatch):
    client, _ = hardware
    url = "/api/cameras/controls"
    payload = {"connection": {"left": "session-left", "right": "session-right"},
               "changes": {"left": {"Gain": {"auto": False, "value": -1}}}}
    monkeypatch.setattr(controls, "run_powershell", lambda *a, **kw: '{"error":"invalid left.Gain"}')
    res = client.put(url, json=payload)
    assert res.status_code == 400 and "增益" in res.json()["detail"]
    monkeypatch.setattr(controls, "run_powershell", lambda *a, **kw: None)
    assert client.get(url).status_code == 503


def test_invalid_capture_mode_keeps_current_session(hardware, monkeypatch):
    client, sess = hardware
    cam = sess._cameras["left"]
    monkeypatch.setattr("app.session.windows_cameras", lambda exe: {
        "dshow:a": ("a", "one"), "dshow:b": ("b", "two"),
    })
    monkeypatch.setattr("app.session.common_modes", lambda *args: [
        {"format": "yuyv422", "size": "640x480", "rates": [30]},
    ])
    body = {"left_device": "dshow:a", "right_device": "dshow:b",
            "capture_format": "yuyv422", "driver_fps": 60}
    assert client.post("/api/cameras/connect", json=body).status_code == 400
    assert sess._cameras["left"] is cam
    assert sess.get_config()["capture_format"] == "mjpeg"


@pytest.mark.parametrize("raw_ready", [False, True])
def test_yuy2_verified_before_saving_and_fallback(tmp_path, monkeypatch, raw_ready):
    from app.session import CalibrationSession, SessionError

    sess = CalibrationSession(root=tmp_path)
    monkeypatch.setattr("app.session.windows_cameras", lambda exe: {
        "dshow:a": ("a", "one"), "dshow:b": ("b", "two"),
    })
    monkeypatch.setattr("app.session.common_modes", lambda *args: [
        {"format": "yuyv422", "size": "640x480", "rates": [30]},
    ])
    monkeypatch.setattr("app.session.RAW_START_TIMEOUT_S", 0.01)
    monkeypatch.setattr(WindowsCameraStream, "start", lambda cam: cam._stop.clear())
    monkeypatch.setattr(WindowsCameraStream, "is_active", lambda cam: not cam._stop.is_set())
    monkeypatch.setattr(WindowsCameraStream, "status", lambda cam: {
        "connected": cam.capture_format == "mjpeg" or cam.side == "left" or raw_ready,
    })
    try:
        sess.connect({"left_device": "dshow:a", "right_device": "dshow:b"})
        if raw_ready:
            sess.connect({"capture_format": "yuyv422"})
        else:
            with pytest.raises(SessionError, match="MJPEG"):
                sess.connect({"capture_format": "yuyv422"})
        expected = "yuyv422" if raw_ready else "mjpeg"
        assert sess.get_config()["capture_format"] == expected
        assert all(cam.capture_format == expected and cam.is_active() for cam in sess._cameras.values())
    finally:
        sess.shutdown()
