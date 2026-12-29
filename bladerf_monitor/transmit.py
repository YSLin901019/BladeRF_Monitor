"""把錄製檔發射出去：選段、換算格式、串流讀檔，以及估計播放進度與斷料（不碰硬體）。

錄製檔可能有好幾 GB，所以由另一個執行緒一塊一塊讀，只放 ``QUEUE_S`` 秒在記憶體，錄製檔本身只讀不寫。
一筆錄製可能換過中心頻率；發射時同一個頻率的連續段落接成一段（``Part``），換頻率時先關 TX 再換。
"""

from __future__ import annotations

import itertools
import math
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .recording import SAMPLE_BYTES

NORMAL_RATE_HZ = 61_440_000    # 超過就要用 bladeRF 的超取樣模式；該模式的 TX 只收 8 位元樣本
MIN_RATE_HZ = 521_000
MAX_RATE_HZ = 122_880_000
FREQ_RANGE_MHZ = (47, 6000)    # 以下兩個是 bladeRF 2.0 TX 的範圍（libbladeRF 的 bladerf2_common.h）
GAIN_RANGE_DB = (-23, 66)      # 60 dB 時滿刻度約 0 dBm；-23 是最小的整數值
DIGITAL_GAIN_RANGE_DB = (0, 60)
MAX_REPEATS = 1_000_000
MIN_SPAN_S = 1e-3

NUM_BUFFERS = 256
NUM_TRANSFERS = 32
MAX_BUFFER = 32768             # 76.8 MS/s 時整個 USB 佇列約 109 ms
BUFFER_ALIGN = 1024
RING_S = 0.2
CHUNK_S = 0.02                 # 一次送這麼長：停止與進度的反應時間
QUEUE_S = 0.5
READ_TIMEOUT_S = 5             # 磁碟這麼久沒有回應就放棄，免得 TX 一直開著等
CLIP_STRIDE = 64


@dataclass
class Part:
    """同一個發射頻率、接續送出的樣本。``spans`` 是檔案內的 (起點, 樣本數)。"""

    centre_mhz: float           # 錄製時的中心頻率
    frequency_hz: int           # 發射的頻率
    spans: list[tuple[int, int]] = field(default_factory=list)

    @property
    def samples(self) -> int:
        return sum(count for _, count in self.spans)


@dataclass
class Plan:
    rate_hz: int
    bandwidth_mhz: float
    parts: list[Part]
    repeats: int                # 0 是一直重複

    @property
    def samples(self) -> int:
        """播一遍的樣本數。"""
        return sum(part.samples for part in self.parts)

    @property
    def wide(self) -> bool:
        """樣本以 16 位元送出；超取樣模式只能用 8 位元。"""
        return self.rate_hz <= NORMAL_RATE_HZ


def plan(meta: dict, step: dict, file_bytes: int) -> Plan:
    """依設定從錄製檔選出要發射的樣本。

    Raises:
        ValueError: 設定和這筆錄製不合；訊息可直接顯示給使用者。
    """
    rate = int(meta["rate_hz"])
    if not MIN_RATE_HZ <= rate <= MAX_RATE_HZ:
        raise ValueError(f"這筆錄製的取樣率 {rate / 1e6:g} MS/s 超出 bladeRF 能發射的範圍")
    if file_bytes < meta["samples"] * SAMPLE_BYTES:
        raise ValueError("錄製檔比 meta.json 記載的短，可能不完整，不能發射")
    first = round(step["start_s"] * rate)
    last = meta["samples"] if step["stop_s"] is None else min(meta["samples"], round(step["stop_s"] * rate))
    if last - first < math.ceil(MIN_SPAN_S * rate):
        raise ValueError(f"發射的片段至少要 {MIN_SPAN_S * 1e3:g} ms，而且要在錄製的長度內")
    only, target = step["only_mhz"], step["centre_mhz"]
    parts: list[Part] = []
    for segment in meta["segments"]:
        begin, end = max(first, segment["offset"]), min(last, segment["offset"] + segment["samples"])
        centre = segment["centre_mhz"]
        if begin >= end or (only is not None and centre != only):
            continue
        if not parts or parts[-1].centre_mhz != centre:
            frequency = centre if target is None else target
            if not FREQ_RANGE_MHZ[0] <= frequency <= FREQ_RANGE_MHZ[1]:
                raise ValueError(f"發射頻率需為 {FREQ_RANGE_MHZ[0]} 到 {FREQ_RANGE_MHZ[1]} MHz")
            parts.append(Part(centre, int(round(frequency * 1e6))))
        spans = parts[-1].spans
        if spans and sum(spans[-1]) == begin:
            spans[-1] = (spans[-1][0], spans[-1][1] + end - begin)
        else:
            spans.append((begin, end - begin))
    if not parts:
        raise ValueError(f"選的時間範圍內沒有 {only:g} MHz 的樣本")
    if target is not None and len({part.centre_mhz for part in parts}) > 1:
        raise ValueError("這段錄製有好幾個中心頻率，要改發射頻率時請先選定其中一個")
    return Plan(rate, min(max(float(meta.get("bandwidth_mhz") or rate / 1e6), 0.2), 56.0), parts, step["repeats"])


def stream_options(rate: int) -> dict:
    """USB 佇列的大小：涵蓋約 ``RING_S`` 秒，高取樣率時受 ``MAX_BUFFER`` 限制。"""
    size = max(1, round(rate * RING_S / NUM_BUFFERS / BUFFER_ALIGN)) * BUFFER_ALIGN
    return {"num_buffers": NUM_BUFFERS, "buffer_size": min(size, MAX_BUFFER), "num_transfers": NUM_TRANSFERS}


def conversion(wide: bool, digital_gain_db: float = 0) -> tuple[np.ndarray, np.ndarray]:
    """查表換算：索引是 int16 樣本的位元（以 uint16 看），得到 (送出的值, 是否因數位增益超出滿刻度)。

    錄製是 12 位元（滿刻度 2048）；wide 時送 SC16_Q11，否則送 SC8_Q7（滿刻度 128），少掉最低 4 個位元。
    """
    values = np.arange(1 << 16, dtype=np.uint16).view(np.int16).astype(np.float64) * 10 ** (digital_gain_db / 20)
    full, kind = (2048, np.int16) if wide else (128, np.int8)
    table = np.clip(np.rint(values * full / 2048), -full, full - 1).astype(kind)
    return table, np.abs(values) > 2048


@dataclass
class ReadStats:
    over: int = 0          # 抽樣檢查 checked 個樣本，其中因數位增益削波的
    checked: int = 0
    waits: int = 0         # 要送的時候還沒讀好的次數

    @property
    def over_pct(self) -> float:
        return self.over / max(self.checked, 1) * 100


class Reader:
    """預先讀檔並換算的執行緒；逐塊取出 ``(樣本, 其中有效的樣本數)``，最後一塊補零到整個 USB 緩衝。

    取出的陣列在取下一塊之後就會被覆寫。用 ``with`` 確保結束時停下執行緒並關檔。
    """

    def __init__(self, path: Path, spans: list[tuple[int, int]], repeats: int, rate: int, wide: bool, digital_gain_db: float = 0,
                 stats: ReadStats | None = None):
        self.stats = stats or ReadStats()
        self._path, self._spans, self._repeats = Path(path), spans, repeats
        self._table, self._over = conversion(wide, digital_gain_db)
        self.buffer_size = stream_options(rate)["buffer_size"]
        self.chunk = max(1, round(rate * CHUNK_S / self.buffer_size)) * self.buffer_size
        self._free: queue.Queue = queue.Queue()
        self._full: queue.Queue = queue.Queue()
        self._ready = threading.Event()       # 佇列滿了，或已經讀完
        self._closed = False
        self._depth, self._made = max(4, round(QUEUE_S * rate / self.chunk)), 0
        self._thread = threading.Thread(target=self._run, name="transmit-reader", daemon=True)

    def __enter__(self) -> "Reader":
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._closed = True
        self._free.put(None)
        self._thread.join(READ_TIMEOUT_S)

    def wait_ready(self, should_stop) -> None:
        """等到預先讀好的量足夠，才開始發射。"""
        while not self._ready.wait(0.05) and not should_stop():
            pass

    def __iter__(self):
        while True:
            try:
                item = self._full.get_nowait()
            except queue.Empty:
                self.stats.waits += 1
                try:
                    item = self._full.get(timeout=READ_TIMEOUT_S)
                except queue.Empty:
                    raise RuntimeError(f"讀取錄製檔逾時（{READ_TIMEOUT_S} 秒沒有資料）") from None
            if isinstance(item, Exception):
                raise RuntimeError(f"讀取錄製檔失敗：{item}") from item
            if item is None:
                return
            data, padded, count = item
            yield data[:padded], count
            self._free.put(data)

    def _take(self) -> np.ndarray | None:
        if self._made < self._depth:
            self._made += 1
            return np.empty((self.chunk, 2), self._table.dtype)
        self._ready.set()
        return self._free.get()

    def _run(self) -> None:
        try:
            with open(self._path, "rb", buffering=0) as file:
                self._read(file)
            self._full.put(None)
        except Exception as exc:       # 交給發射的執行緒回報，並由它關掉 TX
            self._full.put(exc)
        self._ready.set()

    def _read(self, file) -> None:
        raw = np.empty((self.chunk, 2), np.int16)
        filled = 0
        for _ in range(self._repeats) if self._repeats else itertools.count():
            for start, length in self._spans:
                position, left = start, length
                while left:
                    count = min(left, self.chunk - filled)
                    self._fill(file, raw[filled:filled + count], position)
                    position, left, filled = position + count, left - count, filled + count
                    if filled == self.chunk:
                        if not self._convert(raw, filled):
                            return
                        filled = 0
                    elif self._closed:
                        return
        if filled:
            padded = -(-filled // self.buffer_size) * self.buffer_size
            raw[filled:padded] = 0
            self._convert(raw[:padded], filled)

    @staticmethod
    def _fill(file, target: np.ndarray, position: int) -> None:
        view, offset = memoryview(target).cast("B"), position * SAMPLE_BYTES
        while view:
            got = os.preadv(file.fileno(), [view], offset)
            if not got:
                raise EOFError("檔案提早結束")
            view, offset = view[got:], offset + got

    def _convert(self, raw: np.ndarray, count: int) -> bool:
        """換算一塊並放進佇列；已經要結束時回傳 False。"""
        data = self._take()
        if data is None or self._closed:
            return False
        codes = raw.view(np.uint16)
        np.take(self._table, codes, out=data[:len(raw)], mode="wrap")
        part = codes[:count:CLIP_STRIDE]
        self.stats.over += int(np.count_nonzero(self._over[part].any(axis=1)))
        self.stats.checked += len(part)
        self._full.put((data, len(raw), count))
        return True


class Playout:
    """從送出的量估計已經播到哪裡、有沒有斷料。

    libbladeRF 不回報 TX 斷料（underrun），所以用主機的時間推估：佇列裡的樣本以取樣率消耗，再次送出之前就播完即是斷料。
    ``capacity`` 是 USB 佇列的樣本數；``sync_tx`` 返回時佇列不會超過它。
    """

    def __init__(self, rate: int, capacity: int, clock=time.perf_counter):
        self._rate, self._capacity, self._clock = rate, capacity, clock
        self._level = 0.0
        self._at: float | None = None
        self.sent = 0
        self.underruns = 0
        self.missing_s = 0.0

    def add(self, count: int) -> None:
        """剛送出 count 個樣本。"""
        now = self._clock()
        if self._at is not None:
            level = self._level - (now - self._at) * self._rate
            if level < 0:
                self.underruns += 1
                self.missing_s -= level / self._rate
            self._level = max(0.0, level)
        self._at = now
        self._level = min(self._level + count, self._capacity)
        self.sent += count

    def pause(self) -> None:
        """TX 關掉、換頻率：佇列已播完，之後的間隔不算斷料。"""
        self._at, self._level = None, 0.0

    @property
    def played(self) -> int:
        """最近一次送出時已經播出的樣本數。"""
        return max(0, self.sent - math.ceil(self._level))
