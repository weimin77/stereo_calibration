import numpy as np
import pytest

from app.checkerboard import detect_in_image
from app.session import CalibrationSession, SessionError
from tests.conftest import wait_until
from tests.helpers import VIRTUAL_DEVICES, collect_samples, connect_virtual

COLS, ROWS = 9, 6


@pytest.fixture
def session(tmp_path):
    sess = CalibrationSession(root=tmp_path)
    sess.start()
    yield sess
    sess.shutdown()


@pytest.fixture
def connected(session):
    connect_virtual(session, wait_until)
    return session


def test_initial_status(session):
    st = session.status()
    assert st["both_connected"] is False
    assert st["any_active"] is False
    assert st["pair"]["ready"] is False
    assert st["pair"]["reason"] == "请先连接左右相机并等待画面就绪"
    assert st["samples"] == {"count": 0, "version": 1}
    assert st["calibration"]["state"] == "idle"


def test_device_list_excludes_demo(session):
    ids = [d["id"] for d in session.list_devices()]
    assert "virtual:left" not in ids and "virtual:right" not in ids


def test_connect_same_device_rejected(session):
    with pytest.raises(ValueError, match="同一个设备"):
        session.connect({"left_device": "0", "right_device": "0"})


def test_virtual_connect_and_detection(connected):
    st = connected.status()
    assert st["both_connected"] is True
    assert st["cameras"]["left"]["kind"] == "virtual"
    assert st["cameras"]["left"]["state"] == "connected"
    assert st["detection"]["left"]["ok"] is True
    assert st["detection"]["right"]["ok"] is True
    assert st["detection"]["left"]["corners"] == COLS * ROWS
    assert st["pair"]["ready"] is True
    assert st["pair"]["sync_diff_ms"] == 0.0
    assert wait_until(lambda: connected.status()["cameras"]["left"]["fps"] > 5, timeout=5.0)
    assert wait_until(lambda: connected.status()["cameras"]["right"]["fps"] > 5, timeout=5.0)


def test_capture_and_sample_lifecycle(connected):
    res = connected.capture()
    sample = res["sample"]
    assert sample["id"] == "s0001"
    assert sample["left_corners"] == COLS * ROWS
    assert sample["right_corners"] == COLS * ROWS
    assert sample["width"] == 640 and sample["height"] == 480
    assert connected.list_samples()["count"] == 1
    assert connected.status()["last_capture"]["id"] == "s0001"
    assert connected.status()["last_capture"]["sync_diff_ms"] == 0.0

    # 原图与缩略图均可读取
    full = connected.sample_image("s0001", "left", full=True)
    thumb = connected.sample_image("s0001", "left", full=False)
    assert full[:2] == b"\xff\xd8" and thumb[:2] == b"\xff\xd8"
    assert len(thumb) < len(full)
    with pytest.raises(SessionError):
        connected.sample_image("s0001", "up")
    with pytest.raises(SessionError):
        connected.sample_image("nope", "left")

    # 保存的图像可再次检测到棋盘格
    import cv2
    img = cv2.imdecode(np.frombuffer(full, np.uint8), cv2.IMREAD_COLOR)
    det = detect_in_image(img, COLS, ROWS)
    assert det.ok

    deleted = connected.delete_sample("s0001")
    assert deleted["deleted"] == "s0001"
    assert connected.list_samples()["count"] == 0
    with pytest.raises(SessionError) as exc:
        connected.delete_sample("s0001")
    assert exc.value.code == 404


def test_clear_samples(connected):
    collect_samples(connected, 2, wait_until)
    out = connected.clear_samples()
    assert out["deleted"] == 2
    assert connected.list_samples()["count"] == 0


def test_capture_without_camera_fails(session):
    with pytest.raises(SessionError) as exc:
        session.capture()
    assert exc.value.code == 409
    assert "连接" in exc.value.message


def test_auto_capture_saves_samples(connected):
    connected.set_auto_capture(True, interval_ms=200)
    ok = wait_until(lambda: connected.store.count() >= 2, timeout=15.0)
    connected.set_auto_capture(False)
    assert ok, f"自动采集未产生样本: {connected.status()['auto_capture']}"
    assert connected.status()["auto_capture"]["enabled"] is False


def test_auto_capture_validates_enabled(connected):
    with pytest.raises(SessionError):
        connected.set_auto_capture("yes")


def test_camera_config_locked_while_connected(connected):
    with pytest.raises(SessionError) as exc:
        connected.update_config({"width": 800, "height": 600})
    assert exc.value.code == 409
    # 非相机参数仍可修改
    cfg = connected.update_config({"board_cols": 8})
    assert cfg["board_cols"] == 8


def test_disconnect_stops_cameras(connected):
    connected.disconnect_cameras()
    st = connected.status()
    assert st["any_active"] is False
    assert st["cameras"]["left"]["state"] == "disconnected"
    assert st["pair"]["ready"] is False


def test_board_config_change_resets_detection(session, monkeypatch):
    # 固定虚拟靶板，避免它随检测配置一起变成 7×5。
    monkeypatch.setattr(session, "_board_getter", lambda: (COLS, ROWS, 25.0))
    connect_virtual(session, wait_until)
    assert session.status()["pair"]["ready"] is True
    session.update_config({"board_cols": 7, "board_rows": 5})
    st = session.status()
    assert st["detection"]["left"]["ok"] is False
    assert st["detection"]["left"]["expected"] == 35
    # 等待新配置下重新检测（7x5 棋盘格无法在 9x6 图案上被识别）
    assert wait_until(lambda: all("image_size" in d for d in session.status()["detection"].values()))
    assert session.status()["pair"]["ready"] is False


def test_board_change_during_detection_discards_inflight_results(tmp_path, monkeypatch):
    # 手动推进一次处理，在第一张图检测时切换规格，确定性地复现旧结果回写。
    sess = CalibrationSession(root=tmp_path)
    switched = False

    def switch_during_detection(image, cols, rows):
        nonlocal switched
        if not switched:
            switched = True
            sess.update_config({"board_cols": 7, "board_rows": 5})
        return detect_in_image(image, cols, rows)

    try:
        sess.connect({**VIRTUAL_DEVICES, "board_cols": COLS, "board_rows": ROWS})
        assert wait_until(lambda: all(cam.latest() is not None for cam in sess._cameras.values()))
        monkeypatch.setattr("app.session.detect_in_image", switch_during_detection)
        sess._process_once()
        assert switched
        assert all("image_size" not in d for d in sess.status()["detection"].values())
        sess._process_once()
        assert all("image_size" in d for d in sess.status()["detection"].values())
    finally:
        sess.shutdown()


def test_calibration_flow_and_staleness(connected):
    collect_samples(connected, 6, wait_until)

    cal = connected.get_calibration()
    assert cal["state"] == "idle"
    connected.start_calibration({})
    done = wait_until(lambda: connected.get_calibration()["state"] in ("done", "error"), timeout=20.0)
    assert done
    cal = connected.get_calibration()
    assert cal["state"] == "done", cal["error"]
    result = cal["result"]
    assert result["rms_stereo"] < 1.0
    assert cal["stale"] is False
    assert cal["summary"]["created_at"] == result["created_at"]

    # 导出
    data, filename, media = connected.export_calibration("json")
    assert filename.endswith(".json") and media == "application/json"
    import json as json_mod
    assert json_mod.loads(data.decode("utf-8"))["baseline_mm"] == result["baseline_mm"]
    data, filename, media = connected.export_calibration("yaml")
    assert filename.endswith(".yaml") and b"K_left" in data
    with pytest.raises(SessionError):
        connected.export_calibration("xml")

    # 校正预览（默认使用第一个样本）
    prev = connected.get_rectify_preview(None, 0.0)
    assert prev["info"]["epipolar"]["detected"] is True
    assert prev["left_jpeg"][:2] == b"\xff\xd8"
    prev2 = connected.get_rectify_preview(result["samples_used"][0], 0.5)
    assert prev2["info"]["alpha"] == 0.5
    with pytest.raises(SessionError) as exc:
        connected.get_rectify_preview("missing", 0.0)
    assert exc.value.code == 404
    with pytest.raises(SessionError):
        connected.start_calibration({"bad_key": 1})

    # 删除样本后结果标记过期
    used = result["samples_used"][0]
    connected.delete_sample(used)
    assert connected.status()["calibration"]["stale"] is True
    assert connected.get_calibration()["stale"] is True


def test_calibration_error_state_when_all_samples_invalid(connected):
    collect_samples(connected, 4, wait_until)
    # 切换棋盘格配置使其与已保存样本不匹配（仍允许修改，样本不会自动清除）
    connected.update_config({"board_cols": 7, "board_rows": 5})
    connected.start_calibration({})
    done = wait_until(lambda: connected.get_calibration()["state"] in ("done", "error"), timeout=20.0)
    assert done
    cal = connected.get_calibration()
    assert cal["state"] == "error"
    assert "有效样本仅 0 对" in cal["error"]


def test_insufficient_samples_error(connected):
    connected.capture()
    with pytest.raises(SessionError) as exc:
        connected.start_calibration({})
    assert exc.value.code == 400
    assert "样本不足" in exc.value.message


def test_persisted_result_loaded_on_restart(tmp_path):
    sess = CalibrationSession(root=tmp_path)
    sess.start()
    try:
        connect_virtual(sess, wait_until)
        collect_samples(sess, 4, wait_until)
        sess.start_calibration({})
        assert wait_until(lambda: sess.get_calibration()["state"] in ("done", "error"), timeout=20.0)
        assert sess.get_calibration()["state"] == "done"
    finally:
        sess.shutdown()

    sess2 = CalibrationSession(root=tmp_path)
    try:
        st = sess2.status()
        assert st["calibration"]["state"] == "done"
        assert st["calibration"]["stale"] is False
        assert sess2.get_calibration()["result"] is not None
        # 修改棋盘格配置后旧结果视为过期
        sess2.update_config({"board_cols": 8})
        assert sess2.status()["calibration"]["stale"] is True
    finally:
        sess2.shutdown()


def test_real_camera_open_failure_reports_error(tmp_path):
    sess = CalibrationSession(root=tmp_path)
    sess.start()
    try:
        # 虚拟左相机 + 不存在的 USB 设备 999，验证单个真实相机失败时的状态上报
        sess.connect({"left_device": "virtual:left", "right_device": "999", "width": 640,
                      "height": 480, "fps": 20, "board_cols": 9, "board_rows": 6})
        saw_error = wait_until(
            lambda: sess.status()["cameras"]["right"]["state"] == "reconnecting"
            and sess.status()["cameras"]["left"]["connected"],
            timeout=5.0,
        )
        st = sess.status()
        assert st["cameras"]["left"]["connected"] is True
        assert saw_error, st["cameras"]["right"]
        assert "无法打开相机" in (st["cameras"]["right"]["error"] or "")
        assert st["pair"]["ready"] is False
        assert "连接" in st["pair"]["reason"]
        with pytest.raises(SessionError):
            sess.capture()
        # 断开后可重新连接虚拟双目
        sess.disconnect_cameras()
        assert sess.status()["cameras"]["right"]["state"] == "disconnected"
        connect_virtual(sess, wait_until)
        assert sess.status()["pair"]["ready"] is True
    finally:
        sess.shutdown()
