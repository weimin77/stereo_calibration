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
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.checkerboard import Detection
from app.samples import SampleStore
from app.synthetic import BoardSpec, VirtualStereoRig


def samples(data):
    store = SampleStore(data)
    rig = VirtualStereoRig(640, 480)
    board = BoardSpec(9, 6, 25.)
    for rvec, tvec in rig.sample_poses(board, 14, seed=17):
        images = [rig.render_side(side, rvec, tvec, board) for side in ("left", "right")]
        store.add(*images, Detection(False), Detection(False), 9, 6)


def test_release(root):
    exe = root / "StereoCalibration.exe"
    samples(root / "data")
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
    for key in ("PYTHONPATH", "VIRTUAL_ENV", "STEREO_CALIB_DATA"):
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
        assert not status["any_active"] and status["samples"]["count"] == 14
        assert b"imaging" not in request("/openapi.json").read()
        assert b"calibration-page" in request("/").read()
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
