
import sys

from app.camera import (
    _indexed_devices,
    _is_wsl,
    _linux_video_devices,
    enumerate_devices,
)


def test_is_wsl_detects_env_and_proc_version(tmp_path):
    assert _is_wsl(env={"WSL_DISTRO_NAME": "Ubuntu"}, proc_version_path=tmp_path / "none") is True
    assert _is_wsl(env={"WSL_INTEROP": "/run/WSL/1_interop"}, proc_version_path=tmp_path / "none") is True
    wsl_proc = tmp_path / "wsl_version"
    wsl_proc.write_text("Linux version 6.6.0-microsoft-standard-WSL2 (root@x)", encoding="utf-8")
    assert _is_wsl(env={}, proc_version_path=wsl_proc) is True
    linux_proc = tmp_path / "linux_version"
    linux_proc.write_text("Linux version 6.8.0-45-generic (buildd@x)", encoding="utf-8")
    assert _is_wsl(env={}, proc_version_path=linux_proc) is False
    assert _is_wsl(env={}, proc_version_path=tmp_path / "missing") is False


def test_linux_video_devices_filters_metadata_nodes(tmp_path):
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    for num in (0, 1, 2, 4, 10):
        (dev_dir / f"video{num}").write_text("", encoding="utf-8")
    sys_root = tmp_path / "video4linux"
    expected = {
        0: ("0", "icspring camera"),
        1: ("0", "icspring camera"),
        2: ("1", "icspring camera"),  # metadata 节点
        4: ("0", "USB Camera"),
        10: ("0", ""),
    }
    for num, (index_val, name) in expected.items():
        d = sys_root / f"video{num}"
        d.mkdir(parents=True)
        (d / "index").write_text(index_val, encoding="utf-8")
        if name:
            (d / "name").write_text(name, encoding="utf-8")

    devices = _linux_video_devices(str(dev_dir / "video*"), sys_root)
    assert [d["id"] for d in devices] == ["0", "1", "4", "10"]
    assert devices[0]["label"] == "icspring camera (/dev/video0)"
    assert devices[2]["label"] == "USB Camera (/dev/video4)"
    assert devices[3]["label"] == "Video 10 (/dev/video10)"
    assert all(d["kind"] == "usb" for d in devices)


def test_linux_video_devices_empty(tmp_path):
    assert _linux_video_devices(str(tmp_path / "video*"), tmp_path) == []


def test_indexed_devices_lists_plain_indices():
    devices = _indexed_devices()
    # 恢复 6 个候选索引，且不使用 PnP 名称（名称顺序与 DirectShow 索引不保证一致）
    assert [d["id"] for d in devices] == ["0", "1", "2", "3", "4", "5"]
    assert devices[0]["label"] == "Camera 0"
    assert all(d["kind"] == "usb" for d in devices)


def test_enumerate_devices_excludes_virtual_and_returns_diagnostics():
    devices, diag = enumerate_devices()
    assert all(d["kind"] in {"usb", "dshow"} for d in devices)
    assert isinstance(diag, dict)
    assert {"platform", "is_wsl", "camera_count", "candidate_count", "pnp_cameras",
            "host_cameras", "hint"} <= set(diag)
    assert diag["candidate_count"] == len(devices)
    if sys.platform.startswith("linux"):
        assert diag["camera_count"] == len(devices)
        if not devices:
            assert diag["hint"]


def test_filter_camera_names_drops_scanners():
    from app.camera import _filter_camera_names

    lines = ["icspring camera", "  ", "EPSON Scanner", "平板扫描仪", "USB Camera"]
    assert _filter_camera_names(lines) == ["icspring camera", "USB Camera"]


def test_windows_names_cache_bypass(monkeypatch):
    import app.camera as cam

    calls = []

    def fake_powershell(script, timeout=4.0):
        calls.append(script)
        return "icspring camera\nicspring camera\n"

    monkeypatch.setattr(cam, "_run_powershell", fake_powershell)
    monkeypatch.setattr(cam, "_WIN_NAMES_CACHE", None)
    assert cam._windows_camera_names() == ["icspring camera", "icspring camera"]
    assert len(calls) == 1
    # 只枚举 Camera 类，不包含 Image 类（避免扫描仪等非视频设备混入）
    assert "-Class Camera " in calls[0]
    assert "Camera,Image" not in calls[0]
    # 默认走缓存
    cam._windows_camera_names()
    assert len(calls) == 1
    # 手动刷新绕过缓存
    cam._windows_camera_names(use_cache=False)
    assert len(calls) == 2


def test_windows_enumeration_uses_generic_indices_and_pnp_diagnostics(monkeypatch):
    import app.camera as cam

    monkeypatch.setattr(cam.sys, "platform", "win32")
    monkeypatch.setattr(cam, "_WIN_NAMES_CACHE", None)
    monkeypatch.setattr(cam, "_run_powershell", lambda script, timeout=4.0: "icspring camera\n")

    devices, diag = cam.enumerate_devices()
    usb = [d for d in devices if d["kind"] == "usb"]
    assert [d["id"] for d in usb] == ["0", "1", "2", "3", "4", "5"]
    # 名称不直接拼到索引标签上，只作为诊断信息
    assert all("icspring" not in d["label"] for d in usb)
    assert diag["camera_count"] == 1
    assert diag["pnp_cameras"] == ["icspring camera"]
    assert diag["candidate_count"] == 6

    # 枚举成功但为空：报告 0，而不是候选数量 6
    monkeypatch.setattr(cam, "_WIN_NAMES_CACHE", None)
    monkeypatch.setattr(cam, "_run_powershell", lambda script, timeout=4.0: "")
    _, diag_empty = cam.enumerate_devices()
    assert diag_empty["camera_count"] == 0
    assert diag_empty["candidate_count"] == 6

    # 枚举失败：数量未知
    monkeypatch.setattr(cam, "_WIN_NAMES_CACHE", None)
    monkeypatch.setattr(cam, "_run_powershell", lambda script, timeout=4.0: None)
    _, diag_fail = cam.enumerate_devices()
    assert diag_fail["camera_count"] is None
    assert diag_fail["candidate_count"] == 6


def test_wsl_only_lists_windows_directshow(monkeypatch):
    import app.camera as cam

    monkeypatch.setattr(cam.sys, "platform", "linux")
    monkeypatch.setattr(cam, "_is_wsl", lambda: True)
    monkeypatch.setattr(cam, "_linux_video_devices", lambda: [{"id": "0", "kind": "usb"}])
    monkeypatch.setattr(cam, "ffmpeg_path", lambda root: "ffmpeg.exe")
    monkeypatch.setattr(cam, "windows_cameras", lambda exe: {
        "dshow:1": ("Windows 1", "first"), "dshow:2": ("Windows 2", "second"),
    })
    devices, diag = cam.enumerate_devices(refresh=True)
    assert [d["id"] for d in devices] == ["dshow:1", "dshow:2"]
    assert diag["camera_count"] == diag["candidate_count"] == 2
    assert diag["hint"] is None

    monkeypatch.setattr(cam, "windows_cameras", lambda exe: {})
    devices, diag = cam.enumerate_devices()
    assert devices == []
    assert diag["hint"]
