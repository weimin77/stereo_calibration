"""使用 Windows FFmpeg 通过 DirectShow 读取相机原生 MJPEG 或 YUY2。"""

import secrets
import subprocess
import time

import cv2
import numpy as np

from .camera import CameraStream, Frame


def mjpeg_frames(pipe):
    buf = bytearray()
    while chunk := pipe.read1(65536):
        buf.extend(chunk)
        while (end := buf.find(b"\xff\xd9")) >= 0:
            start = buf.rfind(b"\xff\xd8", 0, end)
            if start >= 0:
                yield bytes(buf[start:end + 2])
            del buf[:end + 2]
        if len(buf) > 32 * 1024 * 1024:
            raise OSError("MJPEG 帧异常")


def yuy2_frames(pipe, width, height):
    size = width * height * 2
    while len(data := pipe.read(size)) == size:
        yield data


class WindowsCameraStream(CameraStream):
    def __init__(self, side, device, width, height, fps, exe, path, capture_format="mjpeg", driver_fps=0):
        super().__init__(side, device, width, height, fps)
        self.exe = exe
        self.path = path
        self.capture_format = capture_format
        self.driver_fps = driver_fps
        self.control_id = None
        self.process = None

    def status(self):
        info = super().status()
        info["kind"] = "dshow"
        info["control_id"] = self.control_id if info["connected"] else None
        return info

    def stop(self, timeout=2.0):
        self._stop.set()
        proc = self.process
        if proc and proc.poll() is None:
            proc.terminate()
        super().stop(timeout)

    def _args(self):
        args = [self.exe, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "dshow", "-video_size", f"{self.requested_width}x{self.requested_height}"]
        if self.driver_fps:
            args.extend(["-framerate", str(self.driver_fps)])
        raw = self.capture_format == "yuyv422"
        args.extend(["-pixel_format", "yuyv422"] if raw else ["-vcodec", "mjpeg"])
        return [*args, "-i", f"video={self.path}", "-c:v", "copy",
                "-f", "rawvideo" if raw else "mjpeg", "pipe:1"]

    def _run(self):
        args = self._args()
        raw = self.capture_format == "yuyv422"
        w, h = self.requested_width, self.requested_height
        while not self._stop.is_set():
            try:
                with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                    self.process = proc
                    self.control_id = secrets.token_hex(12)
                    last_tick = -1
                    try:
                        frames = yuy2_frames(proc.stdout, w, h) if raw else mjpeg_frames(proc.stdout)
                        for data in frames:
                            if self._stop.is_set():
                                break
                            now = time.monotonic()
                            # 左右使用同一单调时钟的采样窗口，避免各自从启动时间开始抽帧。
                            tick = int(now * self.requested_fps)
                            if tick == last_tick:
                                continue
                            buf = np.frombuffer(data, np.uint8)
                            image = (cv2.cvtColor(buf.reshape(h, w, 2), cv2.COLOR_YUV2BGR_YUY2)
                                     if raw else cv2.imdecode(buf, cv2.IMREAD_COLOR))
                            if image is None or image.shape[:2] != (self.requested_height, self.requested_width):
                                continue
                            last_tick = tick
                            with self._lock:
                                self._seq += 1
                                self._frame = Frame(image, now, self._seq)
                                self._timestamps.append(now)
                                self._height, self._width = image.shape[:2]
                                self._state, self._error = "connected", None
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
                        self.process = None
            except OSError:
                pass
            if not self._stop.is_set():
                self._set_state("reconnecting", "请在其他工作台点「断开」，关闭占用相机的程序。仍未出图请检查采集格式、分辨率和驱动帧率。")
                self._stop.wait(2)
