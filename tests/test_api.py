import json
import time

import pytest
from fastapi.testclient import TestClient

from app.server import create_app
from tests.conftest import wait_until


@pytest.fixture
def client(tmp_path):
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as c:
        yield c


def wait_api(client, predicate, timeout=12.0):
    def _check():
        data = client.get("/api/status").json()
        return data if predicate(data) else None

    return wait_until(_check, timeout=timeout, interval=0.05)


def connect_virtual_api(client, **overrides):
    payload = {"left_device": "virtual:left", "right_device": "virtual:right",
               "width": 640, "height": 480, "fps": 20, "board_cols": 9, "board_rows": 6,
               "square_size_mm": 25.0, **overrides}
    res = client.post("/api/cameras/connect", json=payload)
    assert res.status_code == 200
    ready = wait_api(client, lambda st: st["pair"]["ready"])
    assert ready, client.get("/api/status").json()
    return ready


def test_index_and_static(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "双目相机标定工作台" in res.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_devices_and_config(client):
    data = client.get("/api/devices").json()
    devices = data["devices"]
    assert any(d["id"] == "virtual:left" for d in devices)
    assert isinstance(data["diagnostics"], dict)
    assert {"platform", "is_wsl", "camera_count", "candidate_count", "pnp_cameras",
            "host_cameras", "hint"} <= set(data["diagnostics"])
    # refresh 查询参数可用于手动刷新
    assert client.get("/api/devices?refresh=1").status_code == 200

    cfg = client.get("/api/config").json()["config"]
    assert cfg["board_cols"] == 9 and cfg["width"] == 640

    res = client.put("/api/config", json={"board_cols": 7})
    assert res.status_code == 200
    assert res.json()["config"]["board_cols"] == 7

    res = client.put("/api/config", json={"board_cols": 1})
    assert res.status_code == 400
    assert "内角点列数" in res.json()["detail"]

    res = client.put("/api/config", json={"unknown": 1})
    assert res.status_code == 400

    res = client.put("/api/config", json={"left_device": "0", "right_device": "0"})
    assert res.status_code == 400
    assert "同一个设备" in res.json()["detail"]

    res = client.put("/api/config", json={"width": 641, "height": 480})
    assert res.status_code == 400
    assert "偶数" in res.json()["detail"]


def test_devices_list_and_diagnostics_same_enumeration(client, monkeypatch):
    import app.session as session_mod

    calls = {"n": 0}

    def fake_enum(refresh=False):
        calls["n"] += 1
        count = 2 if calls["n"] % 2 else 5
        devices = [{"id": str(i), "label": f"Camera {i}", "kind": "usb"} for i in range(count)]
        devices += [{"id": "virtual:left", "label": "虚拟左相机", "kind": "virtual"}]
        diag = {
            "platform": "win32", "is_wsl": False, "camera_count": count,
            "candidate_count": count, "pnp_cameras": ["x"] * count,
            "host_cameras": None, "hint": None, "marker": calls["n"],
        }
        return devices, diag

    monkeypatch.setattr(session_mod, "enumerate_devices", fake_enum)
    for _ in range(6):
        res = client.get("/api/devices?refresh=1").json()
        usb = [d for d in res["devices"] if d["kind"] == "usb"]
        # 返回的设备列表与诊断信息必须来自同一次枚举
        assert res["diagnostics"]["candidate_count"] == len(usb)
        assert res["diagnostics"]["camera_count"] == len(usb)


def test_status_idle(client):
    st = client.get("/api/status").json()
    assert st["both_connected"] is False
    assert st["calibration"]["state"] == "idle"
    assert st["detection"]["left"]["expected"] == 54
    assert st["samples"]["count"] == 0


def test_connect_capture_and_disconnect_api(client):
    st = connect_virtual_api(client)
    assert st["detection"]["left"]["ok"] is True
    assert st["detection"]["right"]["ok"] is True
    assert st["pair"]["sync_diff_ms"] == 0.0

    # 已连接时拒绝修改相机参数
    res = client.put("/api/config", json={"width": 800, "height": 600})
    assert res.status_code == 409

    res = client.post("/api/capture")
    assert res.status_code == 200
    body = res.json()
    assert body["sample"]["id"] == "s0001"
    assert body["sample"]["left_corners"] == 54

    samples = client.get("/api/samples").json()
    assert samples["count"] == 1
    sid = samples["samples"][0]["id"]
    img = client.get(f"/api/samples/{sid}/image/left")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/jpeg"
    img_full = client.get(f"/api/samples/{sid}/image/left?full=1")
    assert img_full.status_code == 200
    assert client.get("/api/samples/nope/image/left").status_code == 404
    assert client.get(f"/api/samples/{sid}/image/up").status_code == 400

    res = client.post("/api/auto_capture", json={"enabled": True, "interval_ms": 200})
    assert res.status_code == 200
    assert res.json()["auto_capture"]["enabled"] is True
    got = wait_until(lambda: client.get("/api/samples").json()["count"] >= 2, timeout=15.0)
    assert got
    res = client.post("/api/auto_capture", json={"enabled": False})
    assert res.json()["auto_capture"]["enabled"] is False
    assert client.post("/api/auto_capture", json={}).status_code == 400

    res = client.delete(f"/api/samples/{sid}")
    assert res.status_code == 200
    assert res.json()["deleted"] == sid
    assert client.delete(f"/api/samples/{sid}").status_code == 404

    res = client.delete("/api/samples")
    assert res.status_code == 200
    assert client.get("/api/samples").json()["count"] == 0

    res = client.post("/api/cameras/disconnect")
    assert res.status_code == 200
    assert client.get("/api/status").json()["any_active"] is False

    # 断开后采集返回 409
    res = client.post("/api/capture")
    assert res.status_code == 409
    assert "连接" in res.json()["detail"]


def test_capture_unknown_device_reports_error(client):
    res = client.post("/api/cameras/connect", json={"left_device": "virtual:left",
                                                    "right_device": "999", "width": 640,
                                                    "height": 480, "fps": 20})
    assert res.status_code == 200
    st = wait_api(client, lambda s: s["cameras"]["left"]["connected"]
                  and s["cameras"]["right"]["state"] == "reconnecting")
    assert st is not None
    assert "无法打开相机" in st["cameras"]["right"]["error"]
    assert client.post("/api/capture").status_code == 409
    client.post("/api/cameras/disconnect")


def test_calibration_api_flow(client):
    # 无样本时标定返回 400
    res = client.post("/api/calibrate", json={})
    assert res.status_code == 400
    assert "样本不足" in res.json()["detail"]

    connect_virtual_api(client)
    for _ in range(6):
        res = client.post("/api/capture")
        assert res.status_code == 200, res.text
        time.sleep(0.1)

    assert client.post("/api/calibrate", json={"bad": 1}).status_code == 400
    res = client.post("/api/calibrate", json={"fix_intrinsics": True, "alpha": 0.0})
    assert res.status_code == 200
    assert res.json()["state"] == "running"

    done = wait_until(
        lambda: client.get("/api/calibration").json()["state"] in ("done", "error"), timeout=25.0)
    assert done
    cal = client.get("/api/calibration").json()
    assert cal["state"] == "done", cal["error"]
    result = cal["result"]
    assert result["rms_mono_left"] < 1.0
    assert result["rms_stereo"] < 1.0
    assert cal["stale"] is False

    st = client.get("/api/status").json()
    assert st["calibration"]["state"] == "done"
    assert st["calibration"]["stale"] is False
    assert st["calibration"]["summary"]["created_at"] == result["created_at"]

    info = client.get("/api/calibration/rectified-info?alpha=0")
    assert info.status_code == 200
    epi = info.json()["info"]["epipolar"]
    assert epi["detected"] is True
    assert epi["after_mean_px"] < 0.6

    img = client.get("/api/calibration/rectified/left?alpha=0")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    img_r = client.get("/api/calibration/rectified/right?alpha=0.4")
    assert img_r.status_code == 200
    assert client.get("/api/calibration/rectified/up").status_code == 400
    assert client.get("/api/calibration/rectified-info?sample_id=nope").status_code == 404

    export_json = client.get("/api/calibration/export?format=json")
    assert export_json.status_code == 200
    assert "attachment" in export_json.headers["content-disposition"]
    assert json.loads(export_json.text)["rms_stereo"] == result["rms_stereo"]

    export_yaml = client.get("/api/calibration/export?format=yaml")
    assert export_yaml.status_code == 200
    assert "K_left" in export_yaml.text and "P2" in export_yaml.text
    assert client.get("/api/calibration/export?format=xml").status_code == 400

    # 删除样本后结果过期
    used = result["samples_used"][0]
    assert client.delete(f"/api/samples/{used}").status_code == 200
    assert client.get("/api/calibration").json()["stale"] is True
    assert client.get("/api/status").json()["calibration"]["stale"] is True


def test_stream_endpoint_serves_mjpeg(client):
    assert client.get("/api/stream/up").status_code == 400
    connect_virtual_api(client)
    # 流不会自行结束，读取一部分数据后关闭连接
    with client.stream("GET", "/api/stream/left") as res:
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("multipart/x-mixed-replace")
        chunk = b""
        for part in res.iter_bytes():
            chunk += part
            if b"\xff\xd8" in chunk and b"--frame" in chunk:
                break
        assert b"--frame" in chunk and b"image/jpeg" in chunk
    client.post("/api/cameras/disconnect")


def test_demo_mode_auto_connects(tmp_path):
    app = create_app(data_dir=tmp_path, demo=True)
    with TestClient(app) as c:
        ready = wait_api(c, lambda st: st["pair"]["ready"])
        assert ready is not None
        assert ready["cameras"]["left"]["kind"] == "virtual"
        assert ready["config"]["left_device"] == "virtual:left"


def test_usb_forward_endpoints(client, monkeypatch):

    sess = client.app.state.session
    calls = []

    def fake_status(force=False):
        return {"is_wsl": True, "available": True, "devices": [], "mappings": {}, "refresh": force}

    monkeypatch.setattr(sess.usb_forward, "status", fake_status)
    monkeypatch.setattr(sess.usb_forward, "attach", lambda busid: calls.append(("attach", busid)) or {"video": "0"})
    monkeypatch.setattr(sess.usb_forward, "detach", lambda busid: calls.append(("detach", busid)))

    res = client.get("/api/usb_forward")
    assert res.status_code == 200 and res.json()["is_wsl"] is True
    monkeypatch.setattr(sess.usb_forward, "status", lambda force=False: fake_status(force=force))
    assert client.get("/api/usb_forward?refresh=1").json()["refresh"] is True

    res = client.post("/api/usb_forward/attach", json={"busid": "2-1"})
    assert res.status_code == 200
    assert res.json()["attached"] == "2-1"
    assert res.json()["mapping"] == {"video": "0"}

    res = client.post("/api/usb_forward/detach", json={"busid": "2-1"})
    assert res.status_code == 200
    assert res.json()["detached"] == "2-1"
    assert calls == [("attach", "2-1"), ("detach", "2-1")]

    assert client.post("/api/usb_forward/attach", json={}).status_code == 400
    assert client.post("/api/usb_forward/detach", json={"busid": "  "}).status_code == 400
