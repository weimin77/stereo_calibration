"""标定样本（左右配对图像）的持久化管理。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from .checkerboard import Detection

THUMB_WIDTH = 360


class SampleStore:
    def __init__(self, root: Path):
        self.root = Path(root) / "samples" / "default"
        self.left_dir = self.root / "left"
        self.right_dir = self.root / "right"
        self.thumb_dir = self.root / "thumbs"
        for d in (self.left_dir, self.right_dir, self.thumb_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.root / "samples.json"
        self._lock = threading.RLock()
        self._samples: list[dict] = []
        self._next_index = 1
        self.version = 1
        self._load()

    # ---- 持久化 ----
    def _load(self) -> None:
        if not self.meta_path.exists():
            return
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            samples = []
            for s in raw.get("samples", []):
                left = self.root / s.get("left_file", "")
                right = self.root / s.get("right_file", "")
                if left.is_file() and right.is_file():
                    samples.append(s)
            self._samples = sorted(samples, key=lambda s: s.get("index", 0))
            max_idx = max((s.get("index", 0) for s in self._samples), default=0)
            self._next_index = max(int(raw.get("next_index", 1)), max_idx + 1)
            self.version = max(2, int(raw.get("version", 1)) + 1)
        except Exception:
            self._samples = []
            self._next_index = 1

    def _save_meta(self) -> None:
        data = {
            "next_index": self._next_index,
            "version": self.version,
            "samples": self._samples,
        }
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.meta_path)

    # ---- 查询 ----
    def list(self) -> list[dict]:
        with self._lock:
            return [dict(s) for s in sorted(self._samples, key=lambda s: s.get("index", 0))]

    def get(self, sample_id: str) -> dict | None:
        with self._lock:
            for s in self._samples:
                if s["id"] == sample_id:
                    return dict(s)
        return None

    def count(self) -> int:
        with self._lock:
            return len(self._samples)

    def image_path(self, sample: dict, side: str) -> Path:
        return self.root / sample[f"{side}_file"]

    def load_image(self, sample: dict, side: str) -> np.ndarray:
        path = self.image_path(sample, side)
        # Python 负责打开文件，支持 Windows 中文解压目录。
        data = np.frombuffer(path.read_bytes(), dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        if img is None:
            raise FileNotFoundError(f"样本图像损坏或丢失: {path.name}")
        return img

    # ---- 增删 ----
    def add(self, left_image: np.ndarray, right_image: np.ndarray,
            left_det: Detection, right_det: Detection,
            board_cols: int, board_rows: int) -> dict:
        with self._lock:
            idx = self._next_index
            sid = f"s{idx:04d}"
            while True:
                left_path = self.left_dir / f"{sid}.png"
                right_path = self.right_dir / f"{sid}.png"
                if left_path.exists() or right_path.exists():
                    idx += 1
                    sid = f"s{idx:04d}"
                else:
                    break
            self._write_png(left_path, left_image)
            self._write_png(right_path, right_image)
            self._write_thumb(sid, "left", left_image)
            self._write_thumb(sid, "right", right_image)

            h, w = left_image.shape[:2]
            created = time.time()
            sample = {
                "id": sid,
                "index": idx,
                "created_at": created,
                "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created)),
                "left_file": f"left/{sid}.png",
                "right_file": f"right/{sid}.png",
                "width": w,
                "height": h,
                "left_corners": int(len(left_det.corners)) if left_det.corners is not None else 0,
                "right_corners": int(len(right_det.corners)) if right_det.corners is not None else 0,
                "left_ok": bool(left_det.ok),
                "right_ok": bool(right_det.ok),
                "board_cols": board_cols,
                "board_rows": board_rows,
            }
            self._next_index = idx + 1
            self._samples.append(sample)
            self.version += 1
            self._save_meta()
            return dict(sample)

    def delete(self, sample_id: str) -> bool:
        with self._lock:
            target = None
            for s in self._samples:
                if s["id"] == sample_id:
                    target = s
                    break
            if target is None:
                return False
            self._samples.remove(target)
            for path in (
                self.image_path(target, "left"),
                self.image_path(target, "right"),
                self.thumb_dir / f"{sample_id}_left.jpg",
                self.thumb_dir / f"{sample_id}_right.jpg",
            ):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.version += 1
            self._save_meta()
            return True

    def clear(self) -> int:
        with self._lock:
            n = len(self._samples)
            for d in (self.left_dir, self.right_dir, self.thumb_dir):
                for path in d.glob("*"):
                    try:
                        if path.is_file():
                            path.unlink()
                    except OSError:
                        pass
            self._samples = []
            self._next_index = 1
            self.version += 1
            self._save_meta()
            return n

    # ---- 缩略图 ----
    def thumbnail(self, sample: dict, side: str) -> bytes:
        sid = sample["id"]
        thumb_path = self.thumb_dir / f"{sid}_{side}.jpg"
        if thumb_path.is_file():
            return thumb_path.read_bytes()
        img = self.load_image(sample, side)
        data = self.encode_thumb(img)
        try:
            thumb_path.write_bytes(data)
        except OSError:
            pass
        return data

    # ---- 内部工具 ----
    @staticmethod
    def _write_png(path: Path, image: np.ndarray) -> None:
        ok, buf = cv2.imencode(".png", image)
        if not ok:
            raise RuntimeError("图像编码失败")
        tmp = path.with_suffix(".png.tmp")
        buf.tofile(str(tmp))
        tmp.replace(path)

    @staticmethod
    def encode_thumb(image: np.ndarray) -> bytes:
        h, w = image.shape[:2]
        scale = min(1.0, THUMB_WIDTH / float(w))
        if scale < 1.0:
            image = cv2.resize(image, (int(round(w * scale)), int(round(h * scale))),
                               interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if not ok:
            raise RuntimeError("缩略图编码失败")
        return buf.tobytes()

    def _write_thumb(self, sid: str, side: str, image: np.ndarray) -> None:
        data = self.encode_thumb(image)
        (self.thumb_dir / f"{sid}_{side}.jpg").write_bytes(data)
