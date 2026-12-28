import sys
from pathlib import Path

from app import config as config_mod
from app import server as server_mod


def test_static_dir_resolves_from_meipass(tmp_path, monkeypatch):
    packed = tmp_path / "app" / "static"
    packed.mkdir(parents=True)
    (packed / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert server_mod._resolve_static_dir() == packed


def test_static_dir_falls_back_to_source(monkeypatch):
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    resolved = server_mod._resolve_static_dir()
    assert (resolved / "index.html").is_file()
    assert resolved == Path(server_mod.__file__).resolve().parent / "static"


def test_default_data_dir_frozen_uses_exe_sibling_data(tmp_path, monkeypatch):
    exe = tmp_path / "StereoCalibration" / "StereoCalibration.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    data_dir = config_mod._default_data_dir()
    assert data_dir == exe.parent / "data"
    assert data_dir.is_dir()


def test_default_data_dir_frozen_falls_back_when_unwritable(tmp_path, monkeypatch):
    exe = tmp_path / "readonly" / "StereoCalibration.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    # 模拟 exe 同级目录无法创建探测文件（Windows 下 chmod 无法禁止目录写入，直接注入 PermissionError）
    def deny_mkstemp(*args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(config_mod.tempfile, "mkstemp", deny_mkstemp)
    data_dir = config_mod._default_data_dir()
    assert data_dir == tmp_path / "local" / "StereoCalibration" / "data"


def test_default_data_dir_probe_does_not_touch_existing_files(tmp_path, monkeypatch):
    exe = tmp_path / "StereoCalibration" / "StereoCalibration.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    data_dir = exe.parent / "data"
    data_dir.mkdir()
    existing = data_dir / ".write_test"
    existing.write_text("keep me", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    resolved = config_mod._default_data_dir()
    assert resolved == data_dir
    # 已有同名文件不被覆盖或删除，探测用的随机临时文件也已清理
    assert existing.read_text(encoding="utf-8") == "keep me"
    assert [p.name for p in data_dir.iterdir()] == [".write_test"]


def test_default_data_dir_source_layout(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    data_dir = config_mod._default_data_dir()
    assert data_dir.name == "data"
    assert data_dir.parent == config_mod.BASE_DIR


def test_free_port_returns_available_port():
    import socket

    from run import _free_port

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        busy_port = s.getsockname()[1]
        free = _free_port("127.0.0.1", busy_port)
        assert free != busy_port
        # 返回的端口可实际绑定
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
            s2.bind(("127.0.0.1", free))


def test_free_port_ipv6():
    import socket

    pytest = __import__("pytest")
    if not socket.has_ipv6:
        pytest.skip("IPv6 unavailable")
    from run import _free_port, _socket_family

    assert _socket_family("::1") == socket.AF_INET6
    assert _socket_family("127.0.0.1") == socket.AF_INET
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
            busy = s.getsockname()[1]
            free = _free_port("::1", busy)
            assert free != busy
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s2:
                s2.bind(("::1", free))
    except OSError:
        pytest.skip("IPv6 loopback unavailable")


def test_format_url_host():
    from run import _format_url_host

    assert _format_url_host("127.0.0.1") == "127.0.0.1"
    assert _format_url_host("0.0.0.0") == "127.0.0.1"
    assert _format_url_host("::") == "[::1]"
    assert _format_url_host("::1") == "[::1]"
    assert _format_url_host("fe80::1") == "[fe80::1]"


def test_browser_not_opened_without_ready_signal(monkeypatch):
    import threading

    import run as run_mod

    opened: list[str] = []
    monkeypatch.setattr(run_mod.webbrowser, "open", lambda url: opened.append(url) or True)
    event = threading.Event()
    assert run_mod._open_browser_after_ready(event, "http://127.0.0.1:8000", timeout=0.05) is False
    assert opened == []


def test_browser_opened_after_ready_signal(monkeypatch):
    import threading

    import run as run_mod

    opened: list[str] = []
    monkeypatch.setattr(run_mod.webbrowser, "open", lambda url: opened.append(url) or True)
    event = threading.Event()
    event.set()
    assert run_mod._open_browser_after_ready(event, "http://127.0.0.1:8000", timeout=1.0) is True
    assert opened == ["http://127.0.0.1:8000"]


def test_ready_event_not_set_when_port_bind_fails(tmp_path):
    import socket
    import threading

    import pytest
    import uvicorn

    from app.server import create_app
    from run import _create_server

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        app = create_app(data_dir=tmp_path / "busy")
        ready = threading.Event()
        server = _create_server(uvicorn, app, "127.0.0.1", port, ready)
        with pytest.raises(SystemExit):
            server.run()
        assert not server.started
        assert not ready.is_set()


def test_ready_event_set_after_successful_bind(tmp_path):
    import threading

    import uvicorn

    from app.server import create_app
    from run import _create_server, _free_port

    port = _free_port("127.0.0.1", 18000)
    app = create_app(data_dir=tmp_path / "ok")
    ready = threading.Event()
    server = _create_server(uvicorn, app, "127.0.0.1", port, ready)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert ready.wait(15.0), "服务器未在超时内成功监听"
        assert server.started
    finally:
        server.should_exit = True
        thread.join(10.0)


def test_portable_windows_uses_only_bundled_capture_and_physical_cameras(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.camera import enumerate_devices
    from app.imaging import library_path
    from app import windows_devices

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("STEREO_IMAGING_LIB", "external.dll")
    assert library_path() == tmp_path / "stereo_imaging.dll"
    missing, diag = enumerate_devices(root=tmp_path)
    assert not missing and "解压" in diag["hint"]
    exe = tmp_path / "ffmpeg.exe"
    exe.touch()

    def listing(args, **kwargs):
        assert args[0] == str(exe)
        return SimpleNamespace(stderr=(
            b'"same" (video)\r\n Alternative name "@device_pnp_usb#camera#a"\r\n'
            b'"software" (video)\r\n Alternative name "@device_sw_fake"\r\n'
            b'"same" (video)\r\n Alternative name "@device_pnp_usb#camera#b"\r\n'
        ))

    monkeypatch.setattr(windows_devices.subprocess, "run", listing)
    found, diag = enumerate_devices(root=tmp_path)
    assert len(found) == diag["camera_count"] == 2
    assert found[0]["id"] != found[1]["id"]
    assert all(item["kind"] == "dshow" and "same" in item["label"] for item in found)


def test_portable_pair_only_opens_known_or_unambiguous_devices(tmp_path, monkeypatch):
    from app import session

    sess = session.CalibrationSession(root=tmp_path)
    left, right = "dshow:a", "dshow:b"
    devices = {left: ("camera", "@device_pnp_usb#model#a")}
    monkeypatch.setattr(session, "ffmpeg_path", lambda root: "ffmpeg.exe")
    monkeypatch.setattr(session, "windows_cameras", lambda exe: devices)
    modes = []
    monkeypatch.setattr(session, "common_modes", lambda *args: modes)
    calls = []
    monkeypatch.setattr(sess, "connect", calls.append)
    sess.connect_portable_pair()
    devices[right] = ("camera", "@device_pnp_usb#different#b")
    sess.connect_portable_pair()
    devices[right] = ("camera", "@device_pnp_usb#model#b")
    sess.connect_portable_pair()
    modes.extend([{"format": "yuyv422", "size": "640x480"}, {"format": "mjpeg", "size": "800x600"}])
    devices["dshow:third"] = ("other", "@device_pnp_usb#other#c")
    sess.connect_portable_pair()
    assert not calls
    del devices["dshow:third"]
    sess.connect_portable_pair()
    assert calls.pop() == {"left_device": left, "right_device": right, "width": 800, "height": 600,
                           "capture_format": "mjpeg", "driver_fps": 0}
    sess.config_store.update({"left_device": right, "right_device": left})
    sess.connect_portable_pair()
    assert calls.pop() == {"left_device": right, "right_device": left}
    del devices[right]
    devices["dshow:replacement"] = ("camera", "@device_pnp_usb#model#c")
    sess.connect_portable_pair()
    assert not calls


def test_portable_calibration_without_images_and_local_override(tmp_path, monkeypatch):
    from app import session
    from app.calibration import save_result
    from app.imaging import Imaging

    original = {"created_at": 1, "image_size": [1920, 1080], "T": [[41], [0], [0]],
                "K_left": [], "R": [], "board": {"cols": 11, "rows": 8, "square_size_mm": 6},
                "samples_used": ["s0012"]}
    optimized = dict(original, T=[[40.9], [0], [0]])
    preset = {"settings": {"width": 1920, "height": 1080, "board_cols": 11, "board_rows": 8,
                           "square_size_mm": 6},
              "result": original, "precision": {"result": optimized, "report": {"used": True}}}
    monkeypatch.setattr(session, "bundled_rig", lambda: preset)
    s = session.CalibrationSession(root=tmp_path)
    assert s.get_config()["width"] == 1920
    assert s.get_config()["left_device"] == "0"
    assert not s.store.count() and not s.get_calibration()["stale"]
    assert s.status()["bundled_calibration"]["reversed"]
    loaded = s.get_calibration()["result"]
    assert loaded["samples_used"] == original["samples_used"]
    pair, report = Imaging()._precision_pair(s, None, (loaded, None))
    assert pair[0] == optimized and report["used"]
    s.update_config({"fps": 45})
    save_result(dict(original, created_at=2, samples_used=[]), s.results_dir)
    reopened = session.CalibrationSession(root=tmp_path)
    assert reopened.get_config()["fps"] == 45
    assert reopened.status()["bundled_calibration"] is None
    assert reopened.get_calibration()["result"]["created_at"] == 2
    assert reopened.bundled_precision is None


def test_precalibrated_pair_uses_exact_resolution_and_verifies_order(tmp_path, monkeypatch):
    from app import session

    s = session.CalibrationSession(root=tmp_path)
    s._calib["result"] = {"image_size": [1920, 1080], "bundled": True}
    devices = {f"dshow:{key}": ("same", f"@device_pnp_usb#model#{key}") for key in ("a", "b")}
    modes = [{"size": "640x480", "format": "mjpeg"}]
    monkeypatch.setattr(session, "ffmpeg_path", lambda root: "ffmpeg.exe")
    monkeypatch.setattr(session, "windows_cameras", lambda exe: devices)
    monkeypatch.setattr(session, "common_modes", lambda *args: modes)
    calls = []
    monkeypatch.setattr(s, "connect", calls.append)
    checked = []
    monkeypatch.setattr(s, "_verify_portable_order", lambda *args: checked.append(args))
    s.connect_portable_pair()
    assert not calls
    modes.append({"size": "1920x1080", "format": "mjpeg"})
    s.connect_portable_pair()
    assert (calls[0]["width"], calls[0]["height"]) == (1920, 1080)
    assert checked[0][:2] == tuple(devices)


def test_portable_order_check_handles_reversed_inputs_and_low_texture():
    import numpy as np

    from app.portable import check_capture_order

    k = [[480., 0., 319.5], [0., 480., 239.5], [0., 0., 1.]]
    result = {"K_left": k, "K_right": k, "R": np.eye(3), "T": [[40.], [0.], [0.]],
              "D_left": [0.] * 5, "D_right": [0.] * 5, "rectify_alpha": 0, "image_size": [640, 480]}
    first = np.random.default_rng(42).integers(256, size=(480, 640, 3), dtype=np.uint8)
    second = np.zeros_like(first)
    assert check_capture_order(result, first, second) is None
    second[:, 36:] = first[:, :-36]
    assert check_capture_order(result, first, second) == "direct"
    assert check_capture_order(result, second, first) == "reverse"
