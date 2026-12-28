import json
import time
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.camera import Frame
from app.checkerboard import Detection
from app.fastfoundation import FoundationWorker
from app.imaging import Imaging, library_path
from app.server import create_app
from app.session import CalibrationSession, SessionError

FRAME = "/api/imaging/frame"
NEEDS_PRECISION = pytest.mark.skipif(not Imaging().has_precision(), reason="需先编译支持精度档的成像库")
NEEDS_CENSUS = pytest.mark.skipif(not Imaging().has_census5(), reason="需先编译包含五路径 Census 的成像库")
MATCHERS = [
    "sgbm", "sgbm_detail", "stereo",
    pytest.param("census5", marks=NEEDS_CENSUS),
    pytest.param("stereo_precision", marks=NEEDS_PRECISION),
    pytest.param("rgb_near", marks=pytest.mark.skipif(
        not Imaging().has_rgb_near(), reason="需使用实验分支编译近距 RGB 算法")),
]


@pytest.fixture
def rig(tmp_path):
    session = CalibrationSession(root=tmp_path)
    session.update_config({"isp_enabled": False})
    # 平面位于 240 px * 60 mm / 24 px = 600 mm。
    left = np.random.default_rng(42).integers(256, size=(240, 320, 3), dtype=np.uint8)
    right = np.zeros_like(left)
    right[:, :-24] = left[:, 24:]
    sample = session.store.add(left, right, Detection(False), Detection(False), 9, 6)
    k = [[240, 0, 159.5], [0, 240, 119.5], [0, 0, 1]]
    result = {
        "created_at": 1., "image_size": [320, 240], "rectify_alpha": 0.,
        "board": {"cols": 9, "rows": 6, "square_size_mm": 25.},
        "samples_used": [sample["id"]], "K_left": k, "K_right": k,
        "D_left": [0.] * 5, "D_right": [0.] * 5,
        "R": np.eye(3).tolist(), "T": [[-60], [0], [0]],
    }
    session._calib.update(result=result, state="done", samples_version=session.store.version)
    return session, sample["id"], left, right


def test_imaging_requires_calibration(tmp_path):
    with TestClient(create_app(data_dir=tmp_path)) as client:
        assert client.get(FRAME).status_code == 409
        assert client.get(FRAME, params={"width": 1024}).status_code == 422
        assert client.get(FRAME, params={"matcher": "unknown"}).status_code == 422


def test_imaging_guards(rig):
    session, sid, _, _ = rig
    with TestClient(create_app(session)) as client:
        assert client.get(FRAME).status_code == 409
        assert client.get(FRAME, params={"sample_id": "missing"}).status_code == 404
        session._calib["result"]["image_size"] = [640, 480]
        assert "尺寸" in client.get(FRAME, params={"sample_id": sid}).json()["detail"]
        session._calib["samples_version"] = -1
        assert "过期" in client.get(FRAME, params={"sample_id": sid}).json()["detail"]


def test_rgb_near_unavailable_does_not_fall_back(rig, monkeypatch):
    session, sid, _, _ = rig
    monkeypatch.setattr(Imaging, "has_rgb_near", lambda self: False)
    with TestClient(create_app(session)) as client:
        assert not client.get("/api/status").json()["rgb_near_available"]
        response = client.get(FRAME, params={"sample_id": sid, "matcher": "rgb_near"})
        assert response.status_code == 503
        assert "近距 RGB" in response.json()["detail"]


def test_sgbm_detail_unavailable_does_not_fall_back(rig, monkeypatch):
    session, sid, _, _ = rig
    monkeypatch.setattr(Imaging, "has_sgbm_detail", lambda self: False)
    with TestClient(create_app(session)) as client:
        assert not client.get("/api/status").json()["sgbm_detail_available"]
        response = client.get(FRAME, params={"sample_id": sid, "matcher": "sgbm_detail"})
        assert response.status_code == 503
        assert "SGBM" in response.json()["detail"]


def test_stereo_precision_unavailable_does_not_fall_back(rig, monkeypatch):
    session, sid, *_ = rig
    monkeypatch.setattr(Imaging, "has_precision", lambda self: False)
    with TestClient(create_app(session)) as client:
        assert not client.get("/api/status").json()["stereo_precision_available"]
        res = client.get(FRAME, params={"sample_id": sid, "matcher": "stereo_precision"})
        assert res.status_code == 503
        assert res.json()["detail"]


def test_census5_missing_symbol_does_not_fall_back(rig, monkeypatch):
    session, sid, *_ = rig
    monkeypatch.setattr(Imaging, "has_census5", lambda self: False)
    with TestClient(create_app(session)) as client:
        assert not client.get("/api/status").json()["census5_available"]
        res = client.get(FRAME, params={"sample_id": sid, "matcher": "census5"})
        assert res.status_code == 503
        assert "Census" in res.json()["detail"]


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
def test_sgbm_detail_switch_preserves_fast_and_color(rig):
    session, sid, left, _ = rig
    with TestClient(create_app(session)) as client:
        assert client.get("/api/status").json()["sgbm_detail_available"]
        frames = {}
        for mode in ("sgbm", "sgbm_detail", "sgbm", "sgbm_detail"):
            response = client.get(FRAME, params={"sample_id": sid, "matcher": mode})
            assert response.status_code == 200
            assert response.headers["X-Matcher"] == mode
            assert response.headers["X-Temporal"] == "off"
            assert response.content == frames.setdefault(mode, response.content)
        split = left.size * 4
        assert frames["sgbm"][:split] != frames["sgbm_detail"][:split]
        assert frames["sgbm"][split:] == frames["sgbm_detail"][split:]


def test_sgbm_detail_profile_matches_stereo_vision():
    root = Path(__file__).resolve().parents[1]
    current = json.loads((root / "app/static/sgbm_detail.json").read_text(encoding="utf-8"))
    assert current["matcher_backend"] == "sgbm"
    assert current["profile"] == "detail"
    assert current["working_depth_m"] == [.10, 1.]
    assert current["num_disparities"] == 0
    reference = root.parent / "stereo_vision/test_package/resources/sgbm_config.json"
    if reference.is_file():
        original = json.loads(reference.read_text(encoding="utf-8"))
        assert current["profiles"]["detail"] == original["profiles"]["detail"]
        for key in ("padding", "pre_filter_cap", "disp12_max_diff", "speckle_window_size",
                    "speckle_range", "preprocess", "lr_max_diff_px", "depth"):
            assert current[key] == original[key]


@pytest.mark.skipif(not Imaging().has_rgb_near(), reason="需使用实验分支编译近距 RGB 算法")
def test_near_history_requires_continuous_live_frames(rig, monkeypatch):
    session, sid, _, _ = rig
    pair = session.imaging_pair(sid)[:4]
    stamps = [1., 1.]
    monkeypatch.setattr(session, "imaging_pair", lambda sample: (*pair, 0., None if sample else stamps))
    imaging = Imaging()
    previous = None

    def step(expected, dt=.05, sample=None, isp=True, matcher="rgb_near"):
        nonlocal previous
        stamps[0] += dt
        stamps[1] += dt
        _, headers = imaging.frame(session, sample, matcher, previous=previous, match_isp=isp)
        assert headers["X-Temporal"] == expected
        previous = headers["X-Frame"]

    try:
        step("off")
        step("on")
        step("off", dt=1.)
        step("off", isp=False)
        step("off", sample=sid)
        step("off")
        step("on")
        step("off", matcher="sgbm")
        step("off")
        previous = None
        step("off")
    finally:
        imaging.close()


def test_live_pair_freshness_and_order(rig):
    session, _, left, right = rig
    now = time.monotonic()
    session._cameras = {"right": Mock(), "left": Mock()}
    for cam in session._cameras.values():
        cam.status.return_value = {"connected": True}
    session._cameras["left"].latest.return_value = Frame(left, now, 1)
    r = session._cameras["right"]
    r.latest.return_value = Frame(right, now - 2, 1)
    with pytest.raises(SessionError, match="过期"):
        session.imaging_pair()
    r.latest.return_value = Frame(right, now - .5, 2)
    with pytest.raises(SessionError, match="同步"):
        session.imaging_pair()
    r.latest.return_value = Frame(right, now, 3)
    pair = session.imaging_pair()
    assert pair[2] is left and pair[3] is right


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
@pytest.mark.parametrize("matcher", MATCHERS)
def test_depth_rgb_and_units(rig, matcher):
    session, sid, left, _ = rig
    # The ideal plane is at 600.25 mm, so rounding Z to whole millimetres is detectable.
    session._calib["result"]["T"] = [[-60.025], [0], [0]]
    with TestClient(create_app(session)) as client:
        for width in (320, 160):
            response = client.get(FRAME, params={"sample_id": sid, "matcher": matcher, "width": width})
            assert response.status_code == 200
            assert response.headers["X-Matcher"] == matcher
            height = width * 3 // 4
            assert int(response.headers["X-Width"]) == width
            assert int(response.headers["X-Height"]) == height
            n = width * height
            assert response.headers["X-XYZ-Format"] == "float32-le-m"
            assert len(response.content) == n * 15
            xyz = np.frombuffer(response.content, "<f4", n * 3).reshape(height, width, 3)
            rgb = np.frombuffer(response.content, np.uint8, offset=xyz.nbytes).reshape(xyz.shape)
            valid = xyz[:, :, 2] > 0
            assert valid.sum() > n * .15
            assert np.all(xyz[~valid] == 0)
            assert np.median(xyz[valid, 2]) == pytest.approx(.60025, abs=.005)
            mm = xyz[valid] * 1000
            assert (np.abs(mm - np.rint(mm)) > .01).mean(axis=0).min() > .5
            if width == 320:
                np.testing.assert_array_equal(rgb, left[:, :, ::-1])
                y, x = np.nonzero(valid)
                np.testing.assert_allclose(xyz[valid, 0], (x - 159.5) * xyz[valid, 2] / 240, atol=1e-7)
                np.testing.assert_allclose(xyz[valid, 1], (y - 119.5) * xyz[valid, 2] / 240, atol=1e-7)


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
def test_live_requires_two_new_frames(rig, monkeypatch):
    session, sid, _, _ = rig
    pair = session.imaging_pair(sid)[:4]
    stamps = [1., 1.]
    monkeypatch.setattr(session, "imaging_pair", lambda _: (*pair, 0., stamps))
    imaging = Imaging()
    try:
        _, headers = imaging.frame(session)
        previous = headers["X-Frame"]
        assert imaging.frame(session, previous=previous) is None
        stamps[0] += .01
        assert imaging.frame(session, previous=previous) is None
        stamps[1] += .01
        assert imaging.frame(session, previous=previous) is not None
    finally:
        imaging.close()


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
def test_default_matches_oven3_accuracy(rig):
    session, sid, _, _ = rig
    with TestClient(create_app(session)) as client:
        default = client.get(FRAME, params={"sample_id": sid})
        assert default.status_code == 200
        assert default.content == client.get(FRAME, params={"sample_id": sid, "matcher": "stereo"}).content
        assert default.content != client.get(FRAME, params={"sample_id": sid, "matcher": "sgbm"}).content


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
@pytest.mark.parametrize("matcher", MATCHERS)
def test_match_isp_only_changes_matching_inputs(rig, matcher):
    session, _, left, right = rig
    # Same 600 mm plane with dim, unequal exposures.
    left = left // 5 + 6
    right = right // 7 + 5
    sample = session.store.add(left, right, Detection(False), Detection(False), 9, 6)
    session._calib["samples_version"] = session.store.version
    query = {"sample_id": sample["id"], "matcher": matcher}
    with TestClient(create_app(session)) as client:
        frames = []
        for enabled in (False, True, False):
            response = client.get(FRAME, params={**query, "match_isp": enabled})
            assert response.status_code == 200
            assert response.headers["X-Match-ISP"] == ("on" if enabled else "off")
            xyz = np.frombuffer(response.content, "<f4", left.size).reshape(left.shape)
            frames.append(xyz)
            rgb = np.frombuffer(response.content, "u1", offset=xyz.nbytes).reshape(left.shape)
            np.testing.assert_array_equal(rgb, left[:, :, ::-1])
            z = xyz[20:-20, 50:-20, 2]
            assert (abs(z - .600) <= .010).mean() > .8
        assert not np.array_equal(frames[0], frames[1])
        np.testing.assert_array_equal(frames[0], frames[2])
        assert client.get(FRAME, params={**query, "match_isp": "unknown"}).status_code == 422
        for side, original in (("left", left), ("right", right)):
            np.testing.assert_array_equal(session.store.load_image(sample, side), original)


def test_accuracy_profile_matches_original_evaluation():
    root = Path(__file__).resolve().parents[1]
    reference = root.parent / "stereo_vision/workspace/d405_oven3_6scenes/eval/stereo_config_adapted.json"
    if not reference.is_file():
        pytest.skip("未安装六场景评测数据")
    original = json.loads(reference.read_text(encoding="utf-8"))
    current = json.loads((root / "app/static/d405_oven3.json").read_text(encoding="utf-8"))
    for key in ("matcher_backend", "profile", "stereo", "working_depth_m", "min_disparity",
                "num_disparities", "depth"):
        assert current[key] == original[key]
    assert current["profiles"]["accuracy"] == original["profiles"]["accuracy"]
    assert current["output"]["render_depth_m"] == original["output"]["render_depth_m"]


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
def test_reset_reproduces_recorded_depth_images(rig, monkeypatch):
    repo = Path(__file__).resolve().parents[2] / "stereo_vision"
    data = repo / "workspace/d405_oven3_6scenes"
    calibration = repo / "test_package/resources/D405/stereo.yml"
    expected = sorted((data / "eval/depth_out").glob("*_depth.png"))
    if not calibration.is_file() or not expected or not (data / "data_oven3").is_dir():
        pytest.skip("未安装原始评测图像")
    assert len(expected) == 6
    # 已校正的 IR 输入使用原左内参、基线长度和恒等映射，避免再次改变像素位置。
    fs = cv2.FileStorage(str(calibration), cv2.FILE_STORAGE_READ)
    try:
        k = fs.getNode("M1").mat()
        baseline = np.linalg.norm(fs.getNode("T").mat()) * 1000
    finally:
        fs.release()
    session, *_ = rig
    result = {**session._calib["result"], "image_size": [640, 360], "K_left": k, "K_right": k,
              "T": [[-baseline], [0], [0]]}
    cfg = session.config_store.get()
    im = Imaging()
    try:
        for path in expected:
            tag = path.stem.removesuffix("_depth")
            pair = [cv2.imread(str(data / "data_oven3" / tag / f"ir_{side}_{tag}.png"))
                    for side in ("left", "right")]
            monkeypatch.setattr(session, "imaging_pair", Mock(return_value=(result, cfg, *pair, None, None)))
            im.frame(session, width=640, params={"p2": 320})
            buf, headers = im.frame(session, width=640)
            assert headers["X-Match-ISP"] == "off"
            z = np.frombuffer(buf, "<f4", 640 * 360 * 3).reshape(360, 640, 3)[:, :, 2]
            # 和原评测工具的毫米 PNG 使用相同的正数四舍五入规则。
            mm = np.floor(z.astype(float) * 1000 + .5)
            np.testing.assert_array_equal(mm, cv2.imread(str(path), cv2.IMREAD_UNCHANGED), err_msg=tag)
    finally:
        im.close()


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
@pytest.mark.parametrize("matcher", MATCHERS)
def test_reversed_order_live_samples_and_cache(rig, matcher, monkeypatch):
    session, sid, left, right = rig
    result = session._calib["result"]
    imaging = Imaging()
    try:
        expected, headers = imaging.frame(session, sid, matcher)
        assert headers["X-Reference-Camera"] == "left"
        # 采集时两路相机接反，新的标定也随之反向。
        rev = {**result, "created_at": 2., "T": [[60], [0], [0]]}
        cfg = session.config_store.get()
        stamps = (1., 2.)
        monkeypatch.setattr(session, "imaging_pair", lambda sample_id: (
            rev, cfg, right, left, None, None if sample_id else stamps,
        ))
        for sample in (sid, None, sid):
            data, headers = imaging.frame(session, sample, matcher)
            assert data == expected  # XYZ 和 RGB 逐像素相同
            assert headers["X-Reference-Camera"] == "right"
            if sample is None:
                assert imaging.frame(session, matcher=matcher, previous=headers["X-Frame"]) is None
        monkeypatch.undo()
        data, headers = imaging.frame(session, sid, matcher)
        assert headers["X-Reference-Camera"] == "left"
        assert data == expected
    finally:
        imaging.close()


def test_matcher_parameter_catalogue(rig):
    session, *_ = rig
    with TestClient(create_app(session)) as client:
        schemas = client.get("/api/imaging/parameters").json()
    assert set(schemas) == {"stereo", "stereo_precision", "census5", "rgb_near", "sgbm", "sgbm_detail",
                            "fastfoundationstereo"}
    assert not schemas["census5"]["match_isp"]
    assert schemas["census5"]["defaults"]["quantize_disparity"]
    for schema in schemas.values():
        fields = [f["key"] for group in schema["groups"] for f in group["fields"]]
        assert len(fields) == len(set(fields))
        assert set(fields) == schema["defaults"].keys()
    doc = json.loads((Path(__file__).parents[1] / "app/static/d405_oven3.json").read_text())
    effective = doc["stereo"] | doc["profiles"]["accuracy"]["stereo"]
    p = schemas["stereo"]["defaults"]
    assert effective.items() <= p.items()
    assert (p["p1"], p["p2"], p["gradient_clip"], p["gradient_scale"]) == (32, 512, 8, 6)
    assert [p["working_near_m"], p["working_far_m"]] == doc["working_depth_m"]
    assert [p["depth_min_m"], p["depth_max_m"]] == [.1, 6.5]
    assert schemas["stereo"]["match_isp"] is False
    precision = schemas["stereo_precision"]["defaults"]
    assert precision["refine_geometry"] is True and precision["temporal_fusion"] is True
    assert precision["history_gap_ms"] == 1200
    assert (precision["p1_factor"], precision["p2_factor"]) == (8, 72)
    assert precision["block_size"] == 3 and precision["photo_refine"] is True
    for key in ("min_disparity", "num_disparities", "working_near_m", "working_far_m", "depth_min_m", "depth_max_m"):
        assert precision[key] == p[key]
    for key, mode, block, p2 in (("sgbm", "3way", 5, 256), ("sgbm_detail", "hh", 3, 64)):
        p = schemas[key]["defaults"]
        assert (p["mode"], p["block_size"], p["p2_factor"]) == (mode, block, p2)
        assert "p2" not in p
    assert "temporal_fusion" in schemas["rgb_near"]["defaults"]
    ffs = schemas["fastfoundationstereo"]
    assert not ffs["match_isp"]
    assert (ffs["defaults"]["valid_iters"], ffs["defaults"]["max_disp"], ffs["defaults"]["scale"]) == (8, 192, 1.)


def test_invalid_matcher_parameters_rejected_before_computing(rig):
    session, *_ = rig
    with TestClient(create_app(session)) as client:
        for matcher, bad in [
            ("stereo", "null"), ("stereo", "[]"), ("sgbm", "{"),
            ("stereo", '{"p1":true}'), ("stereo", '{"paths":7}'),
            ("stereo", '{"p2":20}'), ("stereo", '{"check_radius":0}'),
            ("sgbm", '{"block_size":4}'), ("sgbm", '{"p1_factor":256}'),
            ("sgbm", '{"block_size":15,"p2_factor":256}'),
            ("sgbm_detail", '{"num_disparities":17}'), ("stereo", '{"min_disparity":1}'),
            ("rgb_near", '{"p1":32}'), ("rgb_near", '{"temporal_fusion":1}'),
            ("stereo", '{"working_near_m":1}'), ("stereo", '{"smooth_gate":NaN}'),
            ("stereo", '{"depth_max_m":0}'), ("stereo", '{"memory_limit_mib":8192}'),
            ("stereo_precision", '{"p2_factor":8}'), ("stereo_precision", '{"p1_factor":10,"p2_factor":9}'),
            ("stereo_precision", '{"block_size":4}'), ("stereo_precision", '{"num_disparities":17}'),
            ("stereo_precision", '{"min_disparity":3}'), ("stereo_precision", '{"working_near_m":1}'),
            ("stereo_precision", '{"depth_max_m":0}'), ("stereo_precision", '{"history_gap_ms":0}'),
            ("stereo_precision", '{"temporal_fusion":1}'), ("stereo_precision", '{"refine_geometry":"true"}'),
            ("stereo_precision", '{"photo_refine":0}'), ("stereo_precision", '{"unknown":true}'),
            ("census5", '{"census":8}'), ("census5", '{"box":9}'), ("census5", '{"p2":10}'),
            ("census5", '{"quantize_disparity":1}'), ("census5", '{"paths":5}'),
            ("fastfoundationstereo", '{"valid_iters":0}'), ("fastfoundationstereo", '{"scale":0.3}'),
            ("fastfoundationstereo", '{"max_disp":49}'), ("fastfoundationstereo", '{"p1":32}'),
            ("fastfoundationstereo", '{"device":"cpu"}'), ("fastfoundationstereo", '{"low_memory":1}'),
        ]:
            response = client.get(FRAME, params={"matcher": matcher, "params": bad})
            assert response.status_code == 400, (bad, response.text)
            assert response.json()["detail"]


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
@pytest.mark.parametrize("matcher", MATCHERS)
def test_matcher_overrides_and_reset_keep_original_rgb(rig, matcher):
    session, sid, left, _ = rig
    query = {"sample_id": sid, "matcher": matcher}
    with TestClient(create_app(session)) as client:
        schema = client.get("/api/imaging/parameters").json()[matcher]
        default = client.get(FRAME, params=query)
        assert default.status_code == 200
        assert default.headers["X-Match-ISP"] == ("on" if schema["match_isp"] else "off")
        split = left.size * 4
        assert any(default.content[:split])
        # The input plane is at 600 mm. A restricted disparity window excludes 24 px.
        for params in ({"num_disparities": 16}, {"depth_min_m": .1, "depth_max_m": .45}):
            data = client.get(FRAME, params={**query, "params": json.dumps(params)})
            assert data.status_code == 200
            assert data.content[split:] == default.content[split:]
            assert data.content[:split] != default.content[:split]
            if "depth_max_m" in params:
                assert not any(data.content[:split])
        assert client.get(FRAME, params={**query, "params": '{"num_disparities":320}'}).status_code == 400
        assert client.get(FRAME, params=query).content == default.content
        assert client.get(FRAME, params={**query, "params": json.dumps(schema["defaults"])}).content == default.content


@pytest.mark.skipif(not Imaging().has_rgb_near(), reason="需使用实验分支编译近距 RGB 算法")
def test_tuning_resets_near_history(rig, monkeypatch):
    session, sid, *_ = rig
    pair = session.imaging_pair(sid)[:4]
    stamps = [100., 100.]
    monkeypatch.setattr(session, "imaging_pair", lambda sample: (*pair, 0., stamps))
    im = Imaging()
    token = None
    try:
        for params, expected in [
            ({}, "off"), ({}, "on"),
            ({"temporal_fusion": False}, "off"), ({"temporal_fusion": False}, "off"),
            ({"history_gap_ms": 20}, "off"), ({"history_gap_ms": 20}, "off"),
            ({}, "off"), ({}, "on"),
        ]:
            stamps[0] += .05
            stamps[1] += .05
            _, headers = im.frame(session, matcher="rgb_near", previous=token, params=params)
            token = headers["X-Frame"]
            assert headers["X-Temporal"] == expected
    finally:
        im.close()


@NEEDS_PRECISION
def test_stereo_precision_two_planes_and_occlusion(rig, monkeypatch):
    session, sid, left, right = rig
    # A foreground strip with disparity 48 replaces the background with disparity 24.
    # Its right projection hides the left background between x=130 and x=153.
    right[:, 106:187] = left[:, 154:235]
    result, cfg = session.imaging_pair(sid)[:2]
    monkeypatch.setattr(session, "imaging_pair", lambda _: (result, cfg, left, right, None, None))
    im = Imaging()
    try:
        data, h = im.frame(session, sid, "stereo_precision")
        assert h["X-Geometry-Refined"] == "off"
        assert float(h["X-Baseline-Mm"]) == pytest.approx(60.)
        assert h["X-Temporal"] == "off"
        z = np.frombuffer(data, "<f4", left.size).reshape(left.shape)[20:-20, :, 2]
        assert (np.abs(z[:, 165:225] - .3) < .005).mean() > .8
        assert (np.abs(z[:, 60:120] - .6) < .005).mean() > .8
        assert (np.abs(z[:, 250:290] - .6) < .005).mean() > .8
        assert (z[:, 135:149] == 0).mean() > .5
    finally:
        im.close()


@NEEDS_PRECISION
def test_stereo_precision_geometry_cache_updates_projection_and_restores_original(rig, monkeypatch):
    session, sid, left, _ = rig
    original = session._calib["result"]
    report = {"used": True, "matches": 100, "before_px": 1.6, "after_px": .25}
    baseline = 60.9

    def candidate(result, store):
        assert result is original and store is session.store
        return {**result, "baseline_mm": baseline, "T": [[-baseline], [0], [0]]}, report

    refine = Mock(side_effect=candidate)
    monkeypatch.setattr("app.imaging.refine_calibration", refine)
    im = Imaging()

    def check(enabled, **overrides):
        data, headers = im.frame(session, sid, "stereo_precision", params=overrides)
        assert headers["X-Geometry-Refined"] == ("on" if enabled else "off")
        assert float(headers["X-Baseline-Mm"]) == pytest.approx(baseline if enabled else 60.)
        if enabled:
            assert float(headers["X-Epipolar-Before"]) == pytest.approx(report["before_px"])
            assert float(headers["X-Epipolar-After"]) == pytest.approx(report["after_px"])
        else:
            assert "X-Epipolar-Before" not in headers and "X-Epipolar-After" not in headers
        # The cache must update the actual triangulation, including after switching back.
        z = np.frombuffer(data, "<f4", left.size).reshape(left.shape)[60:180, 100:260, 2]
        assert np.median(z) == pytest.approx(baseline / 100 if enabled else .6, abs=.003)

    try:
        check(False, refine_geometry=False)
        assert not refine.called
        check(True)
        check(True, block_size=5)
        assert refine.call_count == 1
        check(False, refine_geometry=False)
        im.frame(session, sid, "stereo")
        check(True)
        assert refine.call_count == 1
        original["created_at"] += 1.
        check(True)
        assert refine.call_count == 2
        baseline = 59.1
        session.store.version += 1
        session._calib["samples_version"] = session.store.version
        check(True)
        assert refine.call_count == 3
        assert original["T"] == [[-60], [0], [0]]
    finally:
        im.close()


@NEEDS_PRECISION
def test_stereo_precision_refetches_live_pair_and_rejects_changed_calibration(rig, monkeypatch):
    session, sid, *_ = rig
    original, cfg, left, right, *_ = session.imaging_pair(sid)
    changed = {**original, "created_at": original["created_at"] + 1}
    initial = (original, cfg, left, right, 0., (1., 1.))
    refreshed = (changed, cfg, left, right, 0., (2., 2.))
    fetch = Mock(side_effect=[initial, refreshed, refreshed, (*refreshed[:-1], (3., 3.))])
    monkeypatch.setattr(session, "imaging_pair", fetch)
    im = Imaging()
    try:
        with pytest.raises(SessionError) as exc:
            im.frame(session, matcher="stereo_precision")
        assert exc.value.code == 409
        _, headers = im.frame(session, matcher="stereo_precision")
        assert headers["X-Frame"] == "3000000-3000000"
        assert headers["X-Temporal"] == "off"
    finally:
        im.close()


@NEEDS_PRECISION
def test_stereo_precision_history_never_reuses_disappeared_depth(rig, monkeypatch):
    session, sid, left, right = rig
    result, cfg = session.imaging_pair(sid)[:2]
    stamp = 10.
    monkeypatch.setattr(session, "imaging_pair", lambda _: (result, cfg, left, right, 0., (stamp, stamp)))
    im = Imaging()
    previous = None
    try:
        # Plane moves toward the camera, then the right camera loses texture for one frame.
        for disparity, depth in [(24, .6), (48, .3), (0, 0.), (24, .6)]:
            stamp += .05
            right.fill(0)
            if disparity:
                right[:, :-disparity] = left[:, disparity:]
            data, headers = im.frame(session, matcher="stereo_precision", previous=previous)
            assert headers["X-Temporal"] == ("on" if previous else "off")
            previous = headers["X-Frame"]
            z = np.frombuffer(data, "<f4", left.size).reshape(left.shape)[20:-20, 60:-20, 2]
            if disparity:
                assert (np.abs(z - depth) < .005).mean() > .8
            else:
                assert not np.any(z)
    finally:
        im.close()


@NEEDS_PRECISION
def test_stereo_precision_history_is_scoped_to_live_settings_and_frame_identity(rig, monkeypatch):
    session, sid, *_ = rig
    pair = session.imaging_pair(sid)[:4]
    stamps = [10., 10.]
    monkeypatch.setattr(session, "imaging_pair", lambda sample: (*pair, 0., None if sample else stamps))
    im = Imaging()
    previous = None

    def step(expected, dt=.05, sample=None, matcher="stereo_precision", isp=True, **params):
        nonlocal previous
        stamps[0] += dt
        stamps[1] += dt
        _, headers = im.frame(session, sample, matcher, previous=previous, params=params, match_isp=isp)
        assert headers["X-Temporal"] == expected
        previous = headers["X-Frame"]

    try:
        step("off")
        step("on", dt=1.1)
        step("off", dt=1.25)
        step("off", sample=sid)
        step("off")
        step("on")
        step("off", matcher="stereo")
        step("off")
        step("on")
        step("off", isp=False)
        step("off", isp=False, block_size=5)
        step("on", isp=False, block_size=5)
        step("off", history_gap_ms=100)
        step("off", dt=.15, history_gap_ms=100)
        step("on", history_gap_ms=100)
        step("off", temporal_fusion=False)
        step("off", temporal_fusion=False)
        step("off")
        step("on")
        previous = None
        step("off")
    finally:
        im.close()


def test_ffs_optional_runtime_never_substitutes_another_matcher(rig, monkeypatch):
    session, sid, *_ = rig
    monkeypatch.setattr(FoundationWorker, "available", lambda self: False)
    with TestClient(create_app(session)) as client:
        assert not client.get("/api/status").json()["fastfoundationstereo_available"]
        res = client.get(FRAME, params={"sample_id": sid, "matcher": "fastfoundationstereo"})
        assert res.status_code == 503
        assert "Fast-FoundationStereo" in res.json()["detail"]


@pytest.mark.skipif(not library_path().is_file(), reason="需先编译 native 成像库")
def test_ffs_rectified_inputs_projection_and_switch(rig, monkeypatch):
    session, sid, left, right = rig
    monkeypatch.setattr(FoundationWorker, "available", lambda self: True)
    predictions = []

    def predict(self, first, second, values):
        predictions.append((first, second, values))
        disp = np.full(first.shape[:2], 24.125, np.float32)
        disp[30, 100:104] = (np.nan, -1, 0, np.inf)
        return disp, "cuda"

    monkeypatch.setattr(FoundationWorker, "predict", predict)
    query = {"sample_id": sid, "matcher": "fastfoundationstereo"}
    with TestClient(create_app(session)) as client:
        assert client.get("/api/status").json()["fastfoundationstereo_available"]
        old = {"sample_id": sid, "matcher": "sgbm", "params": '{"block_size":3}'}
        original = client.get(FRAME, params=old)
        res = client.get(FRAME, params=query)
        assert res.status_code == 200
        assert res.headers["X-Inference-Device"] == "cuda"
        assert res.headers["X-Matcher"] == "fastfoundationstereo"
        assert res.headers["X-Match-ISP"] == "off"
        first, second, values = predictions[-1]
        np.testing.assert_array_equal(first, left)
        np.testing.assert_array_equal(second, right)
        assert values["max_disp"] == 192
        xyz = np.frombuffer(res.content, "<f4", left.size).reshape(left.shape)
        assert np.all(xyz[:, :25] == 0) and np.all(xyz[30, 100:104] == 0)
        assert xyz[100, 150, 2] == pytest.approx(240 * .060 / 24.125, abs=1e-6)
        assert res.content[left.size * 4:] == left[..., ::-1].tobytes()
        overrides = dict(valid_iters=3, scale=.5, max_disp=96, low_memory=True, depth_max_m=.4)
        alt = client.get(FRAME, params={**query, "match_isp": True, "params": json.dumps(overrides)})
        assert alt.status_code == 200
        assert not any(alt.content[:left.size * 4])
        assert alt.content[left.size * 4:] == res.content[left.size * 4:]
        first, second, values = predictions[-1]
        assert overrides.items() <= values.items()
        for im in (first, second):
            np.testing.assert_array_equal(im[:, :, 0], im[:, :, 2])
        assert client.get(FRAME, params=query).content == res.content
        assert client.get(FRAME, params=old).content == original.content
        rev = {**session._calib["result"], "created_at": 2., "T": [[60], [0], [0]]}
        cfg = session.config_store.get()
        monkeypatch.setattr(session, "imaging_pair", lambda sid: (rev, cfg, right, left, 0., (1., 2.)))
        live = client.get(FRAME, params={"matcher": "fastfoundationstereo"})
        assert live.headers["X-Reference-Camera"] == "right"
        assert live.content == res.content
        np.testing.assert_array_equal(predictions[-1][0], left)
        np.testing.assert_array_equal(predictions[-1][1], right)


@pytest.mark.skipif(not Imaging().has_ffs(), reason="需要配置 Fast-FoundationStereo 模型和独立推理环境")
def test_ffs_real_model_depth_after_scaling(rig):
    session, sid, left, _ = rig
    imaging = Imaging()
    try:
        for overrides in ({}, {"scale": .5, "valid_iters": 3, "max_disp": 96, "low_memory": True}):
            buf, headers = imaging.frame(session, sid, "fastfoundationstereo", params=overrides)
            assert headers["X-Inference-Device"] in ("cpu", "cuda")
            xyz = np.frombuffer(buf, "<f4", count=left.size).reshape(left.shape)
            assert np.median(xyz[60:180, 100:260, 2]) == pytest.approx(.6, abs=.01)
    finally:
        imaging.close()
