from io import BytesIO
from types import SimpleNamespace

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
