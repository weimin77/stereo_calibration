from io import BytesIO
from types import SimpleNamespace

import cv2
import numpy as np

from app import windows_camera as win
from app import windows_devices


def test_identical_windows_cameras_keep_ids_when_reordered(monkeypatch):
    def listing(paths):
        return "".join(f'[dshow] "same model" (video)\r\n[dshow] Alternative name "{p}"\r\n'
                       for p in paths).encode()

    result = SimpleNamespace(stderr=listing(["a", "b"]))
    monkeypatch.setattr(windows_devices.subprocess, "run", lambda *a, **kw: result)
    first = windows_devices.windows_cameras("ffmpeg.exe")
    result.stderr = listing(["b", "a"])
    second = windows_devices.windows_cameras("ffmpeg.exe")
    assert len(first) == 2
    assert {k: v[1] for k, v in first.items()} == {k: v[1] for k, v in second.items()}


def test_mjpeg_split_markers_and_partial_frame():
    class Pipe(BytesIO):
        def read1(self, n):
            return super().read1(3)

    frame = b"\xff\xd8abcdef\xff\xd9"
    pipe = Pipe(b"ab" + frame + b"\xff\xd8partial" + frame + frame[:6])
    assert list(win.mjpeg_frames(pipe)) == [frame, frame]


def _jpeg():
    image = np.random.default_rng(7).integers(256, size=(120, 160, 3), dtype=np.uint8)
    return cv2.imencode(".jpg", image)[1].tobytes()


def test_strict_mjpeg_handles_valid_gray_and_truncated_scan(capfd):
    data = _jpeg()
    # JPEG 首尾和尺寸均正确，但扫描数据不完整，宽松解码器会补齐尾部。
    damaged = data[:len(data) // 2] + data[-2:]
    assert win.decode_mjpeg(damaged, 160, 120) is None
    assert win.decode_mjpeg(b"\xff\xd8broken\xff\xd9", 160, 120) is None
    assert win.decode_mjpeg(data, 320, 240) is None
    assert not capfd.readouterr().err
    expected = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    np.testing.assert_allclose(win.decode_mjpeg(data, 160, 120), expected, atol=1)
    gray = np.full((120, 160, 3), 128, np.uint8)
    np.testing.assert_array_equal(win.decode_mjpeg(cv2.imencode(".jpg", gray)[1].tobytes(), 160, 120), gray)


def test_mjpeg_stream_rejects_bad_frames_and_recovers(monkeypatch):
    stream = win.WindowsCameraStream("left", "dshow:test", 160, 120, 30, "ffmpeg", "camera")
    good = _jpeg()
    partial = good[:len(good) // 2]
    corrupt = partial + good[-2:]
    now = [1.]
    monkeypatch.setattr(win, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class Pipe:
        def chunks(self):
            yield partial + corrupt
            assert stream.status()["mjpeg_dropped"] == 2
            assert not stream.status()["connected"] and stream.latest() is None
            yield good
            first = stream.latest()
            assert first.seq == 1 and stream.status()["connected"]
            yield good  # 同一采样窗口内跳过，不算坏帧
            now[0] += .04
            yield corrupt
            assert stream.latest() is first and first.timestamp == 1.
            now[0] += 1.
            yield corrupt
            assert stream.latest() is None and stream.status()["error"]
            yield good
            stream._stop.set()

        def read1(self, n):
            return next(parts, b"")

    pipe = Pipe()
    parts = pipe.chunks()

    class Process:
        stdout = pipe

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return 0

    monkeypatch.setattr(win.subprocess, "Popen", lambda *a, **kw: Process())
    stream._run()
    assert stream.latest().seq == 2
    status = stream.status()
    assert status["connected"] and status["error"] is None
    assert status["mjpeg_dropped"] == 4
    raw = win.WindowsCameraStream("right", "dshow:test", 160, 120, 30, "ffmpeg", "camera", "yuyv422")
    assert "mjpeg_dropped" not in raw.status()
