"""用于固定组件的候选标定。用棋盘外特征检验镜头模型的外推，原始标定保持不变。"""

import cv2
import numpy as np

from .calibration import CALIB_CRITERIA, RECOMMENDED_SAMPLES
from .checkerboard import apply_transform, detect_in_image, object_points


def _background(images, corners):
    """双向特征匹配仅用来验证校正，不参与拟合。排除棋盘及其周边。"""
    h, w = images[0].shape[:2]
    size = (min(w, 1280), round(h * min(w, 1280) / w))
    ratio = np.asarray(size) / [w, h]
    sift = cv2.SIFT_create(nfeatures=1800, contrastThreshold=.012)
    views = []
    for image, xy in zip(images, corners):
        gray = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), size, interpolation=cv2.INTER_AREA)
        mask = np.full_like(gray, 255)
        outer = (xy - xy.mean(0)) * 1.5 + xy.mean(0)
        cv2.fillConvexPoly(mask, cv2.convexHull((outer * ratio).astype(np.int32)), 0)
        points, desc = sift.detectAndCompute(gray, mask)
        if len(points) < 2:
            return np.empty((0, 4))
        views.append((np.array([p.pt for p in points], np.float32), desc, gray))

    def matches(a, b):
        neighbors = cv2.BFMatcher().knnMatch(a, b, k=2)
        return {(i.queryIdx, i.trainIdx) for i, j in neighbors if i.distance < .65 * j.distance}

    (a, f, gl), (b, g, gr) = views
    pairs = matches(f, g) & {(j, i) for i, j in matches(g, f)}
    if not pairs:
        return np.empty((0, 4))
    left, right = np.asarray(sorted(pairs)).T
    x, y = a[left], b[right]
    # 双向局部跟踪，拒绝描述子相似但局部几何不一致的匹配。
    options = {"winSize": (17, 17), "maxLevel": 0, "flags": cv2.OPTFLOW_USE_INITIAL_FLOW}
    y1, ok1, err = cv2.calcOpticalFlowPyrLK(gl, gr, x, y.copy(), **options)
    x1, ok2, _ = cv2.calcOpticalFlowPyrLK(gr, gl, y1, x.copy(), **options)
    good = ((ok1 & ok2).ravel().astype(bool) & (np.linalg.norm(y1 - y, axis=1) < 2)
            & (np.linalg.norm(x1 - x, axis=1) < .65) & (err.ravel() < 10))
    return (np.column_stack((x[good], y1[good])) + .5) / np.tile(ratio, 2) - .5


def _observations(result, store):
    board = result["board"]
    cols, rows = board["cols"], board["rows"]
    ids = result["samples_used"]
    views = {v["sample_id"]: v["alignment"] for v in result["per_view"]}
    if len(set(ids)) != len(ids) or set(ids) != set(views) or len(views) != len(result["per_view"]):
        raise ValueError("标定记录与样本不一致")
    selected = set(np.linspace(0, len(ids) - 1, 5, dtype=int))
    lc, rc, background = [], [], []
    for idx, sid in enumerate(ids):
        sample = store.get(sid)
        if (not sample or [sample["width"], sample["height"]] != result["image_size"]
                or (sample["board_cols"], sample["board_rows"]) != (cols, rows)):
            raise ValueError("原始样本不匹配")
        images = [store.load_image(sample, side) for side in ("left", "right")]
        if any(list(im.shape[1::-1]) != result["image_size"] for im in images):
            raise ValueError("原始尺寸不匹配")
        detections = [detect_in_image(im, cols, rows) for im in images]
        if not all(det.ok and det.corners.shape == (cols * rows, 2) for det in detections):
            raise ValueError("无法复现角点")
        lc.append(detections[0].corners)
        rc.append(apply_transform(detections[1].corners, cols, rows, views[sid]))
        if idx in selected:
            background.append(_background(images, (lc[-1], rc[-1])))
    if sum(len(points) >= 8 for points in background) < 2:
        raise ValueError("可用于验证的背景图像不足")
    return lc, rc, np.concatenate(background)


def _fit(result, lc, rc):
    board = result["board"]
    obj = [object_points(board["cols"], board["rows"], board["square_size_mm"])] * len(lc)
    size = tuple(result["image_size"])
    # 始终从原始采集角点拟合单目，约束切向项为零，保留三阶径向项。
    mono = [cv2.calibrateCamera(obj, pts, size, None, None,
                                flags=cv2.CALIB_ZERO_TANGENT_DIST | cv2.CALIB_USE_LU,
                                criteria=CALIB_CRITERIA) for pts in (lc, rc)]
    stereo = cv2.stereoCalibrate(obj, lc, rc, *mono[0][1:3], *mono[1][1:3], size,
                                 flags=cv2.CALIB_FIX_INTRINSIC, criteria=CALIB_CRITERIA)
    rms, kl, dl, kr, dr, rot, translation, e, f = stereo[:9]
    rect = cv2.stereoRectify(kl, dl, kr, dr, size, rot, translation, flags=cv2.CALIB_ZERO_DISPARITY,
                             alpha=result["rectify_alpha"])
    return dict(result, K_left=kl.tolist(), D_left=dl.flatten().tolist(), K_right=kr.tolist(),
                D_right=dr.flatten().tolist(), R=rot.tolist(), T=translation.tolist(), E=e.tolist(), F=f.tolist(),
                R1=rect[0].tolist(), R2=rect[1].tolist(), P1=rect[2].tolist(), P2=rect[3].tolist(),
                Q=rect[4].tolist(), roi_left=list(rect[5]), roi_right=list(rect[6]), fix_intrinsics=True,
                use_k3=True, rms_stereo=rms, rms_mono_left=mono[0][0], rms_mono_right=mono[1][0],
                baseline_mm=float(np.linalg.norm(translation)))


def _rectify(result, points):
    size = tuple(result["image_size"])
    out = (640, round(640 * size[1] / size[0]))
    kl, dl, kr, dr, rot, t = (np.asarray(result[k], float) for k in
                             ("K_left", "D_left", "K_right", "D_right", "R", "T"))
    left, right = points[:, :2], points[:, 2:]
    if t.flat[0] > 0:
        kl, dl, kr, dr, left, right = kr, dr, kl, dl, right, left
        rot, t = rot.T, -rot.T @ t
    r1, r2, p1, p2, *_ = cv2.stereoRectify(kl, dl, kr, dr, size, rot, t, flags=cv2.CALIB_ZERO_DISPARITY,
                                           alpha=result["rectify_alpha"], newImageSize=out)
    # 大畸变下默认的五次逆迭代可能引入额外边缘误差。
    undistort = getattr(cv2, "undistortPointsIter", cv2.undistortPoints)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, 1e-6)
    a = undistort(left.copy(), kl, dl, R=r1, P=p1, criteria=criteria).reshape(-1, 2)
    b = undistort(right.copy(), kr, dr, R=r2, P=p2, criteria=criteria).reshape(-1, 2)
    visible = np.all((a >= 0) & (a < out) & (b >= 0) & (b < out), axis=1)
    return np.where(visible, a[:, 0] - b[:, 0], 0.), np.abs(a[:, 1] - b[:, 1])


def _geometry_ok(result, candidate):
    # 外推的高阶镜头模型可能在棋盘之外折返。验证校正视场内的径向函数单调性。
    size = np.asarray(result["image_size"])
    w, h = size - 1
    corners = np.array([[0, 0, w, w], [0, h, 0, h], [1, 1, 1, 1]])
    for i, side in enumerate(("left", "right"), 1):
        k, old = (np.asarray(r["K_" + side]) for r in (candidate, result))
        if (not np.isfinite([k, old]).all() or np.any(old.diagonal()[:2] <= 0)
                or np.any(np.abs(k.diagonal()[:2] / old.diagonal()[:2] - 1) > .05)
                or np.any(np.abs(k[:2, 2] - old[:2, 2]) > .05 * size)):
            return False
        p = np.asarray(candidate[f"P{i}"])[:, :3]
        rays = np.linalg.solve(p @ candidate[f"R{i}"], corners)
        if not np.all(rays[2] > 0):
            return False
        r2 = np.linspace(0, np.max(np.sum((rays[:2] / rays[2]) ** 2, axis=0)), 64)
        k1, k2, _, _, k3 = candidate["D_" + side]
        if not np.all(1 + 3 * k1 * r2 + 5 * k2 * r2 ** 2 + 7 * k3 * r2 ** 3 > 0):
            return False
    return (abs(candidate["baseline_mm"] / result["baseline_mm"] - 1) <= .02
            and np.asarray(candidate["T"]).flat[0] * np.asarray(result["T"]).flat[0] > 0)


def refine_calibration(result, store):
    """返回候选标定参数与背景垂直残差（640 px 宽）。证据不足时沿用原标定。"""
    report = {"used": False, "before_px": None, "after_px": None, "matches": 0}
    try:
        if store is None or len(result["samples_used"]) < RECOMMENDED_SAMPLES:
            return result, report
        lc, rc, bg = _observations(result, store)
        if not len(bg):
            return result, report
        board = np.column_stack((np.concatenate(lc), np.concatenate(rc))).astype(float)
        d, dy = _rectify(result, np.vstack((board, bg)))
        # 所有候选对比相同的背景观测，不能通过删掉困难像素来降低误差。
        keep = (d[len(board):] > 0) & (d[len(board):] < 320) & (dy[len(board):] < 20)
        before = dy[len(board):][keep]
        report["matches"] = len(before)
        if len(before) < 40 or np.any(np.ptp(bg[keep, :2], axis=0) < np.array(result["image_size"]) * .2):
            return result, report
        report["before_px"] = float(np.median(before))
        if report["before_px"] < .4:
            return result, report
        candidate = _fit(result, lc, rc)
        if not _geometry_ok(result, candidate):
            return result, report
        new_d, new_dy = _rectify(candidate, np.vstack((board, bg[keep])))
        after = new_dy[len(board):]
        if not np.isfinite(new_dy).all():
            return result, report
        report["after_px"] = float(np.median(after))
        # 禁止通过大幅裁剪视场获得改善，棋盘精度也不能降低。
        if (np.mean(new_d[len(board):] > 0) >= .7
                and candidate["rms_stereo"] <= min(1., result["rms_stereo"])
                and new_dy[:len(board)].mean() <= dy[:len(board)].mean()
                and report["after_px"] < min(.75, .65 * report["before_px"])
                and np.percentile(after, 90) < .8 * np.percentile(before, 90)):
            report["used"] = True
            return candidate, report
    except (cv2.error, np.linalg.LinAlgError, ValueError, TypeError, KeyError, OSError,
            IndexError, AttributeError, ArithmeticError):
        pass
    return result, report
