import time

import pytest

from app.checkerboard import detect_in_image
from app.samples import SampleStore
from app.synthetic import BoardSpec, VirtualStereoRig

BOARD_COLS, BOARD_ROWS, SQUARE_MM = 9, 6, 25.0


@pytest.fixture(scope="session")
def rig():
    return VirtualStereoRig(640, 480)


@pytest.fixture(scope="session")
def board():
    return BoardSpec(BOARD_COLS, BOARD_ROWS, SQUARE_MM)


@pytest.fixture(scope="session")
def poses(rig, board):
    # 与像素真值无关的渲染位姿，用于生成带噪声的合成样本
    return rig.sample_poses(board, 14, seed=17)


@pytest.fixture(scope="session")
def rendered(rig, board, poses):
    """预渲染 14 对合成图像，避免测试重复渲染耗时。"""
    result = []
    for rvec, tvec in poses:
        left = rig.render_side("left", rvec, tvec, board)
        right = rig.render_side("right", rvec, tvec, board)
        result.append((left, right))
    return result


@pytest.fixture
def sample_store(tmp_path, rendered):
    store = SampleStore(tmp_path)
    for left, right in rendered:
        det_l = detect_in_image(left, BOARD_COLS, BOARD_ROWS)
        det_r = detect_in_image(right, BOARD_COLS, BOARD_ROWS)
        store.add(left, right, det_l, det_r, BOARD_COLS, BOARD_ROWS)
    return store


def wait_until(predicate, timeout=8.0, interval=0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None
