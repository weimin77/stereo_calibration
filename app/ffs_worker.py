"""Fast-FoundationStereo inference process. Only trusted local assets are loaded."""

import hashlib
import json
import os
import sys
from pathlib import Path

# 23-36-37 is a serialized Python module, not a weights-only checkpoint.
CHECKPOINT_SHA256 = "af0658f289ec840b292645f8d5538978f06e8cabaa1fd31e84acc91af268e990"


def run(upstream, checkpoint, device, stream, output):
    os.environ["TORCH_COMPILE_DISABLE"] = "1"
    os.environ["TORCHDYNAMO_DISABLE"] = "1"
    os.environ["HF_HUB_OFFLINE"] = "1"
    sys.path.insert(0, str(upstream))
    import cv2
    import numpy as np
    import torch

    # Importing the model registers its serialized class aliases.
    import core.foundation_stereo  # noqa: F401
    from core.utils.utils import InputPadder

    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    if device not in ("cuda", "cpu"):
        raise ValueError("FFS_DEVICE must be auto, cuda or cpu")
    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA 不可用，请检查显卡驱动和推理环境")
    torch.set_num_threads(min(os.cpu_count() or 1, 6))
    torch.set_num_interop_threads(1)
    cv2.setNumThreads(1)
    with checkpoint.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != CHECKPOINT_SHA256:
            raise ValueError("Fast-FoundationStereo 23-36-37 模型文件校验失败")
        f.seek(0)
        model = torch.load(f, map_location="cpu", weights_only=False).float().to(device).eval()
    model.dtype = torch.float32

    @torch.inference_mode()
    def predict(pair, cfg):
        _, h, w, _ = pair.shape
        scale = cfg["scale"]
        ih, iw = round(h * scale), round(w * scale)
        if (ih, iw) != (h, w):
            pair = np.stack([cv2.resize(im, (iw, ih), interpolation=cv2.INTER_AREA) for im in pair])
        # The demo expects unnormalized RGB in [0,255] and pads symmetrically to 32.
        images = torch.from_numpy(pair[..., ::-1].copy()).to(device).permute(0, 3, 1, 2).float()
        padder = InputPadder(images.shape, divis_by=32, force_square=False)
        left, right = padder.pad(images[:1], images[1:])
        amp = device == "cuda" and cfg["mixed_precision"]
        model.args.mixed_precision = amp
        model.args.valid_iters = cfg["valid_iters"]
        model.args.max_disp = cfg["max_disp"]
        model.args.low_memory = cfg["low_memory"]
        with torch.amp.autocast("cuda", enabled=amp, dtype=torch.float16):
            disp = model(left, right, iters=cfg["valid_iters"], test_mode=True,
                         low_memory=cfg["low_memory"], optimize_build_volume="pytorch1")
        result = padder.unpad(disp.float())[0, 0].cpu().numpy()
        if result.shape != (ih, iw) or not np.isfinite(result).all():
            raise RuntimeError("视差输出尺寸或数值异常，请关闭混合精度后重试")
        if iw != w or ih != h:
            result = cv2.resize(result, (w, h), interpolation=cv2.INTER_LINEAR) * (w / iw)
        return np.ascontiguousarray(result, dtype="<f4")

    output.write(b'{"ready":true}\n')
    output.flush()
    while line := stream.readline():
        cfg = json.loads(line)
        h, w = cfg["height"], cfg["width"]
        data = stream.read(h * w * 6)
        if len(data) != h * w * 6:
            break
        pair = np.frombuffer(data, dtype=np.uint8).reshape(2, h, w, 3)
        disp = predict(pair, cfg)
        output.write(json.dumps({"device": device, "size": disp.nbytes}).encode() + b"\n")
        output.write(disp)
        output.flush()


if __name__ == "__main__":
    # Keep stdout exclusively for the framed binary protocol, including during imports.
    pipe = sys.stdout.buffer
    sys.stdout = sys.stderr
    try:
        run(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.stdin.buffer, pipe)
    except Exception as exc:
        pipe.write(json.dumps({"error": str(exc)[:480]}).encode() + b"\n")
        pipe.flush()
        raise
