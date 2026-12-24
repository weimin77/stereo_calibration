import json

import pytest

from app.config import AppConfig, ConfigStore, validate_update


def test_defaults_are_valid():
    cfg = validate_update(AppConfig().to_dict())
    assert cfg["board_cols"] == 9
    assert cfg["board_rows"] == 6
    assert cfg["square_size_mm"] == 25.0


def test_valid_update():
    out = validate_update({
        "board_cols": 7,
        "board_rows": "5",
        "square_size_mm": "30.5",
        "width": 1280,
        "height": 720,
        "fix_intrinsics": False,
        "use_k3": True,
        "rectify_alpha": 0.25,
        "left_device": "virtual:left",
        "right_device": "virtual:right",
    })
    assert out["board_cols"] == 7
    assert out["board_rows"] == 5
    assert out["square_size_mm"] == 30.5
    assert out["fix_intrinsics"] is False
    assert out["use_k3"] is True
    assert out["rectify_alpha"] == 0.25


@pytest.mark.parametrize("payload, keyword", [
    ({"board_cols": 2}, "内角点列数"),
    ({"board_cols": 4.5}, "整数"),
    ({"board_cols": "abc"}, "整数"),
    ({"board_cols": True}, "整数"),
    ({"board_rows": 30}, "内角点行数"),
    ({"square_size_mm": 0}, "方格边长"),
    ({"width": 641, "height": 480}, "偶数"),
    ({"width": 10, "height": 480}, "图像宽度"),
    ({"fps": 0}, "帧率"),
    ({"rectify_alpha": 1.5}, "alpha"),
    ({"fix_intrinsics": "maybe"}, "布尔"),
    ({"left_device": "", "right_device": "1"}, "不能为空"),
    ({"left_device": "0", "right_device": "0"}, "同一个设备"),
])
def test_invalid_updates_raise(payload, keyword):
    with pytest.raises(ValueError, match=keyword):
        validate_update(payload)


def test_unknown_key_rejected():
    with pytest.raises(ValueError, match="未知配置项"):
        validate_update({"not_a_field": 1})


def test_config_store_persists(tmp_path):
    store = ConfigStore(tmp_path)
    assert store.get().board_cols == 9
    updated = store.update({"board_cols": 8, "square_size_mm": 20.0, "fix_intrinsics": False})
    assert updated.board_cols == 8
    assert updated.square_size_mm == 20.0
    assert updated.fix_intrinsics is False
    # 重新加载
    store2 = ConfigStore(tmp_path)
    cfg = store2.get()
    assert cfg.board_cols == 8
    assert cfg.square_size_mm == 20.0
    assert cfg.fix_intrinsics is False
    assert cfg.left_device == "0"


def test_config_store_ignores_corrupt_file(tmp_path):
    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    store = ConfigStore(tmp_path)
    assert store.get().board_cols == 9


def test_config_store_resets_invalid_persisted_values(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"board_cols": 1, "width": 640}), encoding="utf-8")
    store = ConfigStore(tmp_path)
    assert store.get().board_cols == 9
