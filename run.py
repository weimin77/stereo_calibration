#!/usr/bin/env python3
"""双目相机标定工作台启动入口。"""

from __future__ import annotations

import argparse
import json
import os


def main() -> None:
    parser = argparse.ArgumentParser(description="双目相机标定工作台（OpenCV + Web UI）")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    parser.add_argument("--data-dir", default=None, help="数据目录（样本、配置与标定结果），默认 ./data")
    parser.add_argument("--demo", action="store_true", help="启动后自动连接虚拟双目相机（演示/测试）")
    parser.add_argument("--list-devices", action="store_true", help="打印检测到的相机设备与环境诊断后退出")
    args = parser.parse_args()

    if args.list_devices:
        from app.camera import enumerate_devices

        devices, diag = enumerate_devices(refresh=True)
        print(json.dumps({"devices": devices, "diagnostics": diag}, ensure_ascii=False, indent=2))
        return

    if args.data_dir:
        os.environ["STEREO_CALIB_DATA"] = args.data_dir

    import uvicorn

    from app.server import create_app

    app = create_app(data_dir=args.data_dir, demo=args.demo)
    print(f"双目相机标定工作台已启动: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
