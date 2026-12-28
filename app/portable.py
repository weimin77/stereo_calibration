"""免安装版的固定双目组件预标定。原始样本与 USB 路径均不随包分发。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import cv2
import numpy as np

from .precision_calibration import _rectify


def bundled_rig():
    if not getattr(sys, "frozen", False):
        return None
    path = Path(__file__).with_name("rig.json")
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def check_capture_order(result, first, second):
    """尝试验证两路与原始采集顺序的关系。只在有足够分散的可靠对应点时交换。"""
    w, h = result["image_size"]
    if first.shape != second.shape or first.shape[:2] != (h, w):
        return None
    size = min(w, 960), round(h * min(w, 960) / w)
    detector = cv2.ORB_create(nfeatures=2000)
    observations = []
    for image in (first, second):
        small = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
        points, desc = detector.detectAndCompute(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), None)
        if len(points) < 20:
            return None
        xy = (np.array([pt.pt for pt in points]) + .5) * [w / size[0], h / size[1]] - .5
        observations.append((xy, desc))
    (a, x), (b, y) = observations
    matches = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(x, y, k=2)
    pairs = [(m.queryIdx, m.trainIdx) for m, n in matches if m.distance < .72 * n.distance]
    if len(pairs) < 20:
        return None
    i, j = np.array(pairs).T
    left, right = a[i], b[j]

    def score(l, r):
        disparity, vertical = _rectify(result, np.column_stack((l, r)))
        valid = (disparity > 4) & (disparity < 320) & (vertical < 2.5)
        cells = np.floor(l[valid] * [4 / w, 4 / h])
        return np.count_nonzero(valid) if len(np.unique(cells, axis=0)) >= 3 else 0

    direct, reverse = score(left, right), score(right, left)
    if max(direct, reverse) < max(20, 4 * min(direct, reverse)):
        return None
    return "reverse" if reverse > direct else "direct"
