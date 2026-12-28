"""从当前有效标定生成固定双目组件的配置。只导出计算结果，不复制数据目录。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.calibration import prepare_stereo_vision
from app.precision_calibration import refine_calibration
from app.session import CalibrationSession


def prepare(session):
    calibration = session.get_calibration()
    if calibration["state"] != "done" or calibration["stale"]:
        raise ValueError("标定缺失或已过期，无法打包")
    result = calibration["result"]
    prepare_stereo_vision(result, allow_swap=True)
    cfg = session.get_config()
    width, height = result["image_size"]
    board = result["board"]
    settings = {key: cfg[key] for key in (
        "fps", "isp_enabled", "isp_gamma", "isp_contrast", "isp_denoise", "capture_format", "driver_fps")}
    settings.update(width=width, height=height, board_cols=board["cols"], board_rows=board["rows"],
                    square_size_mm=board["square_size_mm"], fix_intrinsics=result["fix_intrinsics"],
                    use_k3=result["use_k3"], rectify_alpha=result["rectify_alpha"])
    preset = {"settings": settings, "result": result}
    refined, report = refine_calibration(result, session.store)
    if report["used"]:
        prepare_stereo_vision(refined, allow_swap=True)
        preset["precision"] = {"result": refined, "report": report}
    return preset


if __name__ == "__main__":
    output = ROOT / "build/win64/rig.json"
    output.parent.mkdir(exist_ok=True, parents=True)
    preset = prepare(CalibrationSession(root=ROOT / "data"))
    output.write_text(json.dumps(preset, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(output, preset["result"]["created_str"], preset["result"]["image_size"], "precision" in preset)
