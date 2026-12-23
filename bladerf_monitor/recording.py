"""錄下的原始 IQ：檔案格式、寫檔與清單（不碰硬體）。

一筆錄製是一個資料夾：``iq.sc16`` 是 int16 交錯的 I/Q（12 位元，滿刻度 2048），``meta.json`` 是說明。
檔案內依序放各「段落」：同一個中心頻率、樣本連續不中斷的一段。輪詢每停留一次是一段；固定頻段整筆是一段，
途中掉樣本時從那裡分成兩段，所以回放時不會跨過不連續的地方。
"""

from __future__ import annotations

import json
import logging
import math
import queue
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import numpy as np

logger = logging.getLogger("bladerf_monitor.recording")

RATE_HZ = 76_800_000          # 解碼影像的取樣率；IQ 與偵測器的輸入相同。「IQ 錄製」可以用其他取樣率，記在 rate_hz
SAMPLE_BYTES = 4
FULL_SCALE = 2048.0
CLIP_LEVEL = 2047
CHUNK_SAMPLES = 1 << 20       # 一次讀寫 4 MiB，約 13.7 ms
MAX_CHUNKS = 256              # 磁碟來不及時最多先放 1 GiB 在記憶體
RESERVE_BYTES = 2 << 30       # 錄完至少還要留下的空間
MAX_DURATION_S = 120
MAX_IQ_DURATION_S = 3600      # 「IQ 錄製」：取樣率低時可以錄很久，實際長度由磁碟空間決定
LEVEL_STRIDE = 64             # 每幾個樣本取一個來算強度與削波

ID = re.compile(r"^[0-9a-f]{12}$")


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def distance(value) -> float | None:
    """距離欄位：空白是 None。

    Raises:
        ValueError: 不是 0 到 100000 的數字。
    """
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1e5:
        raise ValueError("距離需為 0 到 100000 公尺")
    return float(value)


class Writer:
    """把收到的 IQ 寫成一筆錄製。``take``、``put`` 由收資料的執行緒呼叫，寫檔在另一個執行緒。"""

    def __init__(self, store: "RecordingStore", meta: dict, chunk: int = CHUNK_SAMPLES):
        self._store = store
        self.meta = {"id": uuid.uuid4().hex[:12], "created": time.time(), "rate_hz": RATE_HZ, **meta}
        self.folder = store.folder / self.meta["id"]
        self.folder.mkdir(parents=True)
        self._file = open(self.folder / "iq.sc16", "wb", buffering=0)
        self._chunk = chunk
        self._made = 0
        self._free: queue.Queue = queue.Queue()
        self._full: queue.Queue = queue.Queue()
        self._error: Exception | None = None
        self.segments: list[dict] = []
        self.samples = 0
        self.gaps = 0
        self.lost_samples = 0
        self.waits = 0               # 記憶體用完、等磁碟的次數
        self._expected: int | None = None
        self._levels: list[list] = []   # 每段的 [平方和, 削波數, 個數]
        self._thread = threading.Thread(target=self._run, name="recording", daemon=True)
        self._thread.start()

    def begin(self, **about) -> None:
        """之後收到的樣本是新的一段（換頻之後）。"""
        self._about = about
        self._expected = None

    def take(self) -> np.ndarray:
        """拿一塊 (n, 2) int16 緩衝區來收資料。"""
        try:
            return self._free.get_nowait()
        except queue.Empty:
            pass
        if self._made < MAX_CHUNKS:
            self._made += 1
            return np.zeros((self._chunk, 2), np.int16)
        self.waits += 1
        return self._free.get()

    def put(self, buffer: np.ndarray, count: int, timestamp: int) -> None:
        """交出 ``take()`` 拿到的緩衝區；timestamp 是第一個樣本的硬體時戳，用來判斷有沒有掉樣本。"""
        if self._error is not None:
            raise RuntimeError(f"寫入錄製檔失敗：{self._error}") from self._error
        if count <= 0:
            self._free.put(buffer)
            return
        if self._expected is None or timestamp != self._expected:
            if self._expected is not None:
                self.gaps += 1
                self.lost_samples += max(0, timestamp - self._expected)
            self.segments.append({"offset": self.samples, "samples": 0, "timestamp": timestamp,
                                  "t": time.time() - count / self.meta["rate_hz"], **self._about})
            self._levels.append([0.0, 0, 0])
        self.segments[-1]["samples"] += count
        self.samples += count
        self._expected = timestamp + count
        self._full.put((buffer, count, self._levels[-1]))

    def _run(self) -> None:
        while True:
            item = self._full.get()
            if item is None:
                return
            buffer, count, level = item
            try:
                if self._error is None:
                    data = memoryview(buffer[:count]).cast("B")
                    while data:
                        data = data[self._file.write(data):]
                    part = buffer[:count:LEVEL_STRIDE].astype(np.int32)
                    level[0] += float(np.sum(part * part))
                    level[1] += int(np.count_nonzero(np.abs(part).max(axis=1) >= CLIP_LEVEL))
                    level[2] += len(part)
            except Exception as exc:
                logger.exception("writing a recording failed")
                self._error = exc
            self._free.put(buffer)

    def finish(self, **more) -> dict | None:
        """寫完剩下的資料並存檔，回傳說明；沒收到任何樣本時不留下檔案，回傳 None。

        Raises:
            RuntimeError: 磁碟寫入失敗；不完整的檔案會刪掉。
        """
        self._full.put(None)
        self._thread.join()
        self._file.close()
        if self._error is not None or not self.samples:
            shutil.rmtree(self.folder, ignore_errors=True)
            if self._error is not None:
                raise RuntimeError(f"寫入錄製檔失敗：{self._error}") from self._error
            return None
        for segment, (power, clipped, count) in zip(self.segments, self._levels):
            segment["rms_dbfs"] = 10 * math.log10(power / max(count, 1) / FULL_SCALE ** 2 + 1e-20)
            segment["clip_pct"] = clipped / max(count, 1) * 100
        self.meta.update(segments=self.segments, samples=self.samples, gaps=self.gaps, lost_samples=self.lost_samples,
                         **more)
        self._store.write_meta(self.meta)
        return self.meta


class RecordingStore:
    """``data/recordings`` 底下的所有錄製。"""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    def check_space(self, samples: int) -> None:
        """Raises: ValueError: 剩下的空間不夠。"""
        self.folder.mkdir(parents=True, exist_ok=True)
        need, free = samples * SAMPLE_BYTES, shutil.disk_usage(self.folder).free
        if need + RESERVE_BYTES > free:
            raise ValueError(f"磁碟空間不足：這次需要 {need / 1e9:.1f} GB（另保留 {RESERVE_BYTES / 1e9:.0f} GB），"
                             f"只剩 {free / 1e9:.1f} GB")

    def write_meta(self, meta: dict) -> None:
        path = self.folder / meta["id"] / "meta.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(meta, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temp.replace(path)

    def path(self, key: str) -> Path:
        """IQ 檔的位置。"""
        self.get(key)
        return self.folder / key / "iq.sc16"

    def get(self, key) -> dict:
        """一筆錄製的說明。

        Raises:
            ValueError: 沒有這一筆。
        """
        if not isinstance(key, str) or not ID.match(key):
            raise ValueError("錄製檔的編號格式錯誤")
        try:
            return json.loads((self.folder / key / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("找不到這筆錄製檔") from exc

    def list(self) -> list[dict]:
        """所有錄製的摘要，新的在前；段落很多時不整份送給瀏覽器。"""
        out = []
        for path in self.folder.glob("*/meta.json"):
            try:
                out.append(summary(self.get(path.parent.name)))
            except (ValueError, KeyError):
                logger.warning("cannot read %s", path)
        return sorted(out, key=lambda m: -m["created"])

    def usage(self) -> dict:
        self.folder.mkdir(parents=True, exist_ok=True)
        used = sum(p.stat().st_size for p in self.folder.glob("*/iq.sc16"))
        disk = shutil.disk_usage(self.folder)
        return {"used_bytes": used, "free_bytes": disk.free, "total_bytes": disk.total, "reserve_bytes": RESERVE_BYTES,
                "folder": str(self.folder.resolve())}

    def update(self, key: str, body: dict) -> dict:
        """改名稱、備註、機種與距離。"""
        with self._lock:
            meta = self.get(key)
            if "name" in body:
                name = _text(body["name"], 80)
                if not name:
                    raise ValueError("名稱不可空白")
                meta["name"] = name
            if "note" in body:
                meta["note"] = _text(body["note"], 300)
            if "model" in body:
                meta["model"] = _text(body["model"], 80)
            if "distance_m" in body:
                meta["distance_m"] = distance(body["distance_m"])
            self.write_meta(meta)
        return summary(meta)

    def delete(self, key: str) -> None:
        self.get(key)
        shutil.rmtree(self.folder / key)


def summary(meta: dict) -> dict:
    """清單用的摘要：各中心頻率合併成一列。"""
    centres: dict[tuple, dict] = {}
    for segment in meta["segments"]:
        row = centres.setdefault((segment["centre_mhz"], segment["gain_db"]), {
            "centre_mhz": segment["centre_mhz"], "gain_db": segment["gain_db"], "segments": 0, "samples": 0,
            "power": 0.0, "clip_pct": 0.0})
        row["segments"] += 1
        row["samples"] += segment["samples"]
        row["power"] += segment["samples"] * 10 ** (segment["rms_dbfs"] / 10)
        row["clip_pct"] = max(row["clip_pct"], segment["clip_pct"])
    for row in centres.values():
        row["rms_dbfs"] = 10 * math.log10(row.pop("power") / row["samples"] + 1e-20)
    return {**{k: v for k, v in meta.items() if k != "segments"}, "segment_count": len(meta["segments"]),
            "centres": list(centres.values()), "bytes": meta["samples"] * SAMPLE_BYTES,
            "duration_s": meta["samples"] / meta["rate_hz"]}
