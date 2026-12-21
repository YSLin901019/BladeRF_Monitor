"""Wi-Fi 解碼的離線速度測試：用錄下的 OFDM 視窗與偵測器串流，不需要裝置。

資料取自 iWave_bladeRF2_rx_FPGA 的 ``tests/data``：53 個實錄 OFDM 視窗（附預期結果），
以及 RTL 模擬輸出的 DSSS、OFDM 串流各一段（12 ms 訊號、一個帶 OpenDroneID 的 frame）。
"""

from __future__ import annotations

import json
import logging
import os
import platform
import threading
import time
from pathlib import Path

import numpy as np

from . import device

logger = logging.getLogger("bladerf_monitor.bench")

VECTORS_PATH = Path(__file__).with_name("bench_vectors.npz")
WINDOW_PASSES = 20     # 每個視窗解幾次
REPLAY_PASSES = 100    # 每段串流重播幾次
REPLAY_SIGNAL_MS = 12.0
REPLAY_CHANNELS = {"dsss": 6, "ofdm": 1}  # 模擬時設定的 Wi-Fi 頻道


def summarize(seconds: list[float]) -> dict:
    """一組耗時（秒）→ 次數、平均、p50、p95、最大（µs）。"""
    values = np.asarray(seconds) * 1e6
    p50, p95 = np.percentile(values, (50, 95))
    return {"calls": int(values.size), "avg_us": float(values.mean()), "p50_us": float(p50),
            "p95_us": float(p95), "max_us": float(values.max())}


def _timed(function, *args):
    started = time.perf_counter()
    result = function(*args)
    return result, time.perf_counter() - started


def run(api, progress=lambda fraction: None) -> dict:
    """跑完整個測試。``api`` 是 ``bladerf.iwave_rx`` 模組。"""
    with np.load(VECTORS_PATH) as data:
        windows, expected, psdus = data["windows"], data["expected"].tolist(), data["psdu"].tolist()
        words = {phy: data[f"{phy}_words"] for phy in REPLAY_CHANNELS}
    windows = [w.reshape(-1, 2) for w in windows]
    total = WINDOW_PASSES + 2

    times: dict[str, list[float]] = {}
    short_times, matched = [], 0
    for number in range(WINDOW_PASSES):
        for window, code, psdu in zip(windows, expected, psdus):
            result, seconds = _timed(api.ofdm_decode_window, window)
            times.setdefault(result.code.name.lower(), []).append(seconds)
            short_times.append(_timed(api.ofdm_window_is_short, window)[1])
            if number == 0:
                matched += result.code.name.lower() == code and (result.psdu or b"").hex() == psdu
        progress((number + 1) / total)

    replays = []
    for phy, channel in REPLAY_CHANNELS.items():
        config = api.decode_config(api.Band.B2G4, wifi_channel=channel)
        seconds, good = [], 0
        for _ in range(REPLAY_PASSES):
            started = time.perf_counter()
            with api.StreamDecoder(config) as decoder:
                decoder.feed(words[phy])
                result = decoder.finish()
            seconds.append(time.perf_counter() - started)
            good += sum(type(e).__name__ == "OdidEvent" and e.phy.name == f"WIFI_{phy.upper()}"
                        for e in result.events)
        row = summarize(seconds)
        replays.append({"phy": phy, **row, "signal_ms": REPLAY_SIGNAL_MS, "bytes": int(words[phy].nbytes),
                        "realtime": REPLAY_SIGNAL_MS * 1e3 / row["avg_us"],
                        "frames_ok": good, "frames_expected": REPLAY_PASSES})
        progress((WINDOW_PASSES + len(replays)) / total)

    everything = [s for values in times.values() for s in values]
    return {
        "codes": {code: summarize(values) for code, values in times.items()},
        "all": summarize(everything),
        "windows_per_s": len(everything) / sum(everything),
        "short_check": summarize(short_times),
        "matched": matched, "windows": len(windows),
        "replays": replays,
    }


class Bench:
    """在背景執行緒跑一次測試，結果存檔；同時只跑一個。"""

    def __init__(self, path: Path, api=None):
        self._path = path
        self._api = api if api is not None else device.iwave_rx
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._progress = 0.0
        self._error: str | None = None

    def status(self) -> dict:
        try:
            result = json.loads(self._path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            result = None
        with self._lock:
            return {"available": self._available(), "running": self._running(),
                    "progress": self._progress, "error": self._error, "result": result}

    def _available(self) -> bool:
        return hasattr(self._api, "ofdm_decode_window")  # 沒有 iWaveRx 或時頻圖版的 libbladeRF 沒有解碼

    def _running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, device_busy: bool) -> None:
        """device_busy：開始時有沒有任務在跑（會搶 CPU，結果要標示）。"""
        if not self._available():
            raise ValueError("這版 libbladeRF 沒有 iWaveRx 的解碼功能，無法測試解碼速度")
        with self._lock:
            if self._running():
                raise ValueError("速度測試執行中")
            self._progress, self._error = 0.0, None
            self._thread = threading.Thread(target=self._run, args=(device_busy,), name="bench", daemon=True)
            self._thread.start()

    def _run(self, device_busy: bool) -> None:
        started = time.time()
        try:
            result = run(self._api, self._set_progress)
            result.update(t=started, duration_s=time.time() - started, device_busy=device_busy,
                          library=device.library_version(), library_path=device.library_path(),
                          machine=platform.machine(), cpus=os.cpu_count())
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            temp.replace(self._path)
        except Exception as exc:
            logger.exception("bench failed")
            with self._lock:
                self._error = f"{type(exc).__name__}: {exc}"

    def _set_progress(self, fraction: float) -> None:
        with self._lock:
            self._progress = fraction
