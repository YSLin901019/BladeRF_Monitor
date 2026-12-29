"""一片裝置的控制工作階段：任務鏈執行緒、顯示資料與統計。"""

from __future__ import annotations

import itertools
import logging
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime
from functools import partial

import numpy as np

from . import __version__, dsp, transmit
from .decode import BOTH_ANTENNAS, DecodeCollector, DecodeLog
from .device import (STFT_BIN_HZ, STFT_BINS, STFT_HOP, STFT_RATE_HZ, BladeDevice, capture_samples, stft_frames,
                     sweep_flag_names)
from .receive import stream_options
from .recording import Writer
from .stats import Stats

logger = logging.getLogger("bladerf_monitor.session")

SPECTROGRAM_MIN_INTERVAL = 0.15  # 每個中心頻最多約 6 張/秒
MAX_CONSECUTIVE_ERRORS = 5
MAX_ISSUES = 60                  # 同類的警告與錯誤合併成一筆，最多保留幾種
LOG_SENT = 100                   # 每次更新送給瀏覽器的訊息數
RUN_TELEMETRY_INTERVAL_S = 1.0   # 執行中讀取裝置狀態的最短間隔；讀一次約 5 ms，不必每個步驟都讀
# 從哪裡啟動：任務串、即時 Sweep、IQ 擷取、STFT 時頻圖、WiFi 解碼、解碼實驗室的錄製、IQ 錄製頁，以及 IQ 發射頁
SOURCES = ("chain", "sweep", "iq", "stft", "wifi", "record", "iqrec", "tx")


class SpectrogramWorker:
    """在獨立執行緒算時頻圖，避免拖慢擷取時序；忙不過來就丟掉舊的。"""

    def __init__(self, stats: Stats):
        self._stats = stats
        self._cond = threading.Condition()
        self._pending: dict[str, tuple] = {}
        self._submitted: dict[str, float] = {}
        self._frames: dict[str, dict] = {}
        self._seq = 0
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="spectrogram", daemon=True)
        self._thread.start()

    def submit(self, key: str, raw: np.ndarray, meta: dict, render=None) -> None:
        """render(raw) 產生影像與指標；沒給時 raw 是交錯 I/Q，在這裡做 FFT。"""
        now = time.monotonic()
        with self._cond:
            if key in self._pending or now - self._submitted.get(key, 0.0) < SPECTROGRAM_MIN_INTERVAL:
                return
            self._submitted[key] = now
        copy = raw.copy()  # 擷取緩衝區下一次會被覆寫
        with self._cond:
            self._pending[key] = (copy, meta, render or _iq_image)
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                key = next(iter(self._pending))
                raw, meta, render = self._pending.pop(key)
            try:
                with self._stats.timed(meta["step"], "時頻圖運算 (背景)", timeline=False):
                    frame = render(raw)
            except Exception:
                logger.exception("spectrogram failed")
                continue
            with self._cond:
                self._seq += 1
                self._frames[key] = {**meta, **frame, "key": key, "seq": self._seq}

    def frames_since(self, seq: int) -> tuple[list[dict], list[str]]:
        with self._cond:
            new = [f for f in self._frames.values() if f["seq"] > seq]
            return new, list(self._frames)

    def clear(self) -> None:
        with self._cond:
            self._pending.clear()
            self._frames.clear()
            self._submitted.clear()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()
        self._thread.join(timeout=2)


IWAVE_FULL_SCALE = 128.0  # iWaveRx 兩支天線時的 int8 IQ；只收一支的 int16 用 dsp.FULL_SCALE


def _iq_image(raw: np.ndarray) -> dict:
    return dsp.spectrogram(raw.reshape(-1), full_scale=IWAVE_FULL_SCALE if raw.dtype == np.int8 else dsp.FULL_SCALE)


# IQ 擷取開頭連續幾個全零樣本以上才警告
ZERO_RUN_WARN = 16


def _air_seconds(step: dict) -> float | None:
    """每次擷取涵蓋的訊號長度；sweep 與解碼沒有固定的長度，階段本身就是收訊時間。"""
    if step["type"] == "iq":
        if step["tune"] == "iwave":
            return step["duration_ms"] / 1e3
        rate = int(round(step["sample_rate_msps"] * 1e6))
        return capture_samples(rate, step["duration_ms"]) / rate
    if step["type"] == "stft":
        return stft_frames(step["duration_ms"]) * STFT_HOP / STFT_RATE_HZ
    return None


def _record_rate(step: dict) -> int:
    return int(round(step["sample_rate_msps"] * 1e6))


def _record_samples(step: dict) -> int:
    return int(step["duration_s"] * _record_rate(step))


def _iso(seconds: float) -> str:
    """本地時間，含時區。"""
    return datetime.fromtimestamp(seconds).astimezone().isoformat(timespec="milliseconds")


class Session:
    """擁有一個 ``BladeDevice``；硬體只由持有 ``_device_lock`` 的執行緒存取。"""

    def __init__(self, serial: str, device_factory=BladeDevice):
        self.serial = serial
        self._device_factory = device_factory
        self.device = device_factory(serial)  # 借出期間是 None
        self.lent_to: str | None = None
        self._device_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = Stats()
        self.spectrograms = SpectrogramWorker(self.stats)
        self._sweeps: dict[int, dict] = {}
        self._sweep_seq = 0
        self.decodes = DecodeLog()
        self._log: deque[dict] = deque(maxlen=200)
        self._issues: dict[tuple[str, str], dict] = {}  # 這次任務的警告與錯誤，數字不同的視為同一種
        self._progress = {"cycle": 0, "step": -1, "loops": 0}
        self._error: str | None = None
        self.chain: dict | None = None
        self.source = "chain"
        self.label = ""
        self._started_at: float | None = None
        self._ended_at: float | None = None
        self._cycles_done = 0
        self._recorded: str | None = None  # 最近一筆錄製檔的編號
        self._transmitted: dict | None = None  # 最近一次發射的結果
        self.recordings = None  # 錄製檔的 RecordingStore（由 Monitor 設定）
        self.host_usage = None  # 給一段時間（起、迄）回傳主機資源用量（由 Monitor 設定）
        self.front_end = None  # 前端放大模組（由 Monitor 設定）；只用來記下任務當時的濾波與級數
        self._front_end_at_start: tuple = (None, 0)
        self.on_finish = None  # 任務鏈結束時以執行摘要呼叫（由 Monitor 設定，用來存歷史紀錄）
        self._telemetry_at = 0.0
        try:
            self.info = self.device.static_info()
            self.telemetry = self.device.telemetry()
        except Exception:
            self.spectrograms.close()
            self.device.close()
            raise
        self.log("info", "已連接裝置")

    # ── 狀態 ──────────────────────────────────────────────
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def log(self, level: str, message: str) -> None:
        now = time.time()
        with self._lock:
            self._log.append({"t": now, "level": level, "message": message})
            if level == "info":
                return
            key = (level, re.sub(r"\d[\d,.]*", "#", message))
            issue = self._issues.pop(key, None) or {"level": level, "count": 0, "first_t": now}
            issue.update(message=message, count=issue["count"] + 1, last_t=now)
            self._issues[key] = issue       # 移到最後＝最近發生
            while len(self._issues) > MAX_ISSUES:
                self._issues.pop(next(iter(self._issues)))

    def status(self) -> dict:
        with self._lock:
            return {
                "serial": self.serial,
                "running": self.running,
                "stopping": self.running and self._stop.is_set(),
                "progress": dict(self._progress),
                "error": self._error,
                "telemetry": self.telemetry,
                "chain": self.chain,
                "source": self.source,
                "label": self.label,
                "started_at": self._started_at,
                "ended_at": self._ended_at,
                "cycles_done": self._cycles_done,
                "lent_to": self.lent_to,
                "recorded": self._recorded,
                "transmitted": self._transmitted,
                "tx_open": bool(getattr(self.device, "tx_open", False)),
            }

    def issues(self) -> list[dict]:
        """這次任務的警告與錯誤，最近發生的在前；同類的合併並累計次數。"""
        with self._lock:
            return [dict(issue) for issue in reversed(self._issues.values())]

    def refresh_telemetry(self) -> None:
        """閒置時更新溫度與 RF 設定（最多每 2 秒）；執行中由任務執行緒更新。"""
        if time.monotonic() - self._telemetry_at < 2.0:
            return
        if not self._device_lock.acquire(blocking=False):
            return
        try:
            if self.device is None:
                return
            self._telemetry_at = time.monotonic()
            self.telemetry = self.device.telemetry()
        except Exception as exc:  # 拔除裝置時仍要能顯示狀態並按「釋放」
            self._error = f"讀取裝置狀態失敗：{exc}"
        finally:
            self._device_lock.release()

    # ── 控制 ──────────────────────────────────────────────
    def start(self, chain: dict, source: str = "chain", label: str = "") -> None:
        """啟動任務鏈（chain 需已通過 ``validate_chain``）。

        source 是啟動的頁面（見 ``SOURCES``），label 是顯示用的簡短說明。
        """
        if source not in SOURCES:
            raise ValueError("來源錯誤")
        check = getattr(self.device, "check_steps", None)
        if check is not None:
            check(chain["steps"])
        transmits = [s for s in chain["steps"] if s["type"] == "transmit"]
        if bool(transmits) != (source == "tx"):
            raise ValueError("發射只能從「IQ 發射」頁開始")
        for step in transmits:
            self._transmit_plan(step)       # 設定和錄製檔不合時現在就回報
        records = [s for s in chain["steps"] if s["enabled"] and s["type"] == "record"]
        if records:
            if self.recordings is None:
                raise ValueError("沒有設定錄製檔的位置")
            self.recordings.check_space(sum(_record_samples(s) for s in records))
        with self._lock:
            if self.running:
                raise ValueError("任務鏈執行中，請先停止")
            if self.lent_to:
                raise ValueError(f"bladeRF 正由 {self.lent_to}使用，請先停止 {self.lent_to}")
            self.chain = chain
            self.source = source
            self.label = str(label or "")[:120]
            self._started_at = time.time()
            self._ended_at = None
            self._cycles_done = 0
            self._error = None
            self._transmitted = None
            self._progress = {"cycle": 0, "step": -1, "loops": chain["loops"]}
            self._sweeps.clear()
            self._issues.clear()
            self._stop.clear()
            self.stats.reset()
            self.spectrograms.clear()
            self.decodes.reset()
            self._thread = threading.Thread(target=self._run, args=(chain,),
                                            name=f"chain-{self.serial[:8]}", daemon=True)
            self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        self._stop.set()
        cancel = getattr(self.device, "cancel", None)
        if cancel is not None:
            cancel()
        if wait and self._thread is not None:
            self._thread.join(timeout=wait)

    def lend(self, borrower: str) -> None:
        """關閉裝置讓 borrower 自己開啟；統計與畫面資料保留，用完以 ``take_back`` 接回。"""
        with self._lock:
            if self.running:
                raise ValueError(f"任務執行中，請先停止再開始{borrower}")
            if self.lent_to:
                raise ValueError(f"bladeRF 正由 {self.lent_to}使用")
            self.lent_to = borrower
        with self._device_lock:
            handle, self.device = self.device, None
            try:
                handle.close()
            except Exception as exc:  # 已拔除時關閉會失敗，由 borrower 開啟時回報
                logger.warning("close before lending failed: %s", exc)
        self.log("info", f"裝置交給{borrower}使用")

    def take_back(self) -> None:
        """重新開啟裝置。失敗時（例如已拔除）拋出例外，這個工作階段不能再使用。"""
        with self._device_lock:
            self.device = self._device_factory(self.serial)
            self.info = self.device.static_info()
            self.telemetry = self.device.telemetry()
        borrower, self.lent_to = self.lent_to, None
        self._error = None
        self.log("info", f"{borrower}結束，已接回裝置")

    def close(self) -> None:
        self.stop(wait=15)
        if self.running:
            raise ValueError("任務鏈尚未停下，請稍後再試")
        self.spectrograms.close()
        with self._device_lock:
            if self.device is None:
                return
            try:
                self.device.close()
            except Exception as exc:  # 已拔除的裝置關閉失敗仍要能移除
                logger.warning("close failed: %s", exc)

    def reset_stats(self) -> None:
        self.stats.reset()
        self.decodes.reset()

    def reset_hold(self) -> None:
        with self._lock:
            for entry in self._sweeps.values():
                entry["hold"] = entry["max"].copy()

    # ── 執行 ──────────────────────────────────────────────
    def _run(self, chain: dict) -> None:
        self.log("info", "任務鏈開始")
        errors = 0
        cycle = 0
        if self.front_end is not None:
            try:
                self.front_end.before_task()
            except Exception:       # 放大模組的問題不能擋住接收任務
                logger.exception("reading the front end failed")
        try:
            self._front_end_at_start = self._front_end_now()
            if not self._prepare(chain):
                return
            while not self._stop.is_set() and (not chain["loops"] or cycle < chain["loops"]):
                cycle += 1
                self.stats.start_cycle()
                started = time.perf_counter()
                for index, step in enumerate(chain["steps"]):
                    if self._stop.is_set():
                        break
                    if not step["enabled"]:
                        continue
                    with self._lock:
                        self._progress.update(cycle=cycle, step=index)
                    try:
                        with self._device_lock:
                            self._run_step(index, step, cycle)
                            if time.monotonic() - self._telemetry_at >= RUN_TELEMETRY_INTERVAL_S:
                                with self.stats.timed(index, "讀取裝置狀態"):
                                    self.telemetry = self.device.telemetry()
                                self._telemetry_at = time.monotonic()
                        errors = 0
                    except Exception as exc:
                        errors += 1
                        self.stats.interrupt()
                        message = f"步驟 {index + 1} 失敗：{type(exc).__name__}: {exc}"
                        logger.exception("step failed")
                        self.log("error", message)
                        self._error = message
                        if not chain["continue_on_error"] or errors >= MAX_CONSECUTIVE_ERRORS:
                            return
                        self._stop.wait(0.5)
                if not self._stop.is_set():
                    self.stats.add_cycle(cycle, time.perf_counter() - started)
                    self.stats.end_cycle()
                    with self._lock:
                        self._cycles_done = cycle
        finally:
            try:
                with self._device_lock:
                    self.device.release_rx()
            except Exception as exc:
                self.log("error", f"釋放裝置失敗：{exc}")
            with self._lock:
                self._progress["step"] = -1
                self._ended_at = time.time()
                done = self._cycles_done
            self.log("info", f"任務鏈結束（完成 {done} 個循環）")
            self._finish()

    def _front_end_now(self) -> tuple:
        """前端放大模組目前的設定，與到目前為止切換過幾次。"""
        return (self.front_end.brief(), self.front_end.changes) if self.front_end is not None else (None, 0)

    def _front_end_since(self, start: tuple) -> dict | None:
        """start 當時的設定；changed 表示之後切換過。沒有接模組時是 None。"""
        setting, changes = start
        return setting and {**setting, "changed": self.front_end.changes != changes}

    def _finish(self) -> None:
        """把這次執行的設定與統計交給 ``on_finish``（沒有任何步驟執行過就不記）。"""
        if self.on_finish is None:
            return
        snapshot = self.stats.snapshot()
        if not snapshot["steps"]:
            return
        status = self.status()
        info = self.info or {}
        summary = {
            "serial": self.serial,
            "source": status["source"],
            "label": status["label"],
            "started_at": status["started_at"],
            "ended_at": status["ended_at"],
            "cycles": status["cycles_done"],
            "error": status["error"],
            "chain": status["chain"],
            "device": {k: info.get(k) for k in ("firmware", "fpga", "libbladerf", "libbladerf_path",
                                                 "usb_speed")},
            "stages": snapshot["stages"],
            "steps": snapshot["steps"],
            "kinds": snapshot["kinds"],
            "timeline": snapshot["timeline"],
            "switches": snapshot["switches"],
            "cycle": snapshot["cycle"],
            "issues": self.issues(),
            "front_end": self._front_end_since(self._front_end_at_start),
        }
        if self.host_usage is not None:
            summary["host"] = self.host_usage(status["started_at"], status["ended_at"])
        try:
            self.on_finish(summary)
        except Exception:
            logger.exception("saving run summary failed")

    def _prepare(self, chain: dict) -> bool:
        """一次性的準備放在第一個循環之前，耗時另列在「整體」，不算進任何循環。"""
        configure = getattr(self.device, "set_stream_options", None)
        if configure is not None:
            with self._device_lock:
                configure(stream_options(chain["rx"]) if chain.get("rx") else None)
        prepare = getattr(self.device, "prepare", None)
        if prepare is None:
            return True
        with self._lock:
            self._progress.update(step=-1)
        try:
            with self._device_lock:
                prepare(chain["steps"], lambda stage: self.stats.timed(-1, f"啟動準備：{stage}",
                                                                       timeline=False))
        except Exception as exc:
            logger.exception("prepare failed")
            message = f"啟動準備失敗：{type(exc).__name__}: {exc}"
            self.log("error", message)
            self._error = message
            return False
        return True

    def _run_step(self, index: int, step: dict, cycle: int = 0) -> None:
        def timer(stage: str):
            return self.stats.timed(index, stage)

        self.stats.begin_step(index, _air_seconds(step))
        started = time.perf_counter()
        if step["type"] == "iq":
            amounts = self._run_iq(index, step, timer)
        elif step["type"] == "stft":
            amounts = self._run_stft(index, step, timer)
        elif step["type"] == "sweep":
            amounts = self._run_sweep(index, step, timer)
        elif step["type"] == "decode":
            amounts = self._run_decode(index, step, timer)
        elif step["type"] == "record":
            amounts = self._run_record(index, step, timer)
        elif step["type"] == "transmit":
            amounts = self._run_transmit(index, step, timer)
        else:
            with timer("等待"):
                self._stop.wait(step["duration_ms"] / 1000.0)
            amounts = {}
        wall = time.perf_counter() - started
        self.stats.record(index, "步驟合計", wall)
        self.stats.add_step_run(index, wall, kind=step["type"], cycle=cycle,
                                partial=self._stop.is_set(), **amounts)

    def _run_iq(self, index: int, step: dict, timer) -> dict:
        if step["tune"] == "iwave":
            return self._run_iq_iwave(index, step, timer)
        rate = int(round(step["sample_rate_msps"] * 1e6))
        count = capture_samples(rate, step["duration_ms"])
        samples = 0
        for _ in range(step["repeats"]):
            for freq_mhz in step["freqs_mhz"]:
                if self._stop.is_set():
                    break
                raw = self.device.capture_iq(
                    step["channel"], int(round(freq_mhz * 1e6)), rate,
                    int(round(step["bandwidth_mhz"] * 1e6)), step["gain_db"], count,
                    step["tune"] == "quick", timer)
                samples += count
                if not raw[:2 * ZERO_RUN_WARN].any():
                    # 雜訊很弱時 I、Q 偶爾會同時為 0（5 GHz、增益 40 dB 實測約 0.2%，最長連續 2 個），
                    # 開頭連續一長串的零才代表收到殘留的空資料（例如 sweep FLUSH 留在 FIFO 的值）
                    nonzero = np.flatnonzero(raw.view(np.int32))
                    lead = int(nonzero[0]) if len(nonzero) else count
                    self.log("warning", f"步驟 {index + 1} IQ {freq_mhz:g} MHz 開頭有 "
                                        f"{lead} 個全零樣本")
                self.spectrograms.submit(f"{index}:{freq_mhz:g}", raw, {
                    "step": index, "freq_mhz": freq_mhz, "sample_rate": rate,
                    "duration_ms": count / rate * 1e3, "channel": step["channel"],
                    "time": time.time(),
                })
        return {"samples": samples, "bytes": samples * 4, "air_s": samples / rate}

    def _run_iq_iwave(self, index: int, step: dict, timer) -> dict:
        rate = int(round(step["sample_rate_msps"] * 1e6))
        count = int(rate * step["duration_ms"] / 1000.0)
        samples = overruns = data_bytes = 0
        for _ in range(step["repeats"]):
            for freq_mhz in step["freqs_mhz"]:
                if self._stop.is_set():
                    break
                rx1, rx2, info = self.device.capture_iq_iwave(
                    int(round(freq_mhz * 1e6)), step["bandwidth_mhz"], step["gain_db"], count, timer,
                    step.get("antenna", BOTH_ANTENNAS), rate)
                samples += info.num_samples
                # 舊版 binding 沒有 sample_bits，一律 8 位元：每點每支天線 2 位元組，16 位元時 4 位元組
                bits = getattr(info, "sample_bits", 8)
                data_bytes += info.num_samples * (4 if bits == 12 else 2) * sum(r is not None for r in (rx1, rx2))
                if info.overrun:
                    overruns += 1
                    self.log("warning", f"步驟 {index + 1} IQ {freq_mhz:g} MHz 掉樣本："
                                        f"只收到 {info.num_samples:,} / {count:,} 點")
                for channel, raw in enumerate((rx1, rx2)):
                    if raw is None:
                        continue
                    self.spectrograms.submit(f"{index}:{freq_mhz:g}:{channel}", raw, {
                        "step": index, "freq_mhz": freq_mhz, "sample_rate": rate, "channel": channel,
                        "duration_ms": info.num_samples / rate * 1e3, "overrun": info.overrun, "bits": bits,
                        "time": time.time(),
                    })
        # 樣本數以單支天線計
        return {"samples": samples, "bytes": data_bytes, "air_s": samples / rate, "overruns": overruns}

    def _run_stft(self, index: int, step: dict, timer) -> dict:
        count = stft_frames(step["duration_ms"])
        captures = lost = data_bytes = 0
        for _ in range(step["repeats"]):
            for freq_mhz in step["freqs_mhz"]:
                if self._stop.is_set():
                    break
                capture = self.device.capture_stft(int(round(freq_mhz * 1e6)), step["channel"],
                                                   step["bandwidth_mhz"], step["gain_db"], count, timer, step["tune"])
                captures += 1
                if capture is None:
                    lost += 1
                    self.log("warning", f"步驟 {index + 1} STFT {freq_mhz:g} MHz 途中遺失資料，這一筆不採用")
                    continue
                data_bytes += capture.bins.nbytes
                self.spectrograms.submit(f"{index}:{freq_mhz:g}:stft", capture.bins, {
                    "step": index, "freq_mhz": freq_mhz, "sample_rate": STFT_RATE_HZ, "channel": step["channel"],
                    "duration_ms": count * STFT_HOP / STFT_RATE_HZ * 1e3, "source": "stft",
                    # 第 k 格的中心在 freq + (k - STFT_BINS / 2) * STFT_BIN_HZ，這裡是第 0 格的左緣
                    "left_hz": freq_mhz * 1e6 - (STFT_BINS + 1) / 2 * STFT_BIN_HZ, "span_hz": STFT_BINS * STFT_BIN_HZ,
                    "time": time.time(),
                }, partial(dsp.stft_image, clip_count=capture.clip_count, db_offset=capture.db_offset))
        frames = (captures - lost) * count
        return {"captures": captures, "lost": lost, "stft_frames": frames, "bytes": data_bytes,
                "air_s": frames * STFT_HOP / STFT_RATE_HZ}

    def _run_record(self, index: int, step: dict, timer) -> dict:
        """錄製原始 IQ。停止時保留已經錄到的部分。"""
        rate, total = _record_rate(step), _record_samples(step)
        entries = step["entries"]
        info = self.info or {}
        iwave = step["tune"] == "iwave"
        started, front_end = time.time(), self._front_end_now()
        title = "+".join(f"{e['centre_mhz']:g} MHz" if e["band"] == "custom" else e["band"] for e in entries)
        writer = Writer(self.recordings, {
            "name": step["name"] or f"{title} {time.strftime('%m-%d %H:%M:%S')}",
            "model": step["model"], "note": step["note"], "distance_m": step["distance_m"], "antenna": step["channel"],
            "rate_hz": rate, "tune": step["tune"], "started_at": _iso(started),
            # 檔案本身的格式寫在一起，離開這個程式也能讀
            "format": {"file": "iq.sc16", "type": "int16", "byte_order": sys.byteorder, "layout": "I, Q 交錯",
                       "bits": 12, "full_scale": int(dsp.FULL_SCALE)},
            "rfic_temp_c": (self.telemetry or {}).get("rfic_temp_c"), "monitor": __version__,
            "bandwidth_mhz": step["bandwidth_mhz"], "entries": entries, "requested_s": step["duration_s"], "derived": None,
            "device": {k: info.get(k) for k in ("serial", "board", "fpga_size_kle", "fpga", "firmware", "libbladerf", "usb_speed")}})

        def put(buffer, count, timestamp):
            writer.put(buffer, count, timestamp)
            with self._lock:
                self._progress["record"] = {"samples": writer.samples, "total": total, "rate_hz": rate, "gaps": writer.gaps,
                                            "segments": len(writer.segments), "centre_mhz": entry["centre_mhz"]}

        meta = None
        try:
            position = 0
            while writer.samples < total and not self._stop.is_set():
                entry = entries[position % len(entries)]
                position += 1
                left = total - writer.samples
                count = min(left, int(entry["dwell_ms"] / 1000 * rate)) if len(entries) > 1 else left
                writer.begin(centre_mhz=entry["centre_mhz"], gain_db=entry["gain_db"], band=entry["band"])
                record = self.device.record_iq if iwave else self.device.record_iq_general
                record(int(round(entry["centre_mhz"] * 1e6)), step["bandwidth_mhz"], entry["gain_db"], count,
                       step["channel"], writer.take, put, self._stop.is_set, timer, rate)
        finally:   # 途中出錯也留下已經錄到的部分
            ended = time.time()
            with timer("寫完檔案"):
                meta = writer.finish(stopped=writer.samples < total, ended_at=_iso(ended),
                                     front_end=self._front_end_since(front_end))
            with self._lock:
                self._progress.pop("record", None)
                self._recorded = meta and meta["id"]
        if writer.gaps:
            self.log("warning", f"步驟 {index + 1} 錄製掉樣本 {writer.gaps} 次，共 {writer.lost_samples / rate * 1e3:.1f} ms，"
                                "回放時會分成不同段落")
        if meta:
            self.log("info", f"錄製完成：{meta['name']}（{writer.samples / rate:.2f} s，{len(writer.segments)} 段）")
        return {"samples": writer.samples, "bytes": writer.samples * 4, "air_s": writer.samples / rate,
                "overruns": writer.gaps}

    def _transmit_plan(self, step: dict) -> transmit.Plan:
        """
        Raises:
            ValueError: 沒有這筆錄製，或設定和它不合。
        """
        if self.recordings is None:
            raise ValueError("沒有設定錄製檔的位置")
        path = self.recordings.path(step["recording"])
        if not path.is_file():
            raise ValueError("這筆錄製的 IQ 檔不見了")
        return transmit.plan(self.recordings.get(step["recording"]), step, path.stat().st_size)

    def _run_transmit(self, index: int, step: dict, timer) -> dict:
        """發射一筆錄製。TX 由 ``BladeDevice.transmit`` 保證關閉；這裡負責選段、讀檔與進度。"""
        with self.recordings.hold(step["recording"]):
            plan = self._transmit_plan(step)
            path, meta = self.recordings.path(step["recording"]), self.recordings.get(step["recording"])
            options = transmit.stream_options(plan.rate_hz)
            playout = transmit.Playout(plan.rate_hz, options["num_buffers"] * options["buffer_size"])
            reading = transmit.ReadStats()
            now = {"on": False, "part": 0, "centre_mhz": plan.parts[0].frequency_hz / 1e6}

            def report() -> dict:
                return {**now, "parts": len(plan.parts),
                        "played": playout.played, "pass_samples": plan.samples, "repeats": plan.repeats, "rate_hz": plan.rate_hz,
                        "underruns": playout.underruns, "missing_ms": playout.missing_s * 1e3, "over_pct": reading.over_pct}

            def show() -> None:
                with self._lock:
                    self._progress["transmit"] = report()

            def on_sent(count: int) -> None:
                playout.add(count)
                now["on"] = True
                show()

            def runs():
                """只有一段時由讀檔端重複，接續不中斷；要換頻率時每一遍都重新設定。"""
                single = len(plan.parts) == 1
                for _ in range(1) if single else range(plan.repeats) if plan.repeats else itertools.count():
                    for number, part in enumerate(plan.parts):
                        now.update(on=False, part=number, centre_mhz=part.frequency_hz / 1e6)
                        with transmit.Reader(path, part.spans, plan.repeats if single else 1, plan.rate_hz, plan.wide,
                                             step["digital_gain_db"], reading) as reader:
                            show()
                            yield part.frequency_hz, reader
                        playout.pause()

            source, finished = runs(), False
            try:
                self.device.transmit(step["channel"], plan.rate_hz, plan.bandwidth_mhz, step["gain_db"], source, self._stop.is_set,
                                     timer, on_sent)
                finished = not self._stop.is_set()
            finally:
                now["on"] = False
                result = {**report(), "recording": step["recording"], "name": meta["name"], "finished": finished}
                source.close()
                with self._lock:
                    self._progress.pop("transmit", None)
                    self._transmitted = result
        played = playout.played
        if playout.underruns:
            self.log("warning", f"步驟 {index + 1} 發射斷料約 {playout.underruns} 次，共約 {playout.missing_s * 1e3:.1f} ms（由主機時間推估）"
                                + (f"，讀檔來不及 {reading.waits} 次" if reading.waits else ""))
        self.log("info", f"發射{'完成' if finished else '停止'}，TX 已關閉：{meta['name']}（{played / plan.rate_hz:.2f} s）")
        return {"samples": played, "bytes": played * (4 if plan.wide else 2), "air_s": played / plan.rate_hz,
                "underruns": playout.underruns}

    def _run_decode(self, index: int, step: dict, timer) -> dict:
        amounts: dict[str, float] = {"dwells": 0, "dwell_s": 0.0, "cpu_s": 0.0}
        for _ in range(step["repeats"]):
            if self._stop.is_set() and amounts["dwells"]:
                break
            self.device.open_iwave(timer)  # 換手另外計時，不算進停留的進出時間
            collector = DecodeCollector(step)

            def on_event(event):
                collector.on_event(event)
                if self._stop.is_set():  # 停止的要求可能早於停留開始，那時的 cancel 不會生效
                    self.device.cancel()

            cpu = time.process_time()
            started = time.perf_counter()
            stats = self.device.decode(step, on_event, timer)
            wall = time.perf_counter() - started
            dwell = collector.finish(stats, wall, time.process_time() - cpu)
            if not dwell["cancelled"]:
                self.stats.record(index, "解碼停留", dwell["dwell_s"], started)
                self.stats.record(index, "解碼進出與收尾", wall - dwell["dwell_s"], started + dwell["dwell_s"])
            self.decodes.add(index, step, dwell, collector.frames)
            self._warn_decode(index, dwell)
            amounts["dwells"] += 1
            amounts["dwell_s"] += dwell["dwell_s"]
            amounts["cpu_s"] += dwell["cpu_s"]
            for key, value in dwell["counts"].items():
                if step["dji"] or not key.startswith("dji_"):  # 沒收 DJI 的步驟不記，才不會看成收到 0 個
                    amounts[key] = amounts.get(key, 0) + value
        return amounts

    def _warn_decode(self, index: int, dwell: dict) -> None:
        counts = dwell["counts"]
        problems = [f"{label} {counts[key]}" for key, label in (
            ("ofdm_dropped", "主機來不及解的 OFDM 視窗"), ("ofdm_overflow", "FPGA OFDM 溢位"),
            ("resync_words", "串流重新同步跳過的字數")) if counts[key]]
        if problems and not dwell["cancelled"]:
            self.log("warning", f"步驟 {index + 1} 解碼：{'、'.join(problems)}")

    def _run_sweep(self, index: int, step: dict, timer) -> dict:
        done = bad = 0
        run_s = span = 0.0
        last = time.perf_counter()
        for result in self.device.sweep(step, timer, self._stop.is_set):
            now = time.perf_counter()
            done += 1
            if done > 1:          # 首次含串流啟動，不算進穩態掃描速率
                run_s += now - last
            last = now
            span += result["bin_hz"] * len(result["avg"])
            if not result["ok"]:
                bad += 1
                reason = "、".join(sweep_flag_names(result["flags"])) or "步進數不足"
                done_steps = result["completed_steps"]
                self.log("warning", f"步驟 {index + 1} sweep 異常：{reason}（flags=0x{result['flags']:x}"
                                    + (f"，步進 {done_steps}/{result['steps']}" if done_steps is not None else "")
                                    + "）")
            self._store_sweep(index, step, result)
        amounts = {"sweeps": done, "span_hz": span, "bad": bad}
        errors = getattr(self.device, "last_stream_errors", None)
        if errors is not None:
            amounts["stream_errors"] = sum(errors.values())
            if amounts["stream_errors"]:
                detail = "、".join(f"{k}={v}" for k, v in errors.items() if v)
                self.log("warning", f"步驟 {index + 1} sweep 串流錯誤：{detail}")
        if done > 1:
            # run_sweeps_per_s 用穩態部分換算回全部次數
            amounts["sweep_run_s"] = run_s * done / (done - 1)
        return amounts

    def _store_sweep(self, index: int, step: dict, result: dict) -> None:
        avg = result["avg"].copy()
        peak = result["max"].copy()
        with self._lock:
            previous = self._sweeps.get(index)
            if previous is not None and len(previous["hold"]) == len(peak):
                hold = np.fmax(previous["hold"], peak)
            else:
                hold = peak.copy()
            self._sweep_seq += 1
            self._sweeps[index] = {
                "seq": self._sweep_seq, "avg": avg, "max": peak, "hold": hold,
                "start_hz": result["start_hz"], "bin_hz": result["bin_hz"],
                "flags": result["flags"], "ok": result["ok"], "mode": step["mode"],
                "channel": step["channel"], "time": time.time(),
            }

    # ── 顯示資料 ───────────────────────────────────────────
    def live(self, iq_since: int, sweep_since: int, sweep_step: int | None,
             view_lo: float | None, view_hi: float | None, points: int,
             runs_since: int | None = None, frames_since: int = 0) -> dict:
        """瀏覽器輪詢用：狀態、統計、log，以及比 since 新的影像、頻譜與逐次紀錄。"""
        frames, keys = self.spectrograms.frames_since(iq_since)
        out = {**self.status(), "stats": self.stats.snapshot(), "iq": frames, "iq_keys": keys}
        if runs_since is not None:
            out["runs"] = self.stats.runs_since(runs_since)
        out["issues"] = self.issues()
        with self._lock:
            out["log"] = list(self._log)[-LOG_SENT:]
            out["sweep_steps"] = sorted(self._sweeps)
            entry = None
            if self._sweeps:
                if sweep_step in self._sweeps:
                    chosen = sweep_step
                else:  # 自動跟隨最新掃描的步驟
                    chosen = max(self._sweeps, key=lambda k: self._sweeps[k]["seq"])
                entry = self._sweeps[chosen]
        out["decode"] = self.decodes.snapshot(frames_since)
        out["sweep"] = None
        if entry is not None and entry["seq"] > sweep_since:
            traces = {}
            for name in ("avg", "max", "hold"):
                data, left, width = dsp.reduce_spectrum(
                    entry[name], entry["start_hz"], entry["bin_hz"], view_lo, view_hi, points)
                traces[name] = dsp.quantize_db(data)
            out["sweep"] = {
                **traces, "step": chosen, "seq": entry["seq"], "left_hz": left, "width_hz": width,
                "points": len(data), "full_lo_hz": entry["start_hz"] - entry["bin_hz"] / 2,
                "full_hi_hz": entry["start_hz"] + (len(entry["avg"]) - 0.5) * entry["bin_hz"],
                "ok": entry["ok"], "flags": entry["flags"],
                "flag_names": sweep_flag_names(entry["flags"]), "mode": entry["mode"],
                "channel": entry["channel"], "time": entry["time"],
            }
        return out
