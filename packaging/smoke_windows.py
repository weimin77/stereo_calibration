"""在 Windows 构建环境下解压并测试成品。所有测试均使用合成图，无需连接相机。"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.calibration import save_result
from app.checkerboard import Detection
from app.samples import SampleStore
from app.synthetic import BoardSpec, VirtualStereoRig

EXPECTED = {"stereo", "census5", "stereo_precision", "rgb_near", "sgbm", "sgbm_detail"}


def samples(data):
    store = SampleStore(data)
    # A textured plane at 480 px * 60 mm / 48 px = 600 mm, plus 14 calibration views.
    left = np.random.default_rng(42).integers(256, size=(480, 640, 3), dtype=np.uint8)
    right = np.zeros_like(left)
    right[:, :-48] = left[:, 48:]
    sid = store.add(left, right, Detection(False), Detection(False), 9, 6)["id"]
    k = [[480, 0, 319.5], [0, 480, 239.5], [0, 0, 1]]
    save_result({
        "created_at": 1., "image_size": [640, 480], "rectify_alpha": 0.,
        "board": {"cols": 9, "rows": 6, "square_size_mm": 25.},
        "samples_used": [sid], "K_left": k, "K_right": k, "D_left": [0.] * 5, "D_right": [0.] * 5,
        "R": np.eye(3).tolist(), "T": [[-60], [0], [0]],
    }, data / "results")
    rig = VirtualStereoRig(640, 480)
    board = BoardSpec(9, 6, 25.)
    for rvec, tvec in rig.sample_poses(board, 14, seed=17):
        images = [rig.render_side(side, rvec, tvec, board) for side in ("left", "right")]
        store.add(*images, Detection(False), Detection(False), 9, 6)
    return sid


def test_release(root):
    exe = root / "StereoCalibration.exe"
    sid = samples(root / "data")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    opener = build_opener(ProxyHandler({}))

    def request(path, data=None):
        payload = None if data is None else json.dumps(data).encode()
        req = Request(f"http://127.0.0.1:{port}" + path, payload, {"Content-Type": "application/json"})
        return opener.open(req, timeout=40)

    system = Path(os.environ["SystemRoot"])
    env = dict(os.environ, PATH=os.pathsep.join(map(str, (system / "System32", system,
               system / "System32/WindowsPowerShell/v1.0"))))
    for key in ("PYTHONPATH", "VIRTUAL_ENV", "STEREO_CALIB_DATA", "STEREO_IMAGING_LIB"):
        env.pop(key, None)
    proc = subprocess.Popen([exe, "--no-browser", "--no-connect", "--port", str(port)], cwd=root, env=env)
    try:
        for _ in range(150):
            assert proc.poll() is None, "Startup failed"
            try:
                status = json.load(request("/api/status"))
                break
            except HTTPError:
                raise
            except OSError:
                time.sleep(.2)
        else:
            raise TimeoutError("Startup timeout")
        assert not status["any_active"] and status["samples"]["count"] == 15
        assert set(json.load(request("/api/imaging/parameters"))) == EXPECTED
        for url in ("/", "/static/imaging.js", "/static/matcher.js", "/openapi.json", "/api/status"):
            content = request(url).read().lower()
            assert b"fastfoundation" not in content and b"pytorch" not in content
        try:
            request("/api/imaging/frame?matcher=fastfoundationstereo")
        except HTTPError as exc:
            assert exc.code == 422
        else:
            raise AssertionError("Unexpected matcher accepted")
        for name in sorted(EXPECTED):
            query = {"matcher": name, "width": 640, "sample_id": sid}
            if name == "sgbm":
                query["params"] = '{"block_size":3}'
            with request("/api/imaging/frame?" + urlencode(query)) as response:
                assert response.headers["X-Matcher"] == name
                assert response.headers["X-XYZ-Format"] == "float32-le-m"
                frame = response.read()
            assert len(frame) == 640 * 480 * 15
            xyz = np.frombuffer(frame, "<f4", 640 * 480 * 3).reshape(-1, 3)
            depths = xyz[xyz[:, 2] > 0, 2]
            print(name, len(depths), "points, median (m)", float(np.median(depths)), flush=True)
            assert len(depths) > 50000 and abs(float(np.median(depths)) - .6) < .005
        request("/api/calibrate", {"fix_intrinsics": True, "alpha": 0}).read()
        for _ in range(300):
            state = json.load(request("/api/calibration"))
            if state["state"] != "running":
                break
            time.sleep(.2)
        assert state["state"] == "done", state["error"]
        result = state["result"]
        print("Calibration", result["num_samples_used"], "pairs, RMS", result["rms_stereo"], flush=True)
        assert result["num_samples_used"] == 14 and result["rms_stereo"] < .5
        assert request("/api/calibration/export?format=stereo_vision").read().startswith(b"PK")
    except HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        raise
    finally:
        proc.terminate()
        proc.wait(timeout=10)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="双目 测试") as tmp:
        with zipfile.ZipFile(ROOT / "dist/StereoCalibration-Windows-x64.zip") as archive:
            assert all(not s.startswith("StereoCalibration/data/") for s in archive.namelist())
            archive.extractall(tmp)
        test_release(Path(tmp) / "StereoCalibration")
