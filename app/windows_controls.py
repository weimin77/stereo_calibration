"""以活动采集流的 DirectShow 设备路径读写硬件属性。"""

import base64
import json
from pathlib import Path

from .windows_devices import run_powershell

LABELS = {
    "Exposure": "曝光档位", "Gain": "增益", "WhiteBalance": "白平衡",
    "PowerLine": "防频闪", "ExposurePriority": "自动曝光优先", "Backlight": "逆光补偿",
    "Brightness": "亮度", "Contrast": "对比度", "Gamma": "Gamma",
    "Sharpness": "锐度", "Saturation": "饱和度", "Hue": "色调", "ColorEnable": "彩色",
    "Focus": "对焦", "Iris": "光圈", "Zoom": "变焦", "Pan": "水平旋转",
    "Tilt": "垂直旋转", "Roll": "翻滚", "DigitalMultiplier": "数字倍率", "DigitalLimit": "倍率上限",
}


class DriverError(Exception):
    pass


def driver_controls(paths: dict[str, str], changes: dict | None = None) -> dict:
    if changes is not None and (not isinstance(changes, dict) or not changes
                                or not changes.keys() <= paths.keys()):
        raise ValueError("请选择要调节的相机")
    request = []
    for side, path in paths.items():
        edits = (changes or {}).get(side, {})
        if not isinstance(edits, dict) or (changes and side in changes and not edits):
            raise ValueError("未指定要调节的硬件参数")
        fields = []
        for key, entry in edits.items():
            if key not in LABELS or not isinstance(entry, dict) or set(entry) != {"value", "auto"}:
                raise ValueError("未知硬件参数或格式错误")
            value = entry["value"]
            if (type(value) is not int or not -(2**31) <= value < 2**31
                    or not isinstance(entry["auto"], bool)):
                raise ValueError(f"{LABELS[key]}需要整数值和自动模式开关")
            fields.append({"name": key, **entry})
        request.append({"side": side, "path": path, "changes": fields})

    # 设备路径和参数仅作为编码后的数据传入，不允许拼接 PowerShell 表达式。
    template = Path(__file__).with_name("directshow.ps1").read_text(encoding="utf-8")
    encoded = base64.b64encode(json.dumps(request).encode()).decode("ascii")
    reply = run_powershell(template.replace("__INPUT__", encoded), timeout=12)
    try:
        result = json.loads(reply or "")
    except ValueError as exc:
        raise DriverError("无法访问 Windows 驱动，请检查 PowerShell 后重新读取") from exc
    if not isinstance(result, dict) or not isinstance(result.get("controls"), dict):
        error = result.get("error", "") if isinstance(result, dict) else ""
        reason, _, field = str(error).partition(" ")
        side, _, key = field.partition(".")
        label = {"left": "左目", "right": "右目"}.get(side, "") + LABELS.get(key, "")
        if reason == "invalid":
            raise ValueError(f"{label}不支持此数值、步长或自动模式，请重新读取")
        msg = f"{label}驱动操作失败，请重新读取" if label else "无法打开驱动，请检查相机连接"
        if isinstance(result, dict) and result.get("rollback") is False:
            msg += "，部分参数可能已改变"
        raise DriverError(msg)
    controls = result["controls"]
    if controls.keys() != paths.keys() or not all(isinstance(v, dict) for v in controls.values()):
        raise DriverError("相机未完整返回硬件参数，请重新读取")
    return controls
