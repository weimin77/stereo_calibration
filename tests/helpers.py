"""测试用合成标定会话的构造与等待。"""

import time

from app.session import CalibrationSession

VIRTUAL_DEVICES = {"left_device": "virtual:left", "right_device": "virtual:right"}


def make_session(tmp_path, demo=False):
    return CalibrationSession(root=tmp_path, auto_connect_virtual=demo)


def connect_virtual(sess, wait_until, **overrides):
    payload = {"width": 640, "height": 480, "fps": 20, "board_cols": 9, "board_rows": 6,
               "square_size_mm": 25.0, **VIRTUAL_DEVICES, **overrides}
    sess.connect(payload)
    ready = wait_until(lambda: sess.status()["pair"]["ready"])
    assert ready, f"虚拟相机未就绪: {sess.status()['pair']}"
    return ready


def collect_samples(sess, count, wait_until):
    while sess.store.count() < count:
        res = sess.capture()
        assert res["sample"]["left_corners"] == 54
        if sess.store.count() < count:
            time.sleep(0.12)
    return sess.list_samples()["samples"]
