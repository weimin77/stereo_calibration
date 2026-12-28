"""成像参数面板和后端校验共用一组字段。配置只影响当前请求，不写入预设文件。"""

import json
import math
import sys
from pathlib import Path

PROFILES = Path(__file__).resolve().parent / "static"
ACCURACY = PROFILES / "d405_oven3.json"
DETAIL = PROFILES / "sgbm_detail.json"


def number(key, label, low, high, step=1):
    return {"key": key, "label": label, "min": low, "max": high, "step": step}


def choice(key, label, *values):
    return {"key": key, "label": label, "choices": values}


def flag(key, label):
    return {"key": key, "label": label, "boolean": True}


def group(title, *fields, hint=""):
    return {"title": title, "fields": fields, "hint": hint}


_STEREO = [
    group("匹配与聚合",
          choice("box", "匹配窗口", *range(1, 16, 2)),
          choice("paths", "聚合路径", 4, 5, 8),
          number("p1", "平滑惩罚 P1", 0, 512),
          number("p2", "平滑惩罚 P2", 0, 512),
          number("uniqueness_pct", "唯一性 (%)", 0, 100),
          number("min_texture", "最小纹理", 0, 255),
          hint="P1 约束小幅视差变化，P2 约束大幅变化。提高唯一性要求会剔除更多模糊匹配。"),
    group("匹配代价",
          number("bt_weight", "BT 权重", 0, 4),
          number("ad_weight", "灰度差权重", 0, 4),
          number("census_weight", "Census 权重", 0, 4),
          choice("census", "Census 窗口", 5, 7),
          number("gradient_clip", "梯度截断", 7, 63),
          number("gradient_scale", "梯度尺度", 1, 255),
          number("norm_radius", "归一化半径", 0, 64),
          number("norm_gain", "归一化增益", 1, 16),
          flag("directional_bt", "多方向 BT"),
          hint="归一化作用于灰度差代价。半径为 0 时关闭。"),
    group("左右一致性与亚像素",
          choice("right_paths", "右图路径", 0, 1, 2, 4, 5),
          number("lr_fuse", "右图融合 (¼)", 0, 4),
          number("lr_threshold", "左右容差 (px)", -1, 32, .01),
          choice("local_subpixel", "局部亚像素", 0, 1, 2),
          flag("subpixel", "亚像素细化"),
          flag("equiangular_subpixel", "等角拟合"),
          flag("photo_refine", "光度细化"),
          number("photo_radius", "光度半径", 2, 8),
          hint="右图路径 0 表示跟随左图。关闭左右检查前，先将恢复半径设为 0。"),
    group("置信度与去噪",
          number("min_confidence", "最低置信度", 0, 255),
          choice("median_filter", "中值滤波", 0, 1),
          number("speckle_size", "斑点面积 (px)", 0, 10000),
          number("speckle_diff", "斑点容差 (px)", 0, 32, .01),
          number("smooth_radius", "平滑半径", 0, 8),
          number("smooth_gate", "平滑阈值", .01, 32, .01),
          number("smooth_guide", "引导灰度阈值", 0, 255)),
    group("平面细化与恢复",
          number("plane_radius", "平面半径", 0, 12),
          number("plane_gray", "灰度阈值", 0, 255),
          number("plane_gate", "平面容差", .01, 4, .01),
          number("plane_alpha", "平面混合比例", 0, 1, .01),
          number("recover_radius", "恢复半径", 0, 12),
          number("recover_gate", "恢复阈值", .01, 1, .01),
          number("check_radius", "校验半径", 0, 16),
          number("check_corr", "最低相关性", -1, 1, .01),
          number("check_var", "最低方差", 0, 255, .01),
          hint="半径为 0 时关闭对应步骤。恢复缺失点需要开启校验。"),
]

_SGBM = [
    group("匹配与聚合",
          choice("mode", "聚合模式", "3way", "hh", "hh4", "sgbm"),
          choice("block_size", "匹配块边长", *range(3, 16, 2)),
          number("p1_factor", "P1 系数", 1, 512),
          number("p2_factor", "P2 系数", 2, 512),
          number("uniqueness_ratio", "唯一性 (%)", 0, 100),
          number("pre_filter_cap", "预滤波截断", 1, 63),
          hint="实际 P1、P2 等于系数乘以匹配块边长的平方。HH 使用更多内存。"),
    group("左右检查与去噪",
          number("disp12_max_diff", "内部容差 (px)", -1, 64),
          number("lr_max_diff_px", "左右容差 (px)", 0, 64, .01),
          number("speckle_window_size", "斑点面积 (px)", 0, 10000),
          number("speckle_range", "斑点容差 (px)", 0, 32),
          flag("padding", "边缘补齐")),
    group("预处理与光度过滤",
          choice("preprocess", "内部预处理", "none", "clahe"),
          number("clahe_clip_limit", "CLAHE 限幅", .1, 32, .1),
          number("clahe_tile_grid", "CLAHE 网格", 1, 32),
          choice("match_filter_window", "光度窗口", 0, *range(3, 32, 2)),
          number("match_min_texture", "最低纹理", 0, 255, .01),
          number("match_min_correlation", "最低相关性", -1, 1, .01),
          hint="光度窗口为 0 时关闭纹理和相关性过滤。"),
]

_RGB = [group("连续帧融合",
              flag("temporal_fusion", "时域融合"),
              number("history_gap_ms", "最大间隔 (ms)", 10, 2000),
              hint="只作用于实时相机。帧间隔达到上限时重新开始融合，已保存样本始终按单帧计算。")]

_PRECISION = [
    group("多尺度匹配",
          flag("refine_geometry", "优化极线校正"),
          choice("block_size", "匹配块边长", 3, 5, 7, 9),
          number("p1_factor", "P1 系数", 1, 256),
          number("p2_factor", "P2 系数", 2, 256),
          number("uniqueness_ratio", "唯一性 (%)", 0, 99),
          hint="开启优化后用已有样本复核校正，仅在棋盘和背景误差都改善时采用。视场可能变化，原标定及导出保持不变。"),
    group("匹配校验与细化",
          number("lr_max_diff_px", "左右容差 (px)", .1, 4, .01),
          number("min_correlation", "最低相关性", 0, 1, .01),
          number("min_confidence", "联合得分下限", 0, 2, .01),
          number("speckle_window_size", "孤立区域 (px)", 0, 2000),
          number("speckle_diff", "邻点容差 (px)", .1, 8, .01),
          flag("photo_refine", "亚像素光度细化"),
          hint="提高联合得分要求可减少错配。孤立区域按 640 px 宽的面积设置，0 关闭。细小物体丢失时可降低此值。"),
    *_RGB,
]

_CENSUS = [
    group("Census 与五路径聚合",
          flag("refine_geometry", "优化极线校正"),
          choice("census", "Census 窗口", 5, 7, 9),
          choice("box", "聚合窗口", 3, 5, 7),
          number("p1", "平滑系数 P1", 0, 200),
          number("p2", "平滑系数 P2", 0, 200),
          hint="P1 约束小幅视差变化，P2 约束大幅变化。实际惩罚值随窗口大小换算。"),
    group("可靠性与亚像素",
          number("uniqueness_pct", "唯一性 (%)", 0, 100),
          number("lr_threshold", "左右容差 (px)", 0, 8),
          number("min_correlation", "最低相关性", 0, 1, .01),
          number("min_support", "最少一致邻点", 0, 8),
          number("plane_radius", "平面半径 (px)", 0, 8),
          number("speckle_window_size", "孤立区域 (px)", 0, 2000),
          flag("quantize_disparity", "视差量化至 1/32 px"),
          hint="仅细化已有匹配，保留无效区域。关闭视差量化可保留浮点视差。点云始终使用浮点米制坐标。"),
]

_DEPTH = group("深度过滤",
               number("depth_min_m", "深度下限 (m)", 0, 30, .01),
               number("depth_max_m", "深度上限 (m)", 0, 30, .01),
               hint="过滤发生在生成点云前。两项均为 0 时关闭，显示距离单独设置。")



def _schema(matcher):
    fast = matcher == "sgbm"
    sgbm = fast or matcher == "sgbm_detail"
    doc = json.loads((DETAIL if sgbm else ACCURACY).read_text(encoding="utf-8"))
    profile = doc["profiles"][doc["profile"]]
    if matcher == "census5":
        values = dict(refine_geometry=True, census=9, box=7, p1=16, p2=176,
                      uniqueness_pct=2, lr_threshold=1, min_correlation=.14, min_support=5, plane_radius=5,
                      speckle_window_size=100, quantize_disparity=True)
        groups = _CENSUS
    elif matcher == "stereo_precision":
        values = {"refine_geometry": True, "block_size": 3, "p1_factor": 8, "p2_factor": 72,
                  "uniqueness_ratio": 4, "lr_max_diff_px": 1.2, "min_correlation": .1,
                  "min_confidence": .75, "speckle_window_size": 80, "speckle_diff": 1.,
                  "photo_refine": True, "temporal_fusion": True, "history_gap_ms": 1200}
        groups = _PRECISION
    elif sgbm:
        # sv::SgbmParams 的内部默认值，以及工作台实时优先档的 3WAY + CLAHE。
        values = {"clahe_clip_limit": 2., "clahe_tile_grid": 8, "match_filter_window": 0,
                  "match_min_texture": 1., "match_min_correlation": .1}
        values.update(doc)
        values.update(profile)
        if fast:
            values.update(mode="3way", block_size=5, p2_factor=256, preprocess="clahe")
        groups = _SGBM
    elif matcher == "stereo":
        # sv::StereoParams 未显式写入 JSON 的字段。顶层先应用，accuracy 覆盖值最后应用。
        values = {"census": 5, "ad_weight": 0, "speckle_size": 20, "speckle_diff": 1., "subpixel": True,
                  "photo_refine": False, "photo_radius": 2, "norm_radius": 0, "norm_gain": 2,
                  "min_confidence": 0, "plane_gray": 20, "plane_alpha": 1.}
        values.update(doc["stereo"])
        values.update(profile["stereo"])
        groups = _STEREO
    else:
        values = {"temporal_fusion": True, "history_gap_ms": 600}
        groups = _RGB

    values.update(min_disparity=doc["min_disparity"], num_disparities=doc["num_disparities"],
                  depth_min_m=.01 if fast else doc["depth"]["min_m"],
                  depth_max_m=30. if fast else doc["depth"]["max_m"])
    window = []
    if not fast:
        values["working_near_m"], values["working_far_m"] = doc["working_depth_m"]
        window = [number("working_near_m", "匹配近限 (m)", .01, 30, .01),
                  number("working_far_m", "匹配远限 (m)", .01, 30, .01)]
    groups = [*groups,
              group("视差搜索", *window,
                    number("num_disparities", "视差数量 (px)", 0, 512, 16),
                    number("min_disparity", "起始视差 (px)", 0, 512),
                    hint="数量为 0 时" + ("按输出尺寸自动计算。" if fast else "按标定和匹配距离自动计算。")
                         + "手动数量须为 16 的倍数。"),
              _DEPTH]
    return {"groups": groups, "match_isp": matcher not in ("stereo", "census5"),
            "defaults": {f["key"]: values[f["key"]] for g in groups for f in g["fields"]}}


SCHEMAS = {name: _schema(name) for name in (
    "stereo", "stereo_precision", "census5", "sgbm", "sgbm_detail", "rgb_near")}
# 冻结发行版不加载可选推理模块，也不会公布它的参数或接受对应请求。
MODEL = None
if not getattr(sys, "frozen", False):
    from .fastfoundation import FoundationWorker

    MODEL = FoundationWorker
    SCHEMAS[MODEL.name] = MODEL.schema(group, number, choice, flag, _DEPTH)

_FIELDS = {k: {f["key"]: f for g in s["groups"] for f in g["fields"]} for k, s in SCHEMAS.items()}


def validate(matcher, overrides):
    """仅允许当前算法的字段，原生库不会接收客户端提供的文件名或配置对象。"""
    if not isinstance(overrides, dict):
        raise TypeError("匹配参数必须是 JSON 对象")
    for name, v in overrides.items():
        field = _FIELDS[matcher].get(name)
        if not field:
            raise ValueError(f"当前算法不支持参数 {name}")
        if field.get("boolean"):
            valid = type(v) is bool
        elif "choices" in field:
            valid = type(v) is type(field["choices"][0]) and v in field["choices"]
        else:
            step = field["step"]
            valid = type(v) in (int, float) and field["min"] <= v <= field["max"]
            if valid:
                valid = (type(v) is int and v % step == 0 if step >= 1
                         else math.isclose(v / step, round(v / step), abs_tol=1e-8))
        if not valid:
            raise ValueError(f"{field['label']} 取值无效，请检查范围或步长")
    p = SCHEMAS[matcher]["defaults"] | overrides
    if "num_disparities" in p and not p["num_disparities"] and p["min_disparity"]:
        raise ValueError("自动搜索时起始视差须为 0")
    if "working_near_m" in p and p["working_near_m"] >= p["working_far_m"]:
        raise ValueError("匹配远限须大于近限")
    if (p["depth_min_m"] or p["depth_max_m"]) and not 0 < p["depth_min_m"] < p["depth_max_m"]:
        raise ValueError("深度上下限应同时为 0，或上限大于正数下限")
    if matcher in ("stereo", "census5") and p["p1"] > p["p2"]:
        raise ValueError("P2 不能小于 P1")
    if matcher == "stereo":
        if p["recover_radius"] and (not p["check_radius"] or p["lr_threshold"] < 0):
            raise ValueError("恢复缺失点需要校验半径大于 0，且左右容差不小于 0")
        cost = (3 * p["gradient_clip"] * p["bt_weight"] + 15 * p["ad_weight"]
                + (p["census"] ** 2 - 1) * p["census_weight"])
        if not cost or (p["directional_bt"] and (not p["bt_weight"] or cost * p["box"] >= 4096)):
            raise ValueError("请检查匹配代价权重和窗口，启用多方向 BT 时 BT 权重须大于 0 且总成本小于 4096")
    if matcher in ("sgbm", "sgbm_detail", "stereo_precision"):
        # OpenCV 3WAY 的向量化路径用 (100 - 唯一性) 作除数。
        if p.get("mode") == "3way" and p["uniqueness_ratio"] == 100:
            raise ValueError("3WAY 模式的唯一性必须小于 100%")
        if p["p2_factor"] <= p["p1_factor"]:
            raise ValueError("P2 系数必须大于 P1 系数")
        if p["p2_factor"] * p["block_size"] ** 2 > 32767:
            raise ValueError("P2 过大，请减小匹配块或 P2 系数")
    return p


def native_profile(matcher, values, width, height):
    """输出单层生效配置，避免 profiles 再次覆盖用户改动。"""
    p = values.copy()
    config = {"matcher_backend": "sgbm" if matcher.startswith("sgbm") else "stereo",
              "depth": {"min_m": p.pop("depth_min_m"), "max_m": p.pop("depth_max_m")}}
    if "working_near_m" in p:
        config["working_depth_m"] = [p.pop("working_near_m"), p.pop("working_far_m")]
    low, count = p.pop("min_disparity"), p.pop("num_disparities")
    if count and (count >= width or low + count > width):
        raise ValueError("视差搜索范围超出输出宽度")
    config.update(min_disparity=low, num_disparities=count)
    if matcher == "stereo":
        config["stereo"] = p
    elif matcher.startswith("sgbm"):
        if count and low + count + p["block_size"] >= width and not p["padding"]:
            raise ValueError("视差范围加匹配块超出输出宽度，请减少视差数量")
        if count and p["padding"] and low + count + p["block_size"] >= min(width, height):
            raise ValueError("视差范围加匹配块超出补边限制，请减少视差数量")
        config.update(p)
    return config
