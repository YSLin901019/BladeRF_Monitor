"""啟動入口：``python3 -m bladerf_monitor``。"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import threading
from pathlib import Path

from . import library


def _lan_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # UDP connect 不會送出封包
            return probe.getsockname()[0]
    except OSError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="BladeRF 監測軟體（網頁介面）")
    parser.add_argument("--host", default="0.0.0.0", help="監聽位址；只給本機用填 127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--presets", type=Path,
                        default=Path(__file__).resolve().parent.parent / "data" / "presets.json")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    saved = library.Libraries(args.presets.with_name("library.json")).saved()
    if saved:
        library.restart(saved)
    # 選定之後才能匯入：匯入 device 就會載入 libbladeRF
    from . import device
    from .server import Monitor, make_server

    monitor = Monitor(args.presets)
    server = make_server(args.host, args.port, monitor)
    print(f"libbladeRF {device.library_version()} ({device.library_path() or '未載入'})")
    print(f"BladeRF Monitor: http://localhost:{args.port}/")
    if args.host == "0.0.0.0" and _lan_address():
        print(f"區網其他電腦：   http://{_lan_address()}:{args.port}/  （沒有登入保護）")

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    monitor.request_restart = shutdown
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        monitor.close()  # 停止任務鏈並釋放裝置，讓主系統可以接手
    if monitor.next_library is not None:
        print("切換 libbladeRF，重新啟動…")
        library.restart(monitor.next_library)


if __name__ == "__main__":
    main()
