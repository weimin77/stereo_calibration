import io
import json
import re
import zipfile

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
    assert res.headers["cache-control"] == "no-cache"
    assert "<title>双目标定工作台</title>" in res.text
    assert 'id="calibration-page"' in res.text and "btn-switch-page" not in res.text
    assert "imaging" not in res.text
    assert not any(path.startswith("/api/imaging") for path in client.get("/openapi.json").json()["paths"])
    assert client.get("/static/imaging.js").status_code == 404
    assert client.get("/static/index.html").text == res.text
    for asset in ("driver.js", "app.js", "style.css"):
        url = re.search(rf'/static/{re.escape(asset)}\?v=[a-f0-9]+', res.text)
        assert url and client.get(url[0]).status_code == 200


def test_driver_script_url_changes_with_content(client, monkeypatch, tmp_path):
    monkeypatch.setattr("app.server.STATIC_DIR", tmp_path)
    (tmp_path / "index.html").write_text('<script src="/static/driver.js"></script>')
    script = tmp_path / "driver.js"
    script.write_text("const ready = true;")
    original = client.get("/").text
    assert client.get("/").text == original
    script.write_text("const ready = false;")
    assert client.get("/").text != original


def test_devices_and_config(client):
    data = client.get("/api/devices").json()
    devices = data["devices"]
    assert all(d["kind"] in {"usb", "dshow"} for d in devices)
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

    def fake_enum(refresh=False, root=None):
        calls["n"] += 1
        count = 2 if calls["n"] % 2 else 5
        devices = [{"id": str(i), "label": f"Camera {i}", "kind": "usb"} for i in range(count)]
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


def test_calibration_api_flow(client, rendered, monkeypatch):
    # 无样本时标定返回 400
    res = client.post("/api/calibrate", json={})
    assert res.status_code == 400
    assert "样本不足" in res.json()["detail"]

    # 用不同位姿的固定双目对，避免按墙钟采样时连续取得几乎相同的靶板姿态。
    hub = client.app.state.session._rig_hub
    for pair in rendered[:6]:
        monkeypatch.setattr(hub, "render", lambda side, *args, pair=pair, **kwargs: pair[side == "right"])
        connect_virtual_api(client)
        res = client.post("/api/capture")
        assert res.status_code == 200, res.text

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
    exported = client.get("/api/calibration/export?format=stereo_vision")
    assert exported.status_code == 200
    assert exported.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(exported.content)) as bundle:
        config = json.loads(bundle.read("stereo_config.json"))
        assert config["rectify"]["enabled"]
        assert config["num_disparities"] % 16 == 0
        assert config["num_disparities"] + 5 < min(result["image_size"])
        calib = json.loads(bundle.read(config["calibration"]["stereo_yml"]))
        assert calib["length_unit"] == "m"
        assert calib["image_width"] == result["image_size"][0]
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


def test_usb_forward_removed(client):
    assert client.get("/api/usb_forward").status_code == 404
    for action in ("attach", "detach"):
        assert client.post(f"/api/usb_forward/{action}", json={"busid": "2-1"}).status_code == 404
    res = client.post("/api/cameras/connect", json={"left_device": "usbip:2-1"})
    assert res.status_code == 400


def test_browser_pair_capture(client, rig, board):
    import cv2
    import numpy as np

    cfg = dict(left_device="browser:a", right_device="browser:b", width=640, height=480)
    connect = "/api/cameras/connect"
    assert client.post(connect, json={**cfg, "right_device": "0"}).status_code == 400
    token = client.post(connect, json=cfg).json()["browser_token"]
    headers = {"X-Camera-Token": token}
    pair = "/api/cameras/browser-pair?delta_ms=-23"
    images = {}
    files = {}
    for side in ("left", "right"):
        img = rig.render_side(side, *rig.pose_at(1.23), board, add_noise=False)
        img[:10] = (12, 100, 240)
        images[side] = img
        files[side] = (side + ".png", cv2.imencode(".png", img)[1].tobytes(), "image/png")

    bad = {**files, "right": ("bad.png", b"broken", "image/png")}
    assert client.post(pair, headers=headers, files=bad).status_code == 400
    assert not client.get("/api/status").json()["cameras"]["left"]["connected"]
    assert client.post(pair, headers=headers, files=files).status_code == 204
    status = wait_api(client, lambda st: st["pair"]["ready"])
    assert status["pair"]["sync_diff_ms"] == 23
    sample = client.post("/api/capture").json()["sample"]
    for side in images:
        saved = client.app.state.session.store.load_image(sample, side)
        np.testing.assert_array_equal(saved, images[side])
    client.post(connect, json=cfg)
    assert client.post(pair, headers=headers, files=files).status_code == 409


def test_isp_preview_keeps_original_sample(client):
    import cv2
    import numpy as np

    from app.checkerboard import Detection

    image = np.full((480, 640, 3), 17, np.uint8)
    store = client.app.state.session.store
    sample = store.add(image, image, Detection(False), Detection(False), 9, 6)
    url = f"/api/samples/{sample['id']}/image/left"

    def read(**params):
        res = client.get(url, params=params)
        assert res.status_code == 200
        return cv2.imdecode(np.frombuffer(res.content, np.uint8), cv2.IMREAD_COLOR)

    assert read(isp=1, full=1).mean() > 50
    assert read(isp=1).mean() > 50
    assert read(full=1).mean() == 17
    assert client.put("/api/config", json={"isp_enabled": False}).status_code == 200
    assert read(isp=1, full=1).mean() == 17
    np.testing.assert_array_equal(store.load_image(sample, "left"), image)
