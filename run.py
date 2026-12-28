#!/usr/bin/env python3
"""双目相机标定工作台启动入口。

源码运行：python run.py [--host 0.0.0.0] [--port 8000] [--demo] ...
打包运行（StereoCalibration.exe）：双击即可，默认监听 127.0.0.1 并自动打开浏览器。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path


def _socket_family(host: str) -> int:
    """根据监听地址选择套接字地址族（IPv6 字面量使用 AF_INET6）。"""
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def _free_port(host: str, preferred: int, span: int = 10) -> int:
    """从 preferred 开始依次尝试少量连续端口，均被占用时退回系统分配的空闲端口。"""
    family = _socket_family(host)
    for port in range(preferred, preferred + span):
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def _format_url_host(host: str) -> str:
    """把监听地址转换为浏览器可访问的主机部分，IPv6 地址加方括号。"""
    if host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if host in ("::", "0:0:0:0:0:0:0:0"):
        return "[::1]"
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _open_browser_after_ready(ready_event: threading.Event, url: str, timeout: float = 30.0) -> bool:
    """等待本程序成功监听后再打开浏览器；超时（未成功绑定端口）则不打开。"""
    if not ready_event.wait(timeout):
        return False
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def _create_server(uvicorn_module, app, host: str, port: int, ready_event: threading.Event):
    """创建 Uvicorn Server，仅在套接字成功绑定并开始监听后置位 ready_event。"""

    class _ReadyServer(uvicorn_module.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                ready_event.set()

    config = uvicorn_module.Config(app, host=host, port=port, log_level="info", access_log=False)
    return _ReadyServer(config)


def main() -> None:
    frozen = bool(getattr(sys, "frozen", False))
    parser = argparse.ArgumentParser(description="双目相机标定工作台（OpenCV + Web UI）")
    parser.add_argument("--host", default="127.0.0.1" if frozen else "0.0.0.0",
                        help="监听地址（打包版默认 127.0.0.1，源码默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None,
                        help="监听端口（默认 8000；打包版被占用时自动选择空闲端口）")
    parser.add_argument("--data-dir", default=None,
                        help="数据目录（样本、配置与标定结果），默认 ./data（打包版为 exe 同级 data 目录）")
    parser.add_argument("--demo", action="store_true", help="启动后自动连接虚拟双目相机（演示/测试）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--no-connect", action="store_true", help="免安装版启动时不自动连接双相机")
    parser.add_argument("--open-browser", action="store_true", help="启动后自动打开浏览器（源码运行默认不打开）")
    parser.add_argument("--list-devices", action="store_true", help="打印检测到的相机设备与环境诊断后退出")
    args = parser.parse_args()

    if args.list_devices:
        from app.camera import enumerate_devices

        devices, diag = enumerate_devices(refresh=True, root=Path(args.data_dir) if args.data_dir else None)
        print(json.dumps({"devices": devices, "diagnostics": diag}, ensure_ascii=False, indent=2))
        return

    if args.data_dir:
        os.environ["STEREO_CALIB_DATA"] = args.data_dir

    port = args.port
    if port is None:
        port = 8000
        if frozen:
            port = _free_port(args.host, port)
    url = f"http://{_format_url_host(args.host)}:{port}"

    import uvicorn

    from app.server import create_app

    app = create_app(data_dir=args.data_dir, demo=args.demo,
                     auto_pair=frozen and not args.no_connect and not args.demo)
    if frozen and app.state.session.status().get("bundled_calibration"):
        url += "/#imaging"

    ready_event = threading.Event()
    server = _create_server(uvicorn, app, args.host, port, ready_event)

    should_open = (frozen or args.open_browser) and not args.no_browser
    if should_open:
        threading.Thread(target=_open_browser_after_ready, args=(ready_event, url),
                         name="open-browser", daemon=True).start()

    print("=" * 56)
    print(" 双目相机标定工作台")
    print(f" 浏览器打开: {url}")
    print(" 关闭本窗口（或按 Ctrl+C）即可停止程序")
    print("=" * 56, flush=True)
    server.run()


if __name__ == "__main__":
    main()
