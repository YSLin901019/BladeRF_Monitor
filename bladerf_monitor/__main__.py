"""啟動入口：``python3 -m bladerf_monitor``。"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import sys
import threading
from pathlib import Path

from . import library
from .yolo import options as yolo_options

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _lan_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # UDP connect 不會送出封包
            return probe.getsockname()[0]
    except OSError:
        return None


def _use_saved_library(folder: Path) -> None:
    """改用上次選的 libbladeRF（會重新執行自己）；要在匯入 device 之前呼叫。"""
    saved = library.Libraries(folder / "library.json").saved()
    if saved:
        library.restart(saved)


def _prepare_yolo(monitor, start: bool) -> None:
    """套用命令列的 YOLO 選項；選項有錯或缺套件時直接結束，不等到打開頁面才發現。"""
    try:
        engine = monitor.yolo()
    except ValueError as exc:
        sys.exit(f"錯誤：{exc}")
    if start:
        engine.start()


def main() -> None:
    if sys.argv[1:2] == ["yolo-bench"]:
        from .yolo import bench
        args = bench.parse_args(sys.argv[2:])
        _use_saved_library(DATA_DIR)
        bench.run(args, DATA_DIR / "yolo")
        return
    parser = argparse.ArgumentParser(description="BladeRF 監測軟體（網頁介面）")
    parser.add_argument("--host", default="0.0.0.0", help="監聽位址；只給本機用填 127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--presets", type=Path,
                        default=DATA_DIR / "presets.json")
    yolo_options.add_arguments(parser, "yolo-")
    parser.add_argument("--yolo-autostart", action="store_true", help="啟動後立即開始 YOLO 辨識")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    _use_saved_library(args.presets.parent)
    # 選定之後才能匯入：匯入 device 就會載入 libbladeRF
    from . import device
    from .server import Monitor, make_server

    monitor = Monitor(args.presets, yolo_args=args)
    server = make_server(args.host, args.port, monitor)
    monitor.recordings.rename_old_folders()      # 開埠成功才做，不動到另一個執行中的 Monitor
    print(f"libbladeRF {device.library_version()} ({device.library_path() or '未載入'})")
    print(f"BladeRF Monitor: http://localhost:{args.port}/")
    if args.host == "0.0.0.0" and _lan_address():
        print(f"區網其他電腦：   http://{_lan_address()}:{args.port}/  （沒有登入保護）")

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    monitor.request_restart = shutdown
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    # 關掉終端機視窗時也要正常結束，否則正在發射的 TX 不會關；用 nohup 執行時維持忽略
    if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, shutdown)
    try:
        if args.yolo_autostart or args.yolo_model or args.yolo_source:
            _prepare_yolo(monitor, args.yolo_autostart)
        server.serve_forever()
    finally:
        server.server_close()
        monitor.close()  # 停止任務鏈並釋放裝置
    if monitor.next_library is not None:
        print("切換 libbladeRF，重新啟動…")
        library.restart(monitor.next_library)


if __name__ == "__main__":
    main()
