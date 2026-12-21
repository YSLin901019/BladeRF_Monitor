"""找出佔用硬體（bladeRF USB 節點、/dev/hailo0）的行程，讓錯誤訊息能直接指出是誰。"""

from __future__ import annotations

import os
from pathlib import Path

HAILO_DEVICE = "/dev/hailo0"


def holders_of(device_path: str, limit: int = 8) -> list[dict]:
    """掃描 /proc/*/fd，回傳開著該裝置節點的行程（只看得到有權限的行程）。"""
    try:
        target = os.stat(device_path).st_rdev
    except OSError:
        return []
    found: list[dict] = []
    me = os.getpid()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == me:
            continue
        fd_dir = proc / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    st = os.stat(fd)
                except OSError:
                    continue
                if st.st_rdev == target and st.st_rdev != 0:
                    found.append(_describe(proc))
                    break
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        if len(found) >= limit:
            break
    return found


def _describe(proc: Path) -> dict:
    try:
        cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        cmd = ""
    try:
        comm = (proc / "comm").read_text().strip()
    except OSError:
        comm = ""
    return {"pid": int(proc.name), "name": comm, "cmd": cmd[:160]}


def usb_node(bus: int, addr: int) -> str:
    return f"/dev/bus/usb/{int(bus):03d}/{int(addr):03d}"


def busy_hint(holders: list[dict]) -> str:
    if not holders:
        return ""
    who = "、".join(f"{h['name']}(PID {h['pid']})" for h in holders[:3])
    return (f"裝置被 {who} 佔用。若是 iSmartWave 主系統，請先執行 "
            "sudo systemctl stop ismartwave.target，測完再 start。")
