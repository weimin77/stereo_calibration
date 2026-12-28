"""Numerical plots and orthographic RGB point rendering for the D405 report."""

import json
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .measure import MODES

BG = (8, 15, 24)
INK = (228, 240, 250)
MUTED = (161, 182, 204)
TEAL = (101, 232, 204)
NAMES = ["D405 原生深度", "Stereo · accuracy", "Census · 五路径"]
VERTEX = np.dtype([("xyz", "<f4", 3), ("rgb", "u1", 3)])


@lru_cache
def font(size):
    for file in (
        "/mnt/c/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ):
        if Path(file).is_file():
            return ImageFont.truetype(file, size)
    raise FileNotFoundError("绘图需要微软雅黑或文泉驿正黑字体")


def heat(values, valid, lo, hi):
    index = np.clip(np.rint((values - lo) * 255 / (hi - lo)), 0, 255).astype(np.uint8)
    pixels = cv2.applyColorMap(index, cv2.COLORMAP_TURBO)[:, :, ::-1].copy()
    pixels[~valid] = BG
    return Image.fromarray(pixels)


def legend(canvas, x, y, width, label, ticks, reverse=False):
    draw = ImageDraw.Draw(canvas)
    draw.text((x, y + 9), label, font=font(27), fill=INK, anchor="lm")
    ramp = np.tile(np.linspace(0.0, 1.0, width), (20, 1))
    canvas.paste(heat(ramp, np.ones_like(ramp, bool), int(reverse), int(not reverse)), (x + 163, y))
    for i, tick in enumerate(ticks):
        pos = x + 163 + round(i * (width - 1) / (len(ticks) - 1))
        draw.text((pos, y + 43), str(tick), font=font(24), fill=MUTED, anchor="mm")


def depth_figure(rgb, raw, z, path):
    ref = raw.astype(float) * 0.1
    near = (raw >= 700) & (raw <= 5000)
    maps = [heat(ref, (raw > 0) & (raw < 65535), 250, 150)]
    maps += [heat(a * 1000, a > 0, 250, 150) for a in z]
    maps += [Image.fromarray(rgb)]
    maps += [heat(np.abs(a.astype(float) * 1000 - ref), near & (a > 0), 0, 20) for a in z]
    captions = NAMES + ["同帧 RGB", "Stereo 与 D405 的绝对差", "Census 与 D405 的绝对差"]
    image = Image.new("RGB", (1960, 948), (18, 30, 45))
    draw = ImageDraw.Draw(image)
    for i, (title, panel) in enumerate(zip(captions, maps)):
        x, y = 660 * (i % 3), 426 * (i // 3)
        draw.text((x + 320, y + 31), title, fill=TEAL if i % 3 == 2 else INK, font=font(30), anchor="mm")
        image.paste(panel, (x, y + 61))
    legend(image, 46, 865, 672, "深度 / mm", [150, 175, 200, 225, 250], True)
    legend(image, 1032, 865, 670, "绝对差 / mm", [0, 5, 10, 15, "≥20"])
    image.save(path)
    return maps[:3]


def cloud(depth_m, rgb, meta):
    """Project each depth grid using the same SDK-column rotation and model 2 as rgb_calib.txt."""
    ir, color = (meta["streams"][k] for k in ("depth", "color"))
    extr = meta["depth_to_color"]
    if color["model"] != "distortion.inverse_brown_conrady":
        raise ValueError("不匹配的彩色畸变模型")
    rows, cols = np.nonzero(depth_m > 0)
    z = depth_m[rows, cols].astype(float)
    xyz = np.column_stack(((cols - ir["ppx"]) * z / ir["fx"], (rows - ir["ppy"]) * z / ir["fy"], z))
    # The capture stores SDK columns as rows. Points here are row vectors.
    a, b, c = (xyz @ np.array(extr["rotation"]) + extr["translation_m"]).T
    x, y = a / c, b / c
    k1, k2, p1, p2, k3 = color["coeffs"]
    rr = x * x + y * y
    radial = 1 + rr * (k1 + rr * (k2 + rr * k3))
    x, y = x * radial, y * radial
    u = (x + 2 * p1 * x * y + p2 * (rr + 2 * x * x)) * color["fx"] + color["ppx"]
    v = (y + 2 * p2 * x * y + p1 * (rr + 2 * y * y)) * color["fy"] + color["ppy"]
    h, w = rgb.shape[:2]
    inside = (c > 0) & (u >= 0) & (v >= 0) & (u <= w - 1) & (v <= h - 1)
    u, v = u[inside], v[inside]
    x0, y0 = u.astype(int), v.astype(int)
    x1, y1 = np.minimum(x0 + 1, w - 1), np.minimum(y0 + 1, h - 1)
    du, dv = (u - x0)[:, None], (v - y0)[:, None]
    pixels = (1 - dv) * ((1 - du) * rgb[y0, x0] + du * rgb[y0, x1]) + dv * (
        (1 - du) * rgb[y1, x0] + du * rgb[y1, x1]
    )
    vertices = np.empty(len(z), VERTEX)
    vertices["xyz"] = xyz
    vertices["rgb"] = 128
    vertices["rgb"][inside] = np.floor(pixels + 0.5).astype(np.uint8)
    return vertices


def save_ply(path, data):
    header = (
        "ply\nformat binary_little_endian 1.0\ncomment XYZ in metres, left rectified frame\n"
        f"element vertex {len(data)}\nproperty float x\nproperty float y\nproperty float z\n"
        "property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n"
    )
    with path.open("wb") as f:
        f.write(header.encode("ascii"))
        data.tofile(f)


def frames(clouds, path):
    # One transform and z-buffer convention for all three reconstructions and all angles.
    w, h, step, top = 448, 332, 462, 68
    template = Image.new("RGB", (2 * step + w, top + h), (18, 30, 45))
    draw = ImageDraw.Draw(template)
    all_xyz = np.concatenate([v["xyz"] for v in clouds])
    center = (all_xyz.min(axis=0) + all_xyz.max(axis=0)) * 0.5
    s, c = np.sin(np.deg2rad(15)), np.cos(np.deg2rad(15))
    x, y, z = (all_xyz - center).T
    radius = np.hypot(x, z)
    scale = min((w / 2 - 6) / radius.max(), (h / 2 - 6) / (np.abs(y) * c + radius * s).max())
    samples, layers = [], []
    for i, v in enumerate(clouds):
        draw.text((step * i + w / 2, 18), NAMES[i], font=font(21), fill=TEAL if i == 2 else INK, anchor="mm")
        draw.text((step * i + w / 2, 47), f"{len(v):,} 点", font=font(17), fill=MUTED, anchor="mm")
        x, y, z = (v["xyz"] - center).T
        r, g, b = v["rgb"].astype(np.uint32).T
        layers.append((x, y, z, (r << 16) | (g << 8) | b))
        samples.append(v["rgb"][::4])
    swatch = np.concatenate(samples)
    colors = Image.fromarray(swatch[: len(swatch) // 256 * 256].reshape(-1, 256, 3)).quantize(248)
    palette = colors.getpalette()[: 248 * 3] + [
        *BG,
        *INK,
        *TEAL,
        *MUTED,
        18,
        30,
        45,
        60,
        75,
        92,
        90,
        105,
        120,
        0,
        0,
        0,
    ]
    reference = Image.new("P", (1, 1))
    reference.putpalette(palette)
    frames_out = []
    for n in range(60):
        yaw = np.deg2rad(18 + 6 * n)
        cs, sn = np.cos(yaw), np.sin(yaw)
        frame = template.copy()
        for i, (x, y, z, packed) in enumerate(layers):
            d = x * sn + z * cs
            px = np.rint(w / 2 + (x * cs - z * sn) * scale).astype(np.int32)
            py = np.rint(h / 2 + (y * c + d * s) * scale).astype(np.int32)
            depth = np.rint((1 + y * s - d * c) * 1e6).astype(np.uint64)
            buf = np.zeros(w * h, np.uint64)
            np.maximum.at(buf, px + py * w, (depth << 24) | packed)
            out = np.full((w * h, 3), BG, np.uint8)
            ok = buf > 0
            out[ok] = (buf[ok, None] >> np.array([16, 8, 0], dtype=np.uint64)).astype(np.uint8)
            frame.paste(Image.fromarray(out.reshape(h, w, 3)), (step * i, top))
        if n == 0:
            frame.save(path.with_suffix(".png"))
        frames_out.append(frame.quantize(palette=reference, dither=Image.Dither.NONE))
    frames_out[0].save(path, save_all=True, append_images=frames_out[1:], duration=120, loop=0, optimize=False)


def render(data, out, result):
    assets, depths = out / "assets", out / "eval/depth_out"
    assets.mkdir(parents=True, exist_ok=True)
    overview = Image.new("RGB", (1572, 6 * 361 + 104), (18, 30, 45))
    draw = ImageDraw.Draw(overview)
    for j, item in enumerate(result["scenes"]):
        tag = item["scene"]
        meta = json.loads((data / tag / "capture.json").read_text(encoding="utf-8"))
        rgb = cv2.cvtColor(cv2.imread(str(data / tag / f"rgb_{tag}.png")), cv2.COLOR_BGR2RGB)
        with np.load(depths / f"{tag}.npz") as src:
            raw = src["reference_z16"]
            z = [src[k] for k in MODES]
        panels = depth_figure(rgb, raw, z, assets / f"depth_{tag}.png")
        draw.text((6, j * 361 + 29), f"{tag[:2]}   {item['name']}", font=font(26), fill=TEAL, anchor="lm")
        for i, panel in enumerate(panels):
            overview.paste(panel.resize((512, 288), Image.Resampling.LANCZOS), (530 * i, j * 361 + 58))
            label = (
                NAMES[i]
                if not i
                else f"{NAMES[i]}   ·   5 mm 内  {item[MODES[i - 1]]['within5_of_near_ref']:.2f}%"
            )
            draw.text((530 * i + (256 if i else 383), j * 361 + 30), label, font=font(21), fill=INK, anchor="mm")
        ref = np.where((raw > 0) & (raw < 65535), raw * 0.0001, 0.0)
        clouds = [cloud(a, rgb, meta) for a in [ref, *z]]
        save_ply(depths / f"{tag}_cloud_rgb.ply", clouds[2])
        clipped = [v[(v["xyz"][:, 2] >= 0.10) & (v["xyz"][:, 2] <= 0.50)] for v in clouds]
        frames(clipped, assets / f"pointcloud_{tag}_rotation.gif")
        print(tag, "RGB points", *map(len, clipped), flush=True)
    legend(overview, 240, 2175, 862, "深度 / mm", [150, 175, 200, 225, 250], True)
    overview.save(assets / "depth_overview.png")
