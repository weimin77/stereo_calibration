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


def test_default_data_dir_frozen_falls_back_when_readonly(tmp_path, monkeypatch):
    exe = tmp_path / "readonly" / "StereoCalibration.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    exe.parent.chmod(0o500)
    try:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", str(exe))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        data_dir = config_mod._default_data_dir()
        assert data_dir == tmp_path / "local" / "StereoCalibration" / "data"
    finally:
        exe.parent.chmod(0o700)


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
