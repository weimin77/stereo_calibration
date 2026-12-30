"""使用 Windows FFmpeg 通过 DirectShow 读取相机原生 MJPEG 或 YUY2。"""

import secrets
import subprocess
import time

import cv2
import numpy as np
import simplejpeg

from .camera import CameraStream, Frame


def mjpeg_frames(pipe, on_incomplete=None):
    buf = bytearray()
    while chunk := pipe.read1(65536):
        buf.extend(chunk)
        while (end := buf.find(b"\xff\xd9")) >= 0:
            start = buf.rfind(b"\xff\xd8", 0, end)
            if start >= 0:
                # 前一帧缺少 EOI 时，只解码最后一个 SOI 开始的完整帧。
                if start and on_incomplete:
                    for _ in range(buf.count(b"\xff\xd8", 0, start)):
                        on_incomplete()
                yield bytes(buf[start:end + 2])
            elif on_incomplete:
                on_incomplete()
            del buf[:end + 2]
        if len(buf) > 32 * 1024 * 1024:
            raise OSError("MJPEG 帧异常")


def decode_mjpeg(data, width, height):
    # 即使有首尾标记，压缩数据仍可能缺失。宽松解码会用灰块补齐并返回正常尺寸。
    try:
        if simplejpeg.decode_jpeg_header(data, strict=True)[:2] != (height, width):
            return None
        return simplejpeg.decode_jpeg(data, colorspace="BGR", strict=True)
    except ValueError:
        return None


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
        self._mjpeg_dropped = 0

    def status(self):
        info = super().status()
        info["kind"] = "dshow"
        info["control_id"] = self.control_id if info["connected"] else None
        if self.capture_format == "mjpeg":
            with self._lock:
                info["mjpeg_dropped"] = self._mjpeg_dropped
        return info

    def _reject_mjpeg(self):
        with self._lock:
            self._mjpeg_dropped += 1
            # 单次丢帧保留上一张有效图的原时间戳，持续损坏则停止使用旧画面。
            if self._frame is None or time.monotonic() - self._frame.timestamp > 1:
                self._frame = None
                self._timestamps.clear()
                self._state = "connecting"
                self._error = "正在丢弃损坏的 MJPEG 帧，请检查相机和 USB 连接。"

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
                        frames = (yuy2_frames(proc.stdout, w, h) if raw
                                  else mjpeg_frames(proc.stdout, self._reject_mjpeg))
                        for data in frames:
                            if self._stop.is_set():
                                break
                            now = time.monotonic()
                            # 左右使用同一单调时钟的采样窗口，避免各自从启动时间开始抽帧。
                            tick = int(now * self.requested_fps)
                            if tick == last_tick:
                                continue
                            if raw:
                                buf = np.frombuffer(data, np.uint8)
                                image = cv2.cvtColor(buf.reshape(h, w, 2), cv2.COLOR_YUV2BGR_YUY2)
                            else:
                                image = decode_mjpeg(data, w, h)
                                if image is None:
                                    self._reject_mjpeg()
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


class SideBySideStream(WindowsCameraStream):
    """两眼共享一个 DirectShow 采集线程。调用方在会话锁内取整对图像。"""

    _pair = None

    def latest_pair(self):
        frame = self.latest()
        if frame is None:
            self._pair = None
            return None, None
        if self._pair is None or self._pair[0].seq != frame.seq:
            # 切片带有合帧的行跨度。原生匹配库要求每只眼都是连续的 BGR 数组。
            mid = self.requested_width // 2
            self._pair = tuple(
                Frame(np.ascontiguousarray(eye), frame.timestamp, frame.seq)
                for eye in (frame.image[:, :mid], frame.image[:, mid:])
            )
        return self._pair

    def eye_status(self, side):
        info = self.status()
        info.update(side=side, shared=True, width=info["width"] // 2,
                    requested_width=self.requested_width // 2)
        return info
