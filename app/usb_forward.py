"""WSL 下通过 usbipd-win 把 Windows 主机上的 USB 相机转发进 WSL。

流程（仅 WSL 需要）：
1. 绑定（首次需要管理员权限，弹 UAC）：usbipd bind --busid <BUSID>
2. 附加：usbipd attach --wsl --busid <BUSID>
3. 等待 /dev/video* 出现并记录 BUSID -> 视频节点映射，交给 OpenCV 采集。

原生 Windows / Linux 不经过本模块。
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

USBIP_PREFIX = "usbip:"
USBIPD_DEFAULT_PATH = "/mnt/c/Program Files/usbipd-win/usbipd.exe"
BUSID_RE = re.compile(r"^\d+(?:-\d+)+$")
VIDPID_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")
CATALOG_REFRESH_S = 2.0

CAMERA_KEYWORDS = (
    "camera", "cam", "webcam", "uvc", "video", "capture",
    "摄像", "相机", "视频", "图像",
)
CAMERA_VENDOR_IDS = {
    "32e6", "046d", "0bda", "1e4e", "1bcf", "090c", "0c45", "04f2", "0ac8",
    "2bc5", "05a3", "0edc", "2df0", "0c8e", "2e1a", "3277", "1bdc", "04f2",
}


class UsbForwardError(Exception):
    """USB 转发不可用或操作失败，消息为面向用户的中文说明。"""


def is_wsl(env: dict | None = None, proc_version_path: str | Path = "/proc/version") -> bool:
    """判断当前 Linux 是否运行在 WSL 中（WSL 默认无法访问 Windows 主机的 USB 相机）。"""
    env = os.environ if env is None else env
    if env.get("WSL_DISTRO_NAME") or env.get("WSL_INTEROP"):
        return True
    try:
        content = Path(proc_version_path).read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False
    return "microsoft" in content or "wsl" in content


def run_powershell(script: str, timeout: float = 4.0) -> str | None:
    """调用本机 PowerShell（Windows 原生或 WSL 互操作），失败时返回 None。"""
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe is None:
        fallback = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        if Path(fallback).is_file():
            exe = fallback
    if exe is None:
        return None
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=timeout, **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _decode(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _to_windows_path(path: str) -> str:
    """把 /mnt/c/... 形式的路径转换成 C:\\... 以便传给 Windows 进程。"""
    if path.startswith("/mnt/") and len(path) > 7:
        drive = path[5].upper()
        return f"{drive}:\\" + path[7:].replace("/", "\\")
    return path


def find_usbipd() -> str | None:
    """查找 usbipd 可执行文件（WSL 下为 Windows 的 usbipd.exe）。"""
    candidates = [shutil.which("usbipd.exe"), shutil.which("usbipd"), USBIPD_DEFAULT_PATH]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    out = run_powershell("(Get-Command usbipd -ErrorAction SilentlyContinue).Source")
    if out:
        for line in out.splitlines():
            line = line.strip()
            if line.lower().endswith("usbipd.exe"):
                # C:\... -> /mnt/c/...
                m = re.match(r"^([A-Za-z]):\\(.*)$", line)
                if m:
                    return f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
    return None


@dataclass
class UsbipdDevice:
    busid: str
    vidpid: str
    description: str
    state: str
    shared: bool = False
    attached: bool = False
    is_camera: bool = False

    def to_dict(self) -> dict:
        return {
            "busid": self.busid,
            "vidpid": self.vidpid,
            "description": self.description,
            "state": self.state,
            "shared": self.shared,
            "attached": self.attached,
            "is_camera": self.is_camera,
            "device_id": f"{USBIP_PREFIX}{self.busid}",
        }


NON_CAMERA_KEYWORDS = (
    "bluetooth", "adapter", "wireless", "wifi", "keyboard", "mouse", "storage",
    "audio", "sound", "printer", "scanner", "hub", "ethernet", "network", "dongle",
    "input device", "蓝牙", "网卡", "无线", "键", "鼠", "音频", "麦克风", "打印", "扫描", "集线器", "输入设备",
)


def looks_like_camera(description: str, vidpid: str) -> bool:
    low = (description or "").lower()
    if any(bad in low for bad in NON_CAMERA_KEYWORDS):
        return False
    if any(k in low for k in CAMERA_KEYWORDS):
        return True
    vendor = (vidpid or "").split(":")[0].lower()
    return vendor in CAMERA_VENDOR_IDS


def _state_flags(state: str) -> tuple[bool, bool]:
    low = state.strip().lower()
    attached = "attach" in low or "附加" in state or "已连接" in state
    not_shared = "not shared" in low or "未共享" in state or "不共享" in state
    shared = (not not_shared) and ("shared" in low or "共享" in state or attached)
    return shared, attached


def parse_usbipd_list(text: str) -> list[UsbipdDevice]:
    """解析 `usbipd list` 输出（兼容中英文 Windows）。"""
    devices: list[UsbipdDevice] = []
    in_connected = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("connected") or line == "已连接:":
            in_connected = True
            continue
        if line.lower().startswith("persisted") or line == "已持久化:":
            in_connected = False
            continue
        if not in_connected:
            continue
        if line.startswith("BUSID") or line.startswith("总线"):
            continue
        if line.startswith("-") or set(line) <= {"-", " "}:
            continue
        parts = re.split(r"\s{2,}", line)
        if len(parts) < 4:
            continue
        busid, vidpid = parts[0].strip(), parts[1].strip()
        if not BUSID_RE.match(busid) or not VIDPID_RE.match(vidpid):
            continue
        state = parts[-1].strip()
        description = "  ".join(parts[2:-1]).strip()
        shared, attached = _state_flags(state)
        devices.append(UsbipdDevice(
            busid=busid,
            vidpid=vidpid.lower(),
            description=description,
            state=state,
            shared=shared,
            attached=attached,
            is_camera=looks_like_camera(description, vidpid),
        ))
    return devices


def capture_video_nodes(dev_glob: str = "/dev/video*",
                        sys_root: str | Path = "/sys/class/video4linux") -> dict[str, dict]:
    """返回 /dev/video* 中视频采集节点（跳过 V4L2 metadata 节点）及其 USB 信息。"""
    sys_root = Path(sys_root)
    nodes: dict[str, dict] = {}
    paths = sorted(
        glob.glob(dev_glob),
        key=lambda p: int(m.group(1)) if (m := re.search(r"(\d+)$", p)) else 0,
    )
    for path in paths:
        m = re.search(r"(\d+)$", path)
        if not m:
            continue
        num = m.group(1)
        sys_dir = sys_root / f"video{num}"
        if not sys_dir.is_dir():
            continue  # 设备已移除（例如 USB/IP detach 后残留的节点）
        try:
            if (sys_dir / "index").exists() and (sys_dir / "index").read_text().strip() != "0":
                continue
        except OSError:
            pass
        name = ""
        try:
            name = (sys_dir / "name").read_text().strip()
        except OSError:
            pass
        if not name and not (sys_dir / "device").exists():
            continue
        vidpid = ""
        try:
            target = (sys_dir / "device").resolve()
            probe = target
            for _ in range(5):
                if (probe / "idVendor").is_file() and (probe / "idProduct").is_file():
                    vidpid = (
                        probe.joinpath("idVendor").read_text().strip().lower()
                        + ":"
                        + probe.joinpath("idProduct").read_text().strip().lower()
                    )
                    break
                probe = probe.parent
        except OSError:
            pass
        nodes[num] = {
            "video": num,
            "device": f"/dev/video{num}",
            "name": name,
            "vidpid": vidpid,
            "sys_device": str((sys_dir / "device").resolve()) if (sys_dir / "device").exists() else "",
        }
    return nodes


def vhci_loaded() -> bool:
    return bool(glob.glob("/sys/devices/platform/vhci_hcd*"))


def ensure_vhci_module(timeout: float = 3.0) -> None:
    """确保 WSL 内核加载了 vhci-hcd；未加载时尝试通过 wsl.exe root 自动加载。"""
    if vhci_loaded():
        return
    try:
        subprocess.run(["modprobe", "vhci-hcd"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
    if vhci_loaded():
        return
    wsl_exe = shutil.which("wsl.exe") or "/mnt/c/Windows/System32/wsl.exe"
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    if Path(wsl_exe).is_file():
        cmd = [wsl_exe]
        if distro:
            cmd += ["-d", distro]
        cmd += ["-u", "root", "--", "modprobe", "vhci-hcd"]
        try:
            subprocess.run(cmd, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if vhci_loaded():
            return
        time.sleep(0.1)
    if not vhci_loaded():
        raise UsbForwardError(
            "WSL 未加载 vhci-hcd 模块，无法接收转发的 USB 设备。"
            "请在 WSL 终端执行：sudo modprobe vhci-hcd"
        )


class UsbipdClient:
    """封装 usbipd CLI 调用。"""

    def __init__(self, usbipd_path: str, distro: str | None = None):
        self.usbipd_path = usbipd_path
        self.distro = distro if distro is not None else os.environ.get("WSL_DISTRO_NAME", "")

    def run(self, args: list[str], timeout: float = 25.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                [self.usbipd_path, *args],
                capture_output=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise UsbForwardError(f"执行 usbipd {' '.join(args)} 超时")
        except OSError as exc:
            raise UsbForwardError(f"无法执行 usbipd: {exc}")
        output = _decode(proc.stdout) + _decode(proc.stderr)
        return proc.returncode, output.strip()

    def list_devices(self) -> list[UsbipdDevice]:
        code, out = self.run(["list"], timeout=10.0)
        if code != 0:
            raise UsbForwardError(f"usbipd list 失败: {out or f'退出码 {code}'}")
        return parse_usbipd_list(out)

    def bind(self, busid: str) -> None:
        """共享设备到 usbipd；非管理员时通过 UAC 提升权限执行一次。"""
        exe = _to_windows_path(self.usbipd_path)
        script = (
            "$ErrorActionPreference='Stop';"
            f"$p = Start-Process -FilePath '{exe}' -ArgumentList @('bind','--busid','{busid}') "
            "-Verb RunAs -WindowStyle Hidden -Wait -PassThru;"
            "exit $p.ExitCode"
        )
        out = run_powershell(script, timeout=90.0)
        if out is None:
            raise UsbForwardError(
                f"绑定 USB 设备 {busid} 需要管理员权限（已请求 UAC 提权）。"
                "请在 Windows 弹出的用户账户控制窗口中点击“是”；"
                f"也可在管理员 PowerShell 中手动执行：usbipd bind --busid {busid}"
            )
        code, _ = self.run(["list"], timeout=10.0)
        devs = {d.busid: d for d in self.list_devices()}
        dev = devs.get(busid)
        if dev is None or not (dev.shared or dev.attached):
            raise UsbForwardError(f"绑定 USB 设备 {busid} 未生效，请重试或在管理员 PowerShell 中手动执行 usbipd bind --busid {busid}")

    def attach(self, busid: str) -> None:
        if self.distro:
            args = ["attach", "--wsl", self.distro, "--busid", busid]
        else:
            args = ["attach", "--wsl", "--busid", busid]
        code, out = self.run(args, timeout=30.0)
        if code != 0:
            raise UsbForwardError(f"usbipd attach 失败: {out or f'退出码 {code}'}")

    def detach(self, busid: str) -> None:
        code, out = self.run(["detach", "--busid", busid], timeout=20.0)
        if code != 0 and "not attached" not in out.lower() and "未附加" not in out:
            raise UsbForwardError(f"usbipd detach 失败: {out or f'退出码 {code}'}")


_catalog_lock = threading.Lock()
_catalog_cache: tuple[float, list[UsbipdDevice] | None, str | None] = (0.0, None, None)


def invalidate_windows_devices() -> None:
    """清空 Windows USB 设备列表缓存（attach/detach 后立即生效）。"""
    global _catalog_cache
    with _catalog_lock:
        _catalog_cache = (0.0, None, None)


def windows_devices(force: bool = False) -> list[UsbipdDevice]:
    """模块级缓存的 Windows 主机 USB 设备列表（仅 WSL 可用）。"""
    global _catalog_cache
    if not is_wsl():
        return []
    with _catalog_lock:
        now = time.monotonic()
        cache_time, cached, cached_err = _catalog_cache
        if not force and cached is not None and now - cache_time < CATALOG_REFRESH_S:
            return list(cached)
        if not force and cached_err and now - cache_time < CATALOG_REFRESH_S:
            raise UsbForwardError(cached_err)
    try:
        path = find_usbipd()
        if path is None:
            raise UsbForwardError(
                "未找到 usbipd-win。请在 Windows 上以管理员 PowerShell 执行："
                "winget install --interactive --exact dorssel.usbipd-win"
            )
        devices = UsbipdClient(path).list_devices()
    except UsbForwardError as exc:
        with _catalog_lock:
            _catalog_cache = (time.monotonic(), None, str(exc))
        raise
    with _catalog_lock:
        _catalog_cache = (time.monotonic(), list(devices), None)
    return devices


class UsbForwardManager:
    """管理 Windows USB 设备到 WSL 视频节点的转发、映射持久化与归还。"""

    def __init__(self, root: Path, usbipd_path: str | None = None):
        self.root = Path(root)
        self.mapping_path = self.root / "usb_forward.json"
        self._lock = threading.RLock()
        self._usbipd_path = usbipd_path
        self._owned: set[str] = set()
        self.mappings: dict[str, dict] = self._load_mappings()

    # ---- 基础属性 ----
    @property
    def is_wsl(self) -> bool:
        return is_wsl()

    @property
    def available(self) -> bool:
        return self.is_wsl and self._find_usbipd() is not None

    def _find_usbipd(self) -> str | None:
        if self._usbipd_path is None:
            self._usbipd_path = find_usbipd()
        return self._usbipd_path

    def _client(self) -> UsbipdClient:
        if not self.is_wsl:
            raise UsbForwardError("USB 转发仅在 WSL 环境下可用；Windows / 原生 Linux 无需转发")
        path = self._find_usbipd()
        if path is None:
            raise UsbForwardError(
                "未找到 usbipd-win。请在 Windows 上以管理员 PowerShell 执行："
                "winget install --interactive --exact dorssel.usbipd-win"
            )
        return UsbipdClient(path)

    # ---- 映射持久化 ----
    def _load_mappings(self) -> dict[str, dict]:
        path = self.root / "usb_forward.json"
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            data = raw.get("mappings", raw)
            if not isinstance(data, dict):
                return {}
            return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            return {}

    def _save_mappings(self) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.mapping_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"mappings": self.mappings}, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.mapping_path)
        except OSError:
            pass

    def _prune_mappings(self, nodes: dict[str, dict] | None = None) -> None:
        """丢弃已不存在的视频节点映射。"""
        nodes = capture_video_nodes() if nodes is None else nodes
        changed = False
        for busid in list(self.mappings):
            video = str(self.mappings[busid].get("video", ""))
            if video not in nodes:
                del self.mappings[busid]
                changed = True
        if changed:
            self._save_mappings()

    # ---- 对账：已附加但无映射时按 VID:PID 匹配 ----
    def reconcile(self, devices: list[UsbipdDevice] | None = None) -> dict[str, dict]:
        with self._lock:
            nodes = capture_video_nodes()
            self._prune_mappings(nodes)
            if devices is None:
                devices = self._client().list_devices()
            attached = sorted([d for d in devices if d.attached], key=lambda d: d.busid)
            used = {str(v.get("video")) for v in self.mappings.values()}
            changed = False
            for dev in attached:
                if dev.busid in self.mappings:
                    continue
                candidates = sorted(
                    [nid for nid, info in nodes.items()
                     if nid not in used and (not dev.vidpid or info["vidpid"] == dev.vidpid)],
                    key=lambda x: int(x),
                )
                if not candidates:
                    continue
                nid = candidates[0]
                used.add(nid)
                self.mappings[dev.busid] = {
                    "video": nid,
                    "vidpid": dev.vidpid,
                    "description": dev.description,
                }
                changed = True
            if changed:
                self._save_mappings()
            return dict(self.mappings)

    # ---- 附加 / 归还 ----
    def _wait_new_nodes(self, before: set[str], timeout: float = 15.0) -> set[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            now = set(capture_video_nodes())
            new = now - before
            if new:
                return new
            time.sleep(0.2)
        return set()

    def _wait_nodes_gone(self, videos: set[str], timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not (set(capture_video_nodes()) & videos):
                return
            time.sleep(0.1)

    def attach(self, busid: str) -> dict:
        if not BUSID_RE.match(str(busid)):
            raise UsbForwardError(f"无效的 USB BUSID: {busid}（示例: 2-1）")
        with self._lock:
            client = self._client()
            ensure_vhci_module()
            devices = client.list_devices()
            dev = next((d for d in devices if d.busid == busid), None)
            if dev is None:
                raise UsbForwardError(f"Windows 上未找到 USB 设备 {busid}，请确认相机已连接并点击“刷新”")
            if not dev.is_camera:
                # 只允许转发看起来像相机的设备，避免误接管键鼠、蓝牙等
                raise UsbForwardError(
                    f"设备 {busid}（{dev.description}）不是相机类设备，已拒绝转发"
                )

            nodes = capture_video_nodes()
            self._prune_mappings(nodes)
            existing = self.mappings.get(busid)
            if dev.attached and existing and str(existing.get("video")) in nodes:
                return dict(existing)

            if not dev.attached:
                if not dev.shared:
                    client.bind(busid)
                before = set(capture_video_nodes())
                client.attach(busid)
                invalidate_windows_devices()
                self._owned.add(busid)
                new_nodes = self._wait_new_nodes(before, timeout=15.0)
                if new_nodes:
                    nid = sorted(new_nodes, key=int)[0]
                    entry = {"video": nid, "vidpid": dev.vidpid, "description": dev.description}
                    self.mappings[busid] = entry
                    self._save_mappings()
                    return dict(entry)
                # 新节点未观察到，尝试按 VID:PID 对账
                invalidate_windows_devices()
                devices = windows_devices(force=True)
                self.reconcile(devices)
                if busid in self.mappings:
                    return dict(self.mappings[busid])
                raise UsbForwardError(
                    f"设备 {busid} 已附加但未发现新的 /dev/video* 节点，"
                    "请检查相机是否被其他程序占用或执行 ls /dev/video* 排查"
                )

            # 已附加但无映射
            invalidate_windows_devices()
            self.reconcile(windows_devices(force=True))
            if busid in self.mappings:
                return dict(self.mappings[busid])
            raise UsbForwardError(
                f"设备 {busid} 已在 WSL 中附加，但无法确定对应的 /dev/video 节点，"
                "请在设备列表中直接选择对应的 /dev/videoN 设备"
            )

    def resolve_device(self, busid: str) -> str:
        """把 usbip:BUSID 解析为 OpenCV 可用的视频设备编号（如 "0"）。"""
        entry = self.attach(busid)
        video = str(entry.get("video"))
        if video not in capture_video_nodes():
            # 映射指向的视频节点已不存在（如设备被重新插拔），清除后重新解析
            with self._lock:
                self.mappings.pop(busid, None)
                self._save_mappings()
            entry = self.attach(busid)
            video = str(entry.get("video"))
        return video

    def detach(self, busid: str) -> None:
        with self._lock:
            client = self._client()
            devices = client.list_devices()
            dev = next((d for d in devices if d.busid == busid), None)
            mapped = self.mappings.get(busid)
            if dev is not None and dev.attached:
                client.detach(busid)
                invalidate_windows_devices()
            if mapped is not None:
                self._wait_nodes_gone({str(mapped.get("video", ""))}, timeout=5.0)
            self.mappings.pop(busid, None)
            self._owned.discard(busid)
            self._save_mappings()

    def detach_owned(self) -> None:
        """停止服务时把本次会话转发进来的设备归还 Windows。"""
        with self._lock:
            owned = list(self._owned)
        for busid in owned:
            try:
                self.detach(busid)
            except Exception:
                pass

    # ---- 状态 ----
    def status(self, force: bool = False) -> dict:
        out = {
            "is_wsl": self.is_wsl,
            "available": False,
            "usbipd_path": None,
            "vhci_loaded": vhci_loaded(),
            "devices": [],
            "mappings": {},
            "video_nodes": [],
            "error": None,
            "instructions": None,
        }
        if not self.is_wsl:
            out["instructions"] = "当前不是 WSL 环境，无需 USB 转发。"
            return out
        nodes = capture_video_nodes()
        self._prune_mappings(nodes)
        out["video_nodes"] = [
            {"id": nid, "name": info["name"], "vidpid": info["vidpid"],
             "device": info["device"]}
            for nid, info in sorted(nodes.items(), key=lambda kv: int(kv[0]))
        ]
        try:
            path = self._find_usbipd()
            out["usbipd_path"] = path
            if path is None:
                out["instructions"] = (
                    "未安装 usbipd-win。请在 Windows 管理员 PowerShell 中执行："
                    "winget install --interactive --exact dorssel.usbipd-win，然后重启 WSL"
                )
                return out
            out["available"] = True
            if force or path != getattr(self, "_last_path", None):
                invalidate_windows_devices()
            self._last_path = path
            devs = windows_devices(force=True)
            self.reconcile(devs)
            out["mappings"] = dict(self.mappings)
            out["devices"] = [
                {**d.to_dict(),
                 "video": self.mappings.get(d.busid, {}).get("video")}
                for d in devs
            ]
            if not out["vhci_loaded"]:
                out["instructions"] = "WSL 未加载 vhci-hcd 模块，首次转发时会尝试自动加载；若失败请在 WSL 执行 sudo modprobe vhci-hcd"
            return out
        except UsbForwardError as exc:
            out["error"] = str(exc)
            out["instructions"] = str(exc)
            return out

    # ---- 供设备枚举使用的静态辅助 ----
    def camera_candidates(self) -> list[dict]:
        """Windows 上尚未转发进 WSL 的相机类设备，作为可连接设备项返回。"""
        if not self.is_wsl:
            return []
        try:
            devs = windows_devices()
        except UsbForwardError:
            return []
        out = []
        for d in devs:
            if d.attached or not d.is_camera:
                continue
            out.append({
                "id": f"{USBIP_PREFIX}{d.busid}",
                "label": f"{d.description} ({d.busid}，USB 转发)",
                "kind": "usbip",
            })
        return out
