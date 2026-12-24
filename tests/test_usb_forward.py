import json

import pytest

from app import usb_forward as uf
from app.usb_forward import (
    UsbForwardError,
    UsbForwardManager,
    UsbipdDevice,
    looks_like_camera,
    parse_usbipd_list,
)

SAMPLE_EN = """Connected:
BUSID  VID:PID    DEVICE                                                        STATE
1-4    056d:00b9  USB Input Device                                              Not shared
1-14   0bda:4853  Realtek Bluetooth Adapter                                     Not shared
2-1    32e6:9251  icspring camera                                               Not shared
2-2    32e6:9251  icspring camera                                               Attached

Persisted:
GUID                                  DEVICE
0f4f8d25-46e1-4063-bf9c-760c904e1382  Remote NDIS based Internet Sharing Device, ADB Interface
"""

SAMPLE_ZH = """已连接:
BUSID  VID:PID    设备                                                                    状态
1-4    056d:00b9  USB 输入设备                                                            未共享
2-1    32e6:9251  icspring camera                                                         已共享
2-2    32e6:9251  icspring camera                                                         已附加

已持久化:
GUID                                  DEVICE
ae10b81e-3ae2-4c11-87a7-ab8e4ebb7a4e  Intel(R) RealSense(TM) Depth Camera 405
"""


def test_parse_usbipd_list_english():
    devs = parse_usbipd_list(SAMPLE_EN)
    assert [d.busid for d in devs] == ["1-4", "1-14", "2-1", "2-2"]
    second = next(d for d in devs if d.busid == "2-1")
    assert second.description == "icspring camera"
    assert second.vidpid == "32e6:9251"
    assert second.is_camera is True
    assert second.shared is False and second.attached is False

    attached = next(d for d in devs if d.busid == "2-2")
    assert attached.attached is True
    assert attached.shared is True

    keyboard = next(d for d in devs if d.busid == "1-4")
    assert keyboard.is_camera is False

    bluetooth = next(d for d in devs if d.busid == "1-14")
    assert bluetooth.is_camera is False
    assert bluetooth.to_dict()["device_id"] == "usbip:1-14"


def test_parse_usbipd_list_chinese():
    devs = parse_usbipd_list(SAMPLE_ZH)
    by_id = {d.busid: d for d in devs}
    assert set(by_id) == {"1-4", "2-1", "2-2"}
    assert by_id["2-1"].shared is True and by_id["2-1"].attached is False
    assert by_id["2-2"].attached is True
    assert by_id["2-1"].is_camera is True
    assert by_id["1-4"].is_camera is False
    assert by_id["2-1"].description == "icspring camera"


def test_parse_usbipd_list_ignores_persisted_and_garbage():
    assert parse_usbipd_list("Connected:\nBUSID VID:PID DEVICE STATE\n") == []
    assert parse_usbipd_list("") == []
    assert parse_usbipd_list("Persisted:\n0f4f8d25-...  Remote NDIS\n") == []


@pytest.mark.parametrize("desc,vidpid,expected", [
    ("icspring camera", "32e6:9251", True),
    ("USB Camera", "1234:5678", True),
    ("Integrated Webcam", "0000:0000", True),
    ("HD 摄像头", "0000:0000", True),
    ("Realtek Bluetooth Adapter", "0bda:4853", False),
    ("USB Input Device", "046d:c52b", False),
    ("USB 输入设备", "056d:00b9", False),
    ("EPSON Scanner", "04b8:0001", False),
    ("USB Audio Device", "1234:5678", False),
    ("Unknown device", "32e6:9251", True),     # 厂商 ID 属于相机厂商
    ("Unknown device", "dead:beef", False),
])
def test_looks_like_camera(desc, vidpid, expected):
    assert looks_like_camera(desc, vidpid) is expected


def test_capture_video_nodes_filters_metadata_and_stale(tmp_path):
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    for num in (0, 1, 2, 3):
        (dev_dir / f"video{num}").write_text("", encoding="utf-8")
    sys_root = tmp_path / "video4linux"
    # video0/1 为同一相机：index 0 采集节点 + index 1 metadata 节点
    for num, index, name, vid in ((0, "0", "icspring camera", "32e6:9251"), (1, "1", "icspring camera", "32e6:9251")):
        d = sys_root / f"video{num}"
        d.mkdir(parents=True)
        (d / "index").write_text(index, encoding="utf-8")
        (d / "name").write_text(name, encoding="utf-8")
        usb = d / "device"
        usb.mkdir(parents=True)
        (usb / "idVendor").write_text("32e6", encoding="utf-8")
        (usb / "idProduct").write_text("9251", encoding="utf-8")
    # video2 是残留节点（sysfs 已不存在）；video3 无 name 且无 device
    d3 = sys_root / "video3"
    d3.mkdir(parents=True)
    (d3 / "index").write_text("0", encoding="utf-8")

    nodes = uf.capture_video_nodes(str(dev_dir / "video*"), sys_root)
    assert list(nodes) == ["0"]
    assert nodes["0"]["name"] == "icspring camera"
    assert nodes["0"]["vidpid"] == "32e6:9251"


class FakeUsbipdClient:
    """可编程的假 usbipd，模拟设备状态变化与节点出现。"""

    def __init__(self, monkeypatch, initial: list[UsbipdDevice]):
        self.devices = {d.busid: d for d in initial}
        self.calls: list[tuple] = []
        self.nodes: dict[str, dict] = {}
        self.attach_delay = False

    def list_devices(self) -> list[UsbipdDevice]:
        self.calls.append(("list",))
        return [UsbipdDevice(**{**d.__dict__}) for d in self.devices.values()]

    def bind(self, busid: str) -> None:
        self.calls.append(("bind", busid))
        self.devices[busid].shared = True

    def attach(self, busid: str) -> None:
        self.calls.append(("attach", busid))
        dev = self.devices[busid]
        dev.shared = True
        dev.attached = True
        if not self.attach_delay:
            # 模拟内核创建 /dev/videoN 采集节点
            vid = str(len(self.nodes) * 2)
            self.nodes[vid] = {
                "video": vid, "device": f"/dev/video{vid}",
                "name": dev.description, "vidpid": dev.vidpid, "sys_device": "",
            }

    def detach(self, busid: str) -> None:
        self.calls.append(("detach", busid))
        dev = self.devices[busid]
        dev.attached = False
        self.nodes = {k: v for k, v in self.nodes.items()
                      if not (v["vidpid"] == dev.vidpid and k == dev.__dict__.get("_mapped", k))}
        # 简化：移除最后一个新增节点
        if self.nodes:
            self.nodes.pop(sorted(self.nodes, key=int)[-1])


def make_camera(busid="2-1", vidpid="32e6:9251", desc="icspring camera", shared=False, attached=False):
    return UsbipdDevice(busid=busid, vidpid=vidpid, description=desc, state="Not shared",
                        shared=shared, attached=attached, is_camera=True)


@pytest.fixture
def wsl_env(monkeypatch):
    """模拟 WSL + usbipd 可用环境。"""
    monkeypatch.setattr(uf, "is_wsl", lambda *a, **k: True)
    monkeypatch.setattr(uf, "ensure_vhci_module", lambda: None)
    monkeypatch.setattr(uf, "vhci_loaded", lambda: True)
    monkeypatch.setattr(uf, "invalidate_windows_devices", lambda: None)


def _make_manager(tmp_path, client, monkeypatch):
    mgr = UsbForwardManager(tmp_path, usbipd_path="/fake/usbipd")
    monkeypatch.setattr(mgr, "_client", lambda: client)
    monkeypatch.setattr(uf, "capture_video_nodes", lambda: {k: dict(v) for k, v in client.nodes.items()})
    monkeypatch.setattr(uf, "windows_devices", lambda force=False: client.list_devices())
    return mgr


def test_attach_binds_attaches_and_maps_video_node(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera()])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    entry = mgr.attach("2-1")
    assert entry["video"] == "0"
    assert ("bind", "2-1") in client.calls
    assert ("attach", "2-1") in client.calls
    assert mgr.mappings["2-1"]["video"] == "0"
    saved = json.loads((tmp_path / "usb_forward.json").read_text(encoding="utf-8"))
    assert saved["mappings"]["2-1"]["video"] == "0"


def test_attach_already_shared_skips_bind(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera(shared=True)])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    mgr.attach("2-1")
    assert ("bind", "2-1") not in client.calls


def test_attach_rejects_non_camera_and_bad_busid(tmp_path, monkeypatch, wsl_env):
    other = UsbipdDevice(busid="1-14", vidpid="0bda:4853", description="Realtek Bluetooth Adapter",
                         state="Not shared", shared=False, attached=False, is_camera=False)
    client = FakeUsbipdClient(monkeypatch, [other, make_camera()])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    with pytest.raises(UsbForwardError, match="不是相机类设备"):
        mgr.attach("1-14")
    assert ("attach", "1-14") not in client.calls
    with pytest.raises(UsbForwardError, match="无效的 USB BUSID"):
        mgr.attach("../etc")
    with pytest.raises(UsbForwardError, match="未找到 USB 设备 9-9"):
        mgr.attach("9-9")


def test_attach_is_idempotent(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera()])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    first = mgr.attach("2-1")
    second = mgr.attach("2-1")
    assert first == second
    assert client.calls.count(("attach", "2-1")) == 1
    assert client.calls.count(("bind", "2-1")) == 1


def test_attach_timeout_without_new_nodes_errors(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera()])
    client.attach_delay = True
    mgr = _make_manager(tmp_path, client, monkeypatch)
    monkeypatch.setattr(mgr, "_wait_new_nodes", lambda before, timeout=15.0: set())
    with pytest.raises(UsbForwardError, match="未发现新的 /dev/video"):
        mgr.attach("2-1")


def test_reconcile_maps_already_attached_camera_by_vidpid(tmp_path, monkeypatch, wsl_env):
    attached = make_camera(attached=True, shared=True)
    other_attached = make_camera(busid="2-2", vidpid="1234:5678", desc="Other Camera", attached=True, shared=True)
    client = FakeUsbipdClient(monkeypatch, [attached, other_attached])
    client.nodes = {
        "0": {"video": "0", "device": "/dev/video0", "name": "icspring camera", "vidpid": "32e6:9251", "sys_device": ""},
        "2": {"video": "2", "device": "/dev/video2", "name": "Other Camera", "vidpid": "1234:5678", "sys_device": ""},
    }
    mgr = _make_manager(tmp_path, client, monkeypatch)
    mappings = mgr.reconcile(client.list_devices())
    assert mappings["2-1"]["video"] == "0"
    assert mappings["2-2"]["video"] == "2"


def test_resolve_device_returns_video_index_and_recovers_stale_mapping(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera()])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    assert mgr.resolve_device("2-1") == "0"

    # 映射仍指向已消失的节点：重新附加并刷新映射
    client.nodes.clear()
    client.devices["2-1"].attached = False

    def attach_again(busid):
        FakeUsbipdClient.attach(client, busid)
        # 重新附加后旧节点编号消失，新节点为 4
        client.nodes.pop("0", None)
        client.nodes["4"] = {"video": "4", "device": "/dev/video4", "name": "icspring camera",
                             "vidpid": "32e6:9251", "sys_device": ""}

    client.attach = attach_again
    monkeypatch.setattr(uf, "capture_video_nodes", lambda: {k: dict(v) for k, v in client.nodes.items()})
    assert mgr.resolve_device("2-1") == "4"
    assert mgr.mappings["2-1"]["video"] == "4"


def test_detach_removes_mapping_and_returns_device(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera()])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    mgr.attach("2-1")
    assert "2-1" in mgr.mappings
    monkeypatch.setattr(mgr, "_wait_nodes_gone", lambda videos, timeout=5.0: None)
    mgr.detach("2-1")
    assert ("detach", "2-1") in client.calls
    assert "2-1" not in mgr.mappings
    assert client.devices["2-1"].attached is False


def test_detach_owned_only_returns_attached_by_this_session(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera("2-1"), make_camera("2-2", shared=True, attached=True)])
    mgr = _make_manager(tmp_path, client, monkeypatch)
    client.nodes["0"] = {"video": "0", "device": "/dev/video0", "name": "icspring camera",
                         "vidpid": "32e6:9251", "sys_device": ""}
    mgr.attach("2-1")  # 由本次会话转发
    mgr.reconcile(client.list_devices())  # 2-2 是外部已附加
    monkeypatch.setattr(mgr, "_wait_nodes_gone", lambda videos, timeout=5.0: None)
    mgr.detach_owned()
    assert ("detach", "2-1") in client.calls
    assert ("detach", "2-2") not in client.calls
    assert client.devices["2-2"].attached is True


def test_status_not_wsl_reports_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(uf, "is_wsl", lambda *a, **k: False)
    mgr = UsbForwardManager(tmp_path)
    st = mgr.status()
    assert st["is_wsl"] is False and st["available"] is False
    assert "无需 USB 转发" in st["instructions"]


def test_status_wsl_without_usbipd(tmp_path, monkeypatch, wsl_env, no_usbipd=None):
    monkeypatch.setattr(uf, "find_usbipd", lambda: None)
    mgr = UsbForwardManager(tmp_path)
    st = mgr.status()
    assert st["is_wsl"] is True and st["available"] is False
    assert "usbipd-win" in st["instructions"]


def test_status_wsl_lists_cameras_and_mappings(tmp_path, monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [make_camera(), make_camera("2-2", attached=True, shared=True)])
    client.nodes["2"] = {"video": "2", "device": "/dev/video2", "name": "icspring camera",
                         "vidpid": "32e6:9251", "sys_device": ""}
    monkeypatch.setattr(uf, "find_usbipd", lambda: "/fake/usbipd")
    monkeypatch.setattr(uf, "windows_devices", lambda force=False: client.list_devices())
    monkeypatch.setattr(uf, "capture_video_nodes", lambda: {k: dict(v) for k, v in client.nodes.items()})
    monkeypatch.setattr(uf, "vhci_loaded", lambda: True)
    mgr = UsbForwardManager(tmp_path)
    monkeypatch.setattr(mgr, "_client", lambda: client)
    st = mgr.status()
    assert st["available"] is True
    by_id = {d["busid"]: d for d in st["devices"]}
    assert by_id["2-2"]["video"] == "2"
    assert by_id["2-1"]["video"] is None
    assert st["mappings"]["2-2"]["video"] == "2"
    assert {n["id"] for n in st["video_nodes"]} == {"2"}


def test_camera_candidates_lists_unattached_cameras_only(monkeypatch, wsl_env):
    client = FakeUsbipdClient(monkeypatch, [
        make_camera(),
        make_camera("2-2", attached=True, shared=True),
        UsbipdDevice(busid="1-1", vidpid="0bda:4853", description="Bluetooth", state="Not shared",
                     shared=False, attached=False, is_camera=False),
    ])
    monkeypatch.setattr(uf, "windows_devices", lambda force=False: client.list_devices())
    mgr = UsbForwardManager(path=None) if False else UsbForwardManager.__new__(UsbForwardManager)
    cands = mgr.camera_candidates()
    assert [c["id"] for c in cands] == ["usbip:2-1"]
    assert cands[0]["kind"] == "usbip"
    assert "USB 转发" in cands[0]["label"]


def test_camera_candidates_returns_empty_when_usbipd_unavailable(monkeypatch, wsl_env):
    def boom(force=False):
        raise UsbForwardError("no usbipd")
    monkeypatch.setattr(uf, "windows_devices", boom)
    mgr = UsbForwardManager.__new__(UsbForwardManager)
    assert mgr.camera_candidates() == []


def test_session_connect_resolves_usbip_devices(tmp_path, monkeypatch, wsl_env):
    from app.session import CalibrationSession, SessionError

    sess = CalibrationSession(root=tmp_path)
    resolved = {}

    def fake_resolve(busid):
        resolved[busid] = "0" if busid == "2-1" else "2"
        return resolved[busid]

    monkeypatch.setattr(sess.usb_forward, "resolve_device", fake_resolve)
    started = []

    class FakeStream:
        def __init__(self, side, device, width, height, fps):
            self.side, self.device = side, device
            started.append((side, device))
            self._active = True
        def start(self):
            pass
        def stop(self):
            self._active = False
        def is_active(self):
            return self._active
        def status(self):
            return {"side": self.side, "device": self.device, "kind": "usb", "state": "connected",
                    "connected": True, "width": 640, "height": 480, "fps": 1.0,
                    "requested_width": 640, "requested_height": 480, "requested_fps": 30,
                    "error": None, "warning": None, "frame_age_ms": 0.0}
        def latest(self):
            return None

    monkeypatch.setattr("app.session.CameraStream", FakeStream)
    try:
        st = sess.connect({
            "left_device": "usbip:2-1", "right_device": "usbip:2-2",
            "width": 640, "height": 480, "fps": 30,
        })
        assert started == [("left", "0"), ("right", "2")]
        assert st["cameras"]["left"]["connected"] is True
        assert sess.get_config()["left_device"] == "usbip:2-1"

        # resolve 失败时不改变当前连接
        def fail(busid):
            raise UsbForwardError("UAC 被取消")
        monkeypatch.setattr(sess.usb_forward, "resolve_device", fail)
        with pytest.raises(SessionError) as exc:
            sess.connect({"left_device": "usbip:2-1", "right_device": "usbip:2-2"})
        assert exc.value.code == 409
        assert "UAC" in exc.value.message
        assert sess.status()["cameras"]["left"]["connected"] is True

        # 两个 usbip 设备解析到同一节点时应拒绝
        monkeypatch.setattr(sess.usb_forward, "resolve_device", lambda busid: "0")
        with pytest.raises(SessionError, match="同一个设备"):
            sess.connect({"left_device": "usbip:2-1", "right_device": "usbip:2-2"})
    finally:
        sess.shutdown()


def test_session_shutdown_detaches_owned_forwarded_devices(tmp_path, monkeypatch, wsl_env):
    from app.session import CalibrationSession

    sess = CalibrationSession(root=tmp_path)
    detached = []
    monkeypatch.setattr(sess.usb_forward, "detach_owned", lambda: detached.append(True))
    sess.start()
    sess.shutdown()
    assert detached == [True]
