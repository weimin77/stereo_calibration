import numpy as np
import cv2
import pytest

from app.checkerboard import (
    Detection,
    annotate_frame,
    apply_transform,
    detect_in_image,
    object_points,
    sampson_distance,
    transform_indices,
)
from app.synthetic import BoardSpec, board_object_points, render_board

COLS, ROWS, SQ = 9, 6, 25.0


def test_object_points_order():
    pts = object_points(COLS, ROWS, SQ)
    assert pts.shape == (COLS * ROWS, 3)
    # 行优先：第一个点 (0,0,0)，第 COLS 个点 (0, SQ, 0)，最后一个 ((COLS-1)*SQ, (ROWS-1)*SQ, 0)
    np.testing.assert_allclose(pts[0], [0, 0, 0])
    np.testing.assert_allclose(pts[COLS], [0, SQ, 0])
    np.testing.assert_allclose(pts[-1], [(COLS - 1) * SQ, (ROWS - 1) * SQ, 0])
    np.testing.assert_allclose(board_object_points(COLS, ROWS, SQ), pts)


def test_detect_synthetic_board_matches_ground_truth(rig, board):
    rvec, tvec = rig.pose_at(1.23)
    img = rig.render_side("left", rvec, tvec, board, add_noise=False)
    det = detect_in_image(img, COLS, ROWS)
    assert det.ok and det.corners is not None
    assert det.corners.shape == (COLS * ROWS, 2)
    objp = object_points(COLS, ROWS, SQ)
    proj, _ = cv2.projectPoints(objp, rvec, tvec, rig.K_left, rig.D_left)
    err = np.linalg.norm(det.corners - proj.reshape(-1, 2), axis=1)
    assert err.mean() < 0.4
    assert err.max() < 1.0


def test_detect_plain_image_fails():
    blank = np.full((480, 640, 3), 128, np.uint8)
    det = detect_in_image(blank, COLS, ROWS)
    assert not det.ok
    assert det.corners is None


def test_detect_wrong_pattern_size_fails(rig, board):
    rvec, tvec = rig.pose_at(2.0)
    img = rig.render_side("left", rvec, tvec, board, add_noise=False)
    det = detect_in_image(img, COLS + 1, ROWS)
    assert not det.ok


def test_detect_downscaled_large_image(rig, board):
    rvec, tvec = rig.pose_at(1.6)
    big = BoardSpec(COLS, ROWS, SQ)
    large_rig = type(rig)(1400, 1000)
    img = large_rig.render_side("left", rvec, tvec, big, add_noise=False)
    det = detect_in_image(img, COLS, ROWS, max_dim=1000)
    assert det.ok
    assert det.corners.shape == (COLS * ROWS, 2)
    assert det.corners[:, 0].max() > 200  # 已映射回原图坐标


def test_large_image_refines_corners_at_original_resolution(monkeypatch):
    # 非整数缩放比例，检查角点映射和原图亚像素精修。
    image = np.full((1080, 1920), 180, np.uint8)
    pitch = 37
    for y in range(ROWS + 1):
        for x in range(COLS + 1):
            i, j = 343 + pitch * y, 721 + pitch * x
            image[i:i + pitch, j:j + pitch] = 255 * ((x + y) % 2)
    sizes = []
    refine = cv2.cornerSubPix

    def record_size(gray, *args):
        sizes.append(gray.shape)
        return refine(gray, *args)

    monkeypatch.setattr(cv2, "cornerSubPix", record_size)
    det = detect_in_image(cv2.GaussianBlur(image, (5, 5), 1), COLS, ROWS)
    assert det.ok
    assert sizes[-1] == image.shape
    expected = np.array([[720.5 + x * pitch, 342.5 + y * pitch]
                         for y in range(1, ROWS + 1) for x in range(1, COLS + 1)])
    actual = det.corners if det.corners[0, 0] < det.corners[-1, 0] else det.corners[::-1]
    np.testing.assert_allclose(actual, expected, atol=0.1)


def test_transform_indices_are_symmetries():
    base = np.arange(COLS * ROWS)
    for name in ("identity", "reverse", "flip_u", "flip_v"):
        idx = transform_indices(COLS, ROWS, name)
        assert sorted(idx.tolist()) == base.tolist()
    corners = np.arange(COLS * ROWS * 2, dtype=np.float32).reshape(-1, 2)
    assert np.array_equal(apply_transform(corners, COLS, ROWS, "identity"), corners)
    rev = apply_transform(corners, COLS, ROWS, "reverse")
    assert np.array_equal(rev, corners[::-1])
    with pytest.raises(ValueError):
        transform_indices(COLS, ROWS, "rotate90")


def test_sampson_distance_zero_for_exact_fundamental_correspondence():
    # 构造纯平移相机对：y 坐标相同，F 为 [[0,0,0],[0,0,-1],[0,1,0]] 形式
    F = np.array([[0, 0, 0], [0, 0, -1], [0, 1, 0]], np.float64)
    p1 = np.array([[100.0, 100.0], [200.0, 50.0], [300.0, 220.0]])
    p2 = np.array([[60.0, 100.0], [140.0, 50.0], [210.0, 220.0]])
    d = sampson_distance(F, p1, p2)
    assert d.max() < 1e-6
    d_bad = sampson_distance(F, p1, p2 + np.array([0.0, 5.0]))
    assert d_bad.min() > 1.0


def test_annotate_frame_preserves_shape_and_draws(rig, board):
    rvec, tvec = rig.pose_at(0.8)
    img = rig.render_side("left", rvec, tvec, board, add_noise=False)
    det = detect_in_image(img, COLS, ROWS)
    out = annotate_frame(img, det, COLS, ROWS, "LEFT", extra="sync 0ms")
    assert out.shape == img.shape
    assert np.any(out != img)
    # 原图未被修改
    assert not np.array_equal(out, img)

    bad = Detection(False)
    out_bad = annotate_frame(img, bad, COLS, ROWS, "RIGHT")
    assert out_bad.shape == img.shape
    assert np.any(out_bad != img)


def test_render_board_scale_matches_full_resolution():
    K = np.array([[620.0, 0, 160], [0, 620.0, 120], [0, 0, 1]])
    D = np.zeros(5)
    board = BoardSpec(5, 4, 20.0)
    rvec = np.array([0.1, -0.15, 0.05])
    tvec = np.array([-10.0, -8.0, 300.0])
    rays = None
    full = render_board(K, D, rvec, tvec, board, (320, 240), rays=rays)
    half = render_board(K, D, rvec, tvec, board, (320, 240), scale=0.5)
    assert full.shape == half.shape == (240, 320, 3)
    # 低分辨率渲染再放大后板区域位置一致
    mask_full = np.abs(full.astype(int) - full[0, 0].astype(int)).sum(axis=2) > 40
    mask_half = np.abs(half.astype(int) - half[0, 0].astype(int)).sum(axis=2) > 40
    overlap = (mask_full & mask_half).sum() / max(1, mask_full.sum())
    assert overlap > 0.85


@pytest.mark.parametrize("pitch", [10, 13, 32])
def test_corner_refinement_keeps_small_board_intersections_distinct(pitch):
    cols, rows = 11, 8
    cells = (np.indices((rows + 1, cols + 1)).sum(axis=0) % 2 * 200 + 25).astype(np.uint8)
    board = np.repeat(np.repeat(cells, pitch, axis=0), pitch, axis=1)
    image = np.pad(board, 40, constant_values=225)
    image = cv2.GaussianBlur(image, (5, 5), 1.1)
    det = detect_in_image(image, cols, rows)
    assert det.ok and det.method == "cornerSubPix"
    expected = object_points(cols, rows, pitch)[:, :2] + 40 + pitch - 0.5
    assert min(np.max(np.abs(det.corners - points)) for points in (expected, expected[::-1])) < 0.5
