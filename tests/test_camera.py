
from app.camera import (
    VIRTUAL_DEVICES,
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


def test_indexed_devices_uses_pnp_names_or_fallback():
    named = _indexed_devices(["icspring camera", "icspring camera"])
    assert [d["id"] for d in named] == ["0", "1"]
    assert named[0]["label"] == "icspring camera (Camera 0)"
    fallback = _indexed_devices(None, fallback_count=3)
    assert [d["id"] for d in fallback] == ["0", "1", "2"]
    assert fallback[2]["label"] == "Camera 2"


def test_enumerate_devices_always_contains_virtual_and_diagnostics():
    devices, diag = enumerate_devices()
    ids = [d["id"] for d in devices]
    assert [d["id"] for d in VIRTUAL_DEVICES if d["id"] in ids] == ["virtual:left", "virtual:right"]
    assert isinstance(diag, dict)
    assert {"platform", "is_wsl", "camera_count", "host_cameras", "hint"} <= set(diag)
    usb_count = len([d for d in devices if d["kind"] == "usb"])
    assert diag["camera_count"] == usb_count
    # 没有任何 USB 相机时必须给出排查提示，而不是静默返回虚拟相机
    if usb_count == 0:
        assert diag["hint"]
