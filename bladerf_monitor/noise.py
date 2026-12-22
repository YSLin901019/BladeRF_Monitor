"""把背景雜訊疊加到錄下的 IQ，讓同一筆錄製在不同的 SNR 下測試（純運算，不碰硬體）。

兩種做法，讓所有訊號的 SNR 都降低 drop dB：

- ``distance``：模擬距離變遠。訊號衰減 drop dB，再補上雜訊，讓雜訊底和原本一樣。12 位元滿刻度與 FPGA 的固定縮放
  面對的強度，都和真的拉遠時相同。
- ``add``：訊號不變，雜訊底提高。總強度會變大，drop 很大時接收鏈的固定縮放會先飽和，等於干擾變強的情況。

雜訊有兩種來源：依這筆錄製本身雜訊底的頻譜形狀產生的高斯雜訊，或另一筆背景錄製（調整到需要的強度後疊加）。
高斯雜訊以 (seed, 區塊編號) 產生，與怎麼分塊處理無關，同一組設定每次結果都相同。
"""

from __future__ import annotations

import math

import numpy as np

from .recording import RATE_HZ, RecordingStore

BINS = 512                    # 雜訊底的頻率格數，每格 150 kHz
BIN_HZ = RATE_HZ / BINS
_AVERAGE = 16                 # 每個取樣點平均幾個 FFT
_PROBES = 400                 # 每個中心頻率最多取幾個時間點
_QUANTILE = 0.2               # 取較安靜的時間點：有封包的時間不能算進雜訊底
_ROW = 4096                   # 高斯雜訊一次合成的長度
_BLOCK = 16 * _ROW            # 一個亂數種子負責的樣本數
_FULL = 2047
# 取整到整數多出來的雜訊，分到每一格（I、Q 各 1/12）
_ROUNDING = 2 / 12 / BINS
MODES = ("distance", "add")
MAX_DROP_DB = 60.0


def _gamma_quantile_bias() -> float:
    """_AVERAGE 個指數分布的平均，其 _QUANTILE 分位數與期望值的比。"""
    draws = np.random.default_rng(1).standard_gamma(_AVERAGE, 200_000) / _AVERAGE
    return float(np.quantile(draws, _QUANTILE))


_BIAS = _gamma_quantile_bias()
_WINDOW = np.hanning(BINS + 1)[:-1].astype(np.float32)
_WINDOW_POWER = float(np.sum(np.square(_WINDOW))) * BINS


def power_bins(iq: np.ndarray) -> np.ndarray:
    """(n, 2) → 每格的平均功率（LSB²，FFT 順序）；全部加起來是整段的平均功率。"""
    rows = len(iq) // BINS
    line = iq[:rows * BINS].astype(np.float32).reshape(-1).view(np.complex64).reshape(rows, BINS)
    spectrum = np.fft.fft(line * _WINDOW, axis=1)
    return np.mean(spectrum.real ** 2 + spectrum.imag ** 2, axis=0) / _WINDOW_POWER


def _smooth(power: np.ndarray, width: int = 9) -> np.ndarray:
    """沿頻率取中位數，去掉直流與固定的雜散。"""
    line = np.fft.fftshift(power)
    padded = np.pad(line, width // 2, mode="edge")
    return np.fft.ifftshift(np.median(np.lib.stride_tricks.sliding_window_view(padded, width), axis=1))


def floors(store: RecordingStore, meta: dict) -> dict[tuple[float, int], np.ndarray]:
    """每種 (中心頻率, 增益) 的雜訊底：``BINS`` 格的功率。"""
    data = np.memmap(store.path(meta["id"]), np.int16, "r").reshape(-1, 2)
    groups: dict[tuple, list[dict]] = {}
    for segment in meta["segments"]:
        groups.setdefault((segment["centre_mhz"], segment["gain_db"]), []).append(segment)
    out = {}
    need = _AVERAGE * BINS
    for key, segments in groups.items():
        usable = [s for s in segments if s["samples"] >= need]
        total = sum(s["samples"] - need + 1 for s in usable)
        if not total:
            raise ValueError("錄製檔太短，無法估計雜訊底")
        wanted = np.unique(np.linspace(0, total - 1, min(_PROBES, max(1, total // need))).astype(np.int64))
        rows = []
        for segment in usable:
            size = segment["samples"] - need + 1
            for at in wanted[(wanted >= 0) & (wanted < size)]:
                rows.append(power_bins(data[segment["offset"] + at:segment["offset"] + at + need]))
            wanted = wanted - size
        out[key] = _smooth(np.quantile(np.array(rows), _QUANTILE, axis=0) / _BIAS)
    return out


def band_power(bins: np.ndarray, offset_hz: float, width_hz: float) -> float:
    """以 offset_hz（相對中心頻率）為中心、寬 width_hz 的功率總和。"""
    freqs = np.fft.fftfreq(BINS, 1 / RATE_HZ)
    return float(bins[np.abs(freqs - offset_hz) <= width_hz / 2].sum())


def gaussian(density: np.ndarray, first: int, count: int, seed: int) -> np.ndarray:
    """第 first 個樣本起的 (count, 2) float32 高斯雜訊，每格功率是 density。"""
    freqs = np.arange(_ROW) * BINS // _ROW       # 頻率內插不必要：濾波器的形狀在 150 kHz 內幾乎不變
    shape = (np.sqrt(np.maximum(density, 0)[freqs] * BINS / _ROW / 2) * _ROW).astype(np.float32)
    out = np.empty((count, 2), np.float32)
    at = 0
    while at < count:
        number, inside = divmod(first + at, _BLOCK)
        rng = np.random.Generator(np.random.SFC64((seed, number)))
        rows = rng.standard_normal((_BLOCK // _ROW, 2 * _ROW), np.float32).view(np.complex64) * shape
        block = np.fft.ifft(rows, axis=1).astype(np.complex64, copy=False).reshape(-1).view(np.float32).reshape(-1, 2)
        size = min(count - at, _BLOCK - inside)
        out[at:at + size] = block[inside:inside + size]
        at += size
    return out


def plan(store: RecordingStore, meta: dict, recipe: dict, floor: dict | None = None) -> dict:
    """把設定換成每種 (中心頻率, 增益) 要用的係數；結果可以 pickle 給各個工作程序。

    Raises:
        ValueError: 背景錄製沒有相同的中心頻率。
    """
    floor = floor if floor is not None else floors(store, meta)
    gain = 10 ** (recipe["drop_db"] / 10)
    scale = 1 / math.sqrt(gain) if recipe["mode"] == "distance" else 1.0
    extra = 1 - scale * scale if recipe["mode"] == "distance" else gain - 1
    out = {"scale": scale, "seed": recipe["seed"], "groups": {}, "background": None}
    background, theirs = None, {}
    if recipe["background"]:
        background = store.get(recipe["background"])
        theirs = floors(store, background)
        out["background"] = str(store.path(recipe["background"]))
    for key, bins in floor.items():
        # 縮小之後取整的雜訊也占一份，補的雜訊要扣掉；raw 本身取整的雜訊已經在 bins 內
        needed = np.maximum(bins * extra - _ROUNDING, 0) if recipe["drop_db"] else bins * 0
        entry = {"density": needed.astype(np.float32), "level": None, "sources": None}
        if background is not None:
            same = [(c, g) for c, g in theirs if c == key[0]]
            if not same:
                raise ValueError(f"背景錄製「{background['name']}」沒有 {key[0]:g} MHz 的資料")
            mine = min(same, key=lambda k: abs(k[1] - key[1]))      # 同中心頻率有多種增益時取最接近的
            inside = np.abs(np.fft.fftfreq(BINS, 1 / RATE_HZ)) <= 20e6
            entry["level"] = float(math.sqrt(needed[inside].sum() / max(theirs[mine][inside].sum(), 1e-9)))
            entry["sources"] = [(s["offset"], s["samples"]) for s in background["segments"]
                                if (s["centre_mhz"], s["gain_db"]) == mine]
        out["groups"][key] = entry
    return out


def _background(path: str, sources: list, first: int, count: int, seed: int) -> np.ndarray:
    """背景錄製接成一圈，從 seed 決定的位置開始取。"""
    data = np.memmap(path, np.int16, "r").reshape(-1, 2)
    total = sum(size for _, size in sources)
    at = (first + int(np.random.default_rng((seed, 7)).integers(total))) % total
    out = np.empty((count, 2), np.float32)
    done = 0
    while done < count:
        place = at
        for offset, size in sources:
            if place < size:
                break
            place -= size
        part = min(count - done, size - place)
        out[done:done + part] = data[offset + place:offset + place + part]
        done += part
        at = (at + part) % total
    return out


def apply(raw: np.ndarray, first: int, group: tuple, settings: dict) -> tuple[np.ndarray, int]:
    """套用到 raw（整個檔案的第 first 個樣本起）。回傳 (int16 的 IQ, 超出 12 位元被截掉的樣本數)。"""
    entry = settings["groups"][group]
    if entry["level"] is None:
        out = gaussian(entry["density"], first, len(raw), settings["seed"])
    else:
        out = _background(settings["background"], entry["sources"], first, len(raw), settings["seed"])
        out *= np.float32(entry["level"])
    out += raw.astype(np.float32) * np.float32(settings["scale"])
    np.rint(out, out=out)
    over = (out > _FULL) | (out < -_FULL - 1)
    clipped = int(np.count_nonzero(over[:, 0] | over[:, 1]))
    np.clip(out, -_FULL - 1, _FULL, out=out)
    return out.astype(np.int16), clipped
