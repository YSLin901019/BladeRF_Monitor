"""檔案來源：重播錄下的 IQ，或直接讀已算好的時頻圖。

檔案只能放在專案的 data/yolo/iq/（IQ）與 data/yolo/spectrogram/（時頻圖），前端只能從清單挑選。
可放同名 .json 描述檔（例如 ``cap.sc16`` + ``cap.json``）：
  IQ：{"sample_rate_hz": 61.44e6, "bandwidth_hz": 50e6, "center_freq_mhz": 2425}
  時頻圖：再加 {"fft_size": 384, "overlap": 0.3, "window": "kaiser"}

IQ 格式：.npy（complex）、.cf32/.cfile/.fc32（complex64）、.sc16（int16 I/Q，÷2048，
bladeRF SC16_Q11）、.cs8（int8 I/Q，÷128）。
時頻圖：.npy，2D (時間, 頻率) 或 3D (張數, 時間, 頻率)，單位 dB。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from .. import rf_profile as rp
from ..frames import KIND_IQ, KIND_SPECTROGRAM, Frame
from .base import FrameSource, SourceError

IQ_EXTS = {".npy", ".cf32", ".cfile", ".fc32", ".sc16", ".cs8"}
SPEC_EXTS = {".npy"}
MAX_FILE_BYTES = 2 * 1024 ** 3


def list_files(root: Path, exts: set[str]) -> list[dict]:
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.iterdir()):
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in exts:
            out.append({"name": p.name, "size": p.stat().st_size})
    return out


def resolve_in(root: Path, name: str) -> Path:
    """只接受 root 底下的單一檔名（不得含路徑、不得是 symlink）。"""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise SourceError("檔名不合法")
    path = (root / name)
    if path.is_symlink() or not path.is_file():
        raise SourceError(f"找不到檔案：{name}")
    if path.resolve().parent != root.resolve():
        raise SourceError("檔名不合法")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise SourceError("檔案太大（上限 2 GiB）")
    return path


def _sidecar(path: Path) -> dict:
    meta = path.with_suffix(".json")
    if not meta.is_file():
        return {}
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_iq(path: Path) -> np.ndarray:
    ext = path.suffix.lower()
    if ext == ".npy":
        arr = np.load(path, mmap_mode="r", allow_pickle=False)
        if not np.iscomplexobj(arr):
            raise SourceError(".npy 必須是複數 IQ 陣列")
        return np.asarray(arr).reshape(-1).astype(np.complex64, copy=False)
    if ext in (".cf32", ".cfile", ".fc32"):
        return np.fromfile(path, dtype=np.complex64)
    if ext == ".sc16":
        raw = np.fromfile(path, dtype=np.int16)
        raw = raw[: raw.size // 2 * 2]
        return (raw.astype(np.float32) * np.float32(rp.IQ_SCALE)).view(np.complex64)
    if ext == ".cs8":
        raw = np.fromfile(path, dtype=np.int8)
        raw = raw[: raw.size // 2 * 2]
        return (raw.astype(np.float32) / np.float32(128.0)).view(np.complex64)
    raise SourceError(f"不支援的 IQ 格式：{ext}")


class _Throttle:
    def __init__(self, period: float, enabled: bool):
        self.period, self.enabled, self.due = period, enabled, time.perf_counter()

    def wait(self) -> float:
        start = time.perf_counter()
        if not self.enabled:
            return 0.0
        self.due = max(self.due, start) + self.period
        delay = self.due - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        return time.perf_counter() - start


class IqFileSource(FrameSource):
    name = "iq_file"
    label = "IQ 檔案重播（data/yolo/iq/）"
    provides = KIND_IQ

    def __init__(self, settings: dict, root: Path):
        super().__init__(settings)
        self._root = root
        self._file = settings["source"]["file"]
        self._realtime = bool(settings["source"]["realtime"])
        self._iq = None
        self._pos = 0
        self._meta: dict = {}

    def open(self) -> None:
        if not self._file:
            raise SourceError("請先在 data/yolo/iq/ 放入 IQ 檔並選擇")
        path = resolve_in(self._root, self._file)
        self._meta = _sidecar(path)
        self._fs = float(self._meta.get("sample_rate_hz", rp.SAMPLE_RATE_HZ))
        self._bw = float(self._meta.get("bandwidth_hz", min(rp.BANDWIDTH_HZ, self._fs)))
        self._fc = float(self._meta.get("center_freq_mhz", 0.0)) * 1e6
        self._n = rp.calc_num_samples(self._fs, self._settings["rf"]["capture_ms"] / 1e3)
        self._iq = load_iq(path)
        if self._iq.size < self._n:
            raise SourceError(f"檔案只有 {self._iq.size} 點，少於一次擷取的 {self._n} 點")
        self._throttle = _Throttle(self._n / self._fs, self._realtime)
        self._pos = 0

    def close(self) -> None:
        self._iq = None

    def read(self) -> Frame:
        t_start = time.perf_counter()
        timings = {"src.wait": self._throttle.wait()}
        if self._pos + self._n > self._iq.size:
            self._pos = 0
        t0 = time.perf_counter()
        iq = np.array(self._iq[self._pos:self._pos + self._n], dtype=np.complex64, copy=True)
        timings["src.copy"] = time.perf_counter() - t0
        self._pos += self._n
        return Frame(seq=self._next_seq(), source=self.name, center_freq_hz=self._fc,
                     sample_rate_hz=self._fs, bandwidth_hz=self._bw, captured_at=time.time(),
                     capture_started=t_start, iq=iq, timings=timings,
                     info={"file_offset": self._pos - self._n})

    def describe(self) -> dict:
        info = super().describe()
        info.update({"file": self._file, "meta": self._meta,
                     "total_samples": int(self._iq.size) if self._iq is not None else 0})
        return info


class SpectrogramFileSource(FrameSource):
    """直接提供 dB 時頻圖的來源。"""

    name = "spectrogram_file"
    label = "時頻圖檔案（來源直接提供時頻圖，data/yolo/spectrogram/）"
    provides = KIND_SPECTROGRAM

    def __init__(self, settings: dict, root: Path):
        super().__init__(settings)
        self._root = root
        self._file = settings["source"]["file"]
        self._realtime = bool(settings["source"]["realtime"])
        self._stack = None
        self._meta: dict = {}

    def open(self) -> None:
        if not self._file:
            raise SourceError("請先在 data/yolo/spectrogram/ 放入 .npy 時頻圖並選擇")
        path = resolve_in(self._root, self._file)
        arr = np.load(path, allow_pickle=False)
        if arr.ndim == 2:
            arr = arr[None]
        if arr.ndim != 3 or np.iscomplexobj(arr) or min(arr.shape[1:]) < 4:
            raise SourceError("時頻圖 .npy 必須是 (時間, 頻率) 或 (張數, 時間, 頻率) 的實數 dB 陣列")
        self._stack = arr.astype(np.float32, copy=False)
        self._meta = _sidecar(path)
        self._fs = float(self._meta.get("sample_rate_hz", rp.SAMPLE_RATE_HZ))
        self._bw = float(self._meta.get("bandwidth_hz", rp.BANDWIDTH_HZ))
        self._fc = float(self._meta.get("center_freq_mhz", 0.0)) * 1e6
        self._throttle = _Throttle(rp.CAPTURE_DURATION_S, self._realtime)

    def close(self) -> None:
        self._stack = None

    def read(self) -> Frame:
        t_start = time.perf_counter()
        timings = {"src.wait": self._throttle.wait()}
        seq = self._next_seq()
        spec = self._stack[(seq - 1) % len(self._stack)]
        params = {k: self._meta[k] for k in ("fft_size", "overlap", "window", "kaiser_beta")
                  if k in self._meta}
        return Frame(seq=seq, source=self.name, center_freq_hz=self._fc, sample_rate_hz=self._fs,
                     bandwidth_hz=self._bw, captured_at=time.time(), capture_started=t_start,
                     spectrogram_db=spec, spectrogram_params=params or None, timings=timings)

    def describe(self) -> dict:
        info = super().describe()
        info.update({"file": self._file, "meta": self._meta,
                     "count": int(len(self._stack)) if self._stack is not None else 0,
                     "shape": list(self._stack.shape[1:]) if self._stack is not None else None})
        return info
