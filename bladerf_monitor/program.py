"""把 FPGA 影像載入 RAM 或寫入 flash。

真正操作板子的是另一個程序（``python -m bladerf_monitor.program``），以和影像配對的 libbladeRF 執行：Monitor 自己的
libbladeRF 載入後就換不掉，可能不認得新影像。libbladeRF 會核對檔案大小，寫 flash 時寫完會讀回比對。

寫 flash 只抹除影像需要的區塊，FX3 韌體（開頭 256 KB）與 spur 校正（最後一個區塊）不動；中途斷電不會讓板子壞掉，
只是上電後沒有影像，重新寫入即可。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import library
from .images import KLE

ROOT = Path(__file__).resolve().parent.parent
TARGETS = {"ram": "RAM", "flash": "flash"}
TIMEOUT_S = {"ram": 60, "flash": 1200}
LOAD_ATTEMPTS = 3
SKIP_FPGA = "BLADERF_FORCE_NO_FPGA_PRESENT"      # libbladeRF 的環境變數：開啟時不初始化 FPGA
# libbladeRF 的進度訊息（log_info），用 \r 分隔
PROGRESS = re.compile(r"(Erasing block|Writing page|Reading page) \d+ \((\d+)%\)")
STAGES = {"Erasing block": "抹除 flash", "Writing page": "寫入 flash", "Reading page": "讀回比對"}


class ProgramError(RuntimeError):
    """給使用者看的錯誤訊息。"""


def program(serial: str, path: Path, size: str, target: str, prefix: str, on_progress=lambda stage, percent: None) -> dict:
    """在另一個程序載入或寫入，回傳結束時板子的狀態。

    Args:
        size: 影像適用的 FPGA（A4 或 A9），和板子不同時不會動作。
        prefix: 使用哪一份 libbladeRF。
        on_progress: 進度改變時呼叫；percent 不知道時是 None。

    Raises:
        ProgramError: 失敗；訊息可直接顯示給使用者。
    """
    env = library.environment(prefix)
    env.pop("BLADERF_SKIP_FPGA_SIZE_CHECK", None)      # 不讓外面的設定關掉 libbladeRF 的大小檢查
    # 新的 session：在終端機按 Ctrl-C 不會中斷寫到一半的 flash
    process = subprocess.Popen([sys.executable, "-m", "bladerf_monitor.program", serial, str(path), size, target], cwd=ROOT, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    tail: deque[str] = deque(maxlen=20)

    def read_log():
        line = b""
        while chunk := process.stderr.read1(4096):
            *lines, line = re.split(rb"[\r\n]+", line + chunk)
            for text in (part.decode(errors="replace") for part in lines):
                step = PROGRESS.search(text)
                if step:
                    on_progress(STAGES[step[1]], int(step[2]))
                elif text.strip():
                    tail.append(text.strip())
        if line.strip():
            tail.append(line.decode(errors="replace").strip())

    reader = threading.Thread(target=read_log, daemon=True)
    reader.start()
    killer = threading.Timer(TIMEOUT_S[target], process.kill)
    killer.start()
    try:
        output = process.stdout.read()
        process.wait()
    finally:
        killer.cancel()
    reader.join(5)
    process.stdout.close()
    process.stderr.close()
    try:
        result = json.loads(output.decode().splitlines()[-1])
    except (IndexError, ValueError):
        raise ProgramError(f"載入程序意外結束（{process.returncode}）：{tail[-1] if tail else '沒有訊息'}") from None
    if "error" in result:
        raise ProgramError(result["error"])
    return result


def _open(api, info, skip_fpga: bool = False):
    """開啟板子。skip_fpga 時不和 FPGA 溝通，FPGA 沒有影像或沒有回應時也開得起來。

    Raises:
        api.BladeRFError: 開啟失敗。
    """
    if skip_fpga:
        os.environ[SKIP_FPGA] = "1"
    try:
        return api.BladeRF(devinfo=info)
    finally:
        os.environ.pop(SKIP_FPGA, None)


def _load_ram(api, info, handle, path: str) -> str:
    """載入 RAM 並重新開啟確認，回傳 FPGA 版本。handle 一定會關閉。

    只看 load_fpga() 成功不夠：從執行中的影像換成時頻圖版時，它回報成功，但之後開啟都逾時（xA4 實測 5 次都是）；
    略過 FPGA 開啟、再載入一次就正常。反過來，略過 FPGA 開啟時 load_fpga() 可能在載入後的初始化回報失敗。
    所以兩者都成功才算完成，否則依當時開不開得起來選擇方式再試。
    """
    problem = ""
    for _ in range(LOAD_ATTEMPTS):
        loaded = False
        try:
            handle.load_fpga(path)
            loaded = True
        except api.BladeRFError as exc:
            problem = f"載入失敗（{type(exc).__name__}）"
        finally:
            handle.close()
        try:
            handle = _open(api, info)
        except api.BladeRFError as exc:
            problem = f"載入後 FPGA 沒有回應（{type(exc).__name__}）"
            handle = _open(api, info, skip_fpga=True)
            continue
        if loaded:
            version = handle.get_fpga_version().describe
            handle.close()
            return version
    handle.close()
    raise ProgramError(f"載入 RAM {LOAD_ATTEMPTS} 次都沒有成功：{problem}。把板子的電源拔掉再接回，會恢復成 flash 內的影像")


def _operate(device, serial: str, path: str, size: str, target: str) -> dict:
    """在子程序內執行。"""
    api = device._bladerf
    if api is None:
        raise ProgramError(f"無法載入 libbladeRF：{device.IMPORT_ERROR}")
    found = [d for d in api.get_device_list() if d.serial_str == serial]
    if not found:
        raise ProgramError("找不到這片 bladeRF，可能已拔除")
    try:
        try:
            handle = _open(api, found[0])
        except api.BladeRFError:       # FPGA 沒有回應的板子也要能救回來
            handle = _open(api, found[0], skip_fpga=True)
    except api.BladeRFError as exc:
        raise ProgramError(f"開啟失敗（{type(exc).__name__}）。裝置可能正被其他程式使用") from exc
    keep = True
    try:
        if handle.board_name != "bladerf2":
            raise ProgramError(f"只支援 bladeRF 2.0 micro，這片是 {handle.board_name}")
        board = KLE.get(int(handle.get_fpga_size()))
        if board != size:
            raise ProgramError(f"影像是 x{size} 用的，這片是 x{board or '未知'}，沒有寫入任何資料")
        started = time.monotonic()
        result = {}
        if target == "ram":
            keep = False
            result["fpga"] = _load_ram(api, found[0], handle, path)
        else:
            try:
                handle.flash_fpga(path)
            except api.BladeRFError as exc:
                raise ProgramError(f"寫入 flash 失敗（{type(exc).__name__}）。flash 內的影像可能不完整，請重新寫入；板子本身不受影響") from exc
        return {**result, "seconds": round(time.monotonic() - started, 1)}
    finally:
        if keep:
            handle.close()


def main() -> None:
    from . import device
    serial, path, size, target = sys.argv[1:]
    if device._bladerf is not None:
        device._bladerf.set_verbosity(device._bladerf.libbladeRF.BLADERF_LOG_LEVEL_INFO)
    try:
        result = _operate(device, serial, path, size, target)
    except ProgramError as exc:
        result = {"error": str(exc)}
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
