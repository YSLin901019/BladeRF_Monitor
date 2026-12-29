"""iWaveRx v1.4.0 影像三種偵測器的軟體版：錄下的 IQ → DJI、DSSS、OFDM 的封包（純運算，不碰硬體）。

演算法與 iWave_bladeRF2_rx_FPGA v1.4.0 的整數模型（``fpga/model/*_model.py``，與 RTL 逐位元核對過）相同，
改寫成可以分塊平行的版本。輸入是 76.8 MS/s、12 位元的 IQ，也就是 FPGA 偵測器自己的輸入；
輸出的 8 位元視窗交給 libbladeRF 的主機解碼器，和即時解碼是同一段程式。

沒有模擬的部分（都只在訊號很多時才有差別）：FPGA 的 ZC 確認排隊、各接收器共用一條輸出造成的溢位、主機來不及解。

分塊：每塊從 ``ALIGN`` 的倍數開始，NCO 相位、降取樣與 DSSS 的符號位置就都和整段一起算時相同。
每塊前後多讀一段，只回報落在自己範圍內的候選；跨塊才知道的規則（忙碌中略過）由 ``Sequencer`` 依序套用。
"""

from __future__ import annotations

import functools
import math
import zlib
from dataclasses import dataclass, field

import numpy as np

RATE_HZ = 76_800_000      # 輸入
NARROW_HZ = 15_360_000    # DJI 與 DSSS
WIDE_HZ = 25_600_000      # OFDM
FULL_SCALE = 2048
PHASE_MOD = 3072
ALIGN = PHASE_MOD * 5     # 輸入樣本；= 3072 個 DJI/DSSS 樣本 = 5120 個 OFDM 樣本 = 200 個 DSSS 符號
MARGIN_BEFORE = 2 * ALIGN
MARGIN_AFTER = 22 * ALIGN  # 最長的 DSSS frame 約 4.2 ms
_CHUNK = PHASE_MOD * 5 * 2  # 降頻一次算多少樣本；要能留在 L2 快取

# iwave_rx_decode_config_init() 的預設縮放；OFDM 在較早的 libbladeRF 是 12，5 GHz 的弱訊號幾乎偵測不到，Monitor 一律用 10
DJI_SHIFT = {True: 10, False: 9}   # 2.4 GHz、5.8 GHz
WIFI_SHIFT = 12                    # DSSS；libbladeRF v1.5.0 以前是 15，遠處的 RID 縮到不足 1 LSB，Monitor 一律用 12
OFDM_SHIFT = 10
SHIFTS = range(8, 16)              # wifi_shift、ofdm_shift 可以設的範圍（iWaveRx.h）

# DJI
_SYM = 1024
_SEARCH_STEP, _SEARCH_THR, _GROUP_GAP = 8, 64, 16
_SEARCH_MIN = 4672
_LAGS = np.arange(-1, 2)
_ZC_JITTER = np.array([int(v) for v in (
    "0123300303013113011220030332311300101301013021030011103203021231"
    "0201312100121312033102230110123300231132022233000230233300231010"
    "0032333101213032012133110022333303001133012230120133313002102330"
    "0331033100013102020212020121201203102220013312030113230303000110")])
_ZC_POS = 4 * np.arange(256) + _ZC_JITTER
_ZC147_OFFSET = 2 * (_SYM + 72)
DJI_PRE, DJI_WINDOW = 256, 10752
_DJI_HOLDOFF = 11000

# DSSS
_BARKER = np.array([1, -1, 1, 1, -1, 1, 1, 1, -1, -1, -1])
_TEMPLATE = _BARKER[[(k * 11 * 25) // 384 for k in range(16)]]
_PHASES = 15
_SFD = [(0xF3A0 >> i) & 1 for i in range(16)]
_MAX_PSDU = 512
_ORIGIN, _K_FIRST = -22, 2
_SIGNATURES = (bytes.fromhex("fa0bbc"), bytes.fromhex("506f9a13"))   # ASTM beacon IE、Wi-Fi NAN

# OFDM
_LAG, _WINLEN = 20, 60
_PMIN = 500
_RUN_MIN, _RUN_MAX = 80, 220
_OFDM_PRE, OFDM_WINDOW = 80, 15360


def check_shifts(settings: dict) -> dict:
    """settings 的 wifi_shift 與 ofdm_shift，沒有的用預設值。

    Raises:
        ValueError: 不是 8 到 15 的整數；訊息可直接顯示給使用者。
    """
    out = {}
    for key, name, default in (("wifi_shift", "DSSS", WIFI_SHIFT), ("ofdm_shift", "OFDM", OFDM_SHIFT)):
        value = settings.get(key, default)
        if isinstance(value, bool) or value not in SHIFTS:
            raise ValueError(f"{name} 縮放需為 {SHIFTS[0]} 到 {SHIFTS[-1]} 的整數")
        out[key] = int(value)
    return out


@dataclass(frozen=True)
class Receiver:
    """一個接收器：DJI 通道，或 Wi-Fi 頻道的 DSSS、OFDM（共用同一個混頻器）。"""
    kind: str                # "dji" 或 "wifi"
    channel: int             # DJI 是頻段設定內的第幾個，Wi-Fi 是頻道編號
    mhz: float
    centre_mhz: float
    dsss: bool = False
    ofdm: bool = False
    ofdm_shift: int = OFDM_SHIFT     # 每減 1，OFDM 偵測器的輸入加倍（v1.4.0 可設 8 到 15）
    wifi_shift: int = WIFI_SHIFT     # DSSS 接收器的縮放，意義相同

    @property
    def step(self) -> int:
        """NCO 的相位步進。

        Raises:
            ValueError: 頻差不是 25 kHz 的倍數。
        """
        steps = (self.mhz - self.centre_mhz) * 1e6 * PHASE_MOD / RATE_HZ
        if abs(steps - round(steps)) > 1e-6:
            raise ValueError(f"{self.mhz} MHz 與中心 {self.centre_mhz} MHz 的差不是 25 kHz 的倍數")
        return int(round(steps)) % PHASE_MOD


@dataclass
class Candidate:
    """一個還沒套用跨塊規則的偵測結果。``start`` 與 ``end`` 的單位是該接收器自己的樣本（DSSS 是符號）。"""
    phy: str                 # dji、dsss、ofdm
    channel: int
    order: tuple             # 同一個接收器內的處理順序
    start: int
    end: int                 # 這之前的下一個候選要略過
    time_s: float            # 段落開始後的秒數
    window: np.ndarray | None = None   # (n, 2) int8，給主機解碼器
    psdu: bytes | None = None          # DSSS 的 FCS 正確時才有
    info: dict = field(default_factory=dict)


# ── 降頻 ─────────────────────────────────────────────────
@functools.lru_cache(maxsize=64)
def _nco(step: int, samples: int) -> tuple[np.ndarray, np.ndarray]:
    quarter = np.array([round(511 * math.sin(2 * math.pi * i / PHASE_MOD)) for i in range(769)], np.int64)

    def sine(phase):
        q, r = phase // 768, phase % 768
        value = np.where(q % 2 == 0, quarter[r], quarter[768 - r])
        return np.where(q >= 2, -value, value)

    phase = np.arange(PHASE_MOD, dtype=np.int64) * step % PHASE_MOD
    repeats = -(-samples // PHASE_MOD)
    return tuple(np.tile(sine(p % PHASE_MOD).astype(np.float32), repeats)[:samples] for p in (phase + 768, phase))


@functools.lru_cache
def _cic(decim: int) -> tuple[np.ndarray, int]:
    """4 級 CIC 寫成 FIR：第 m 個輸出 = Σ_g (第 m + g 組 decim 個樣本 · 第 g 欄)。"""
    taps = np.array([1.0])
    for _ in range(4):
        taps = np.convolve(taps, np.ones(decim))
    offset = {5: 19, 3: 8}[decim]       # 與 RTL 相同：第 m 個輸出取在輸入樣本 decim * m + offset
    groups = -(-(offset + 1) // decim)
    table = np.zeros((decim, groups), np.float32)
    for j, value in enumerate(taps):
        table[(offset - j) % decim, (offset - j) // decim] = value
    return table, groups


def output_count(samples: int, decim: int) -> int:
    return max(0, samples // decim - _cic(decim)[1] + 1)


def downconvert(raw: np.ndarray, step: int, outputs: list[tuple[int, int]]) -> list[tuple[np.ndarray, np.ndarray]]:
    """(n, 2) int16 → 每個 (降取樣倍數, 右移量) 一組 int8 的 (I, Q)。raw 要從 ``ALIGN`` 的倍數開始。

    中間值都是小於 2^24 的整數，float32 可以準確表示，結果與整數運算逐位元相同。
    """
    total = len(raw)
    results = [tuple(np.empty(output_count(total, d), np.int8) for _ in "iq") for d, _ in outputs]
    extra = 15                            # 下一段要多讀的樣本：兩種倍數都夠
    cos, sin = _nco(step, _CHUNK + extra)
    for base in range(0, total, _CHUNK):
        part = raw[base:base + _CHUNK + extra].astype(np.float32)
        i, q = part[:, 0].copy(), part[:, 1].copy()
        c, s = cos[:len(part)], sin[:len(part)]
        for axis in (0, 1):
            mixed = i * c + q * s if axis == 0 else q * c - i * s
            mixed *= np.float32(1 / 256)
            np.floor(mixed, out=mixed)
            for (decim, shift), arrays in zip(outputs, results):
                table, groups = _cic(decim)
                rows = len(mixed) // decim
                count = min(_CHUNK // decim, rows - groups + 1)
                if count <= 0:
                    continue
                parts = mixed[:rows * decim].reshape(rows, decim) @ table
                y = parts[:count, 0].copy()
                for g in range(1, groups):
                    y += parts[g:g + count, g]
                y += np.float32(1 << (shift - 1))
                y *= np.float32(1.0 / (1 << shift))
                np.floor(y, out=y)
                np.clip(y, -128, 127, out=y)
                first = base // decim
                arrays[axis][first:first + count] = y
    return results


# ── DJI ──────────────────────────────────────────────────
def zc_symbol(root: int) -> np.ndarray:
    n = np.delete(np.arange(601), 300)
    spectrum = np.zeros(_SYM, complex)
    spectrum[_SYM // 2 - 300 + n] = np.exp(-1j * np.pi * ((root * n * (n + 1)) % 1202) / 601)
    return np.fft.ifft(np.fft.ifftshift(spectrum))


@functools.lru_cache
def _zc_reference(root: int) -> tuple[np.ndarray, np.ndarray, int]:
    ref = zc_symbol(root)[_ZC_POS]
    ref = ref / np.abs(ref).max() * 127
    real, imag = np.round(ref.real).astype(np.int64), np.round(ref.imag).astype(np.int64)
    return real, imag, int(np.sum(real * real + imag * imag))


_FFT = 2048


@functools.lru_cache
def _search_spectrum() -> np.ndarray:
    ref = zc_symbol(600)[::_SEARCH_STEP]
    signs = np.where(ref.real >= 0, 1, -1) + 1j * np.where(ref.imag >= 0, 1, -1)
    return np.conj(np.fft.fft(signs, _FFT)).astype(np.complex64)


# 以下幾個偵測都分段計算，中間陣列才留得在快取內；整段一次算的話，多個程序同時跑會卡在記憶體頻寬
_HOP = _FFT - _SYM // _SEARCH_STEP + 1
_ZC_PART = _HOP * _SEARCH_STEP * 6
_DSSS_PART = 3200            # 符號，要是 25 的倍數（每 25 個符號剛好 384 個樣本）
_OFDM_PART = 40_000


def _zc_magnitude(xi: np.ndarray, xq: np.ndarray) -> np.ndarray:
    """每個位置（符號起點）的正負號相關大小；相關值是整數，FFT 的誤差遠小於 0.5，取整後就是準確值。"""
    out = np.empty(len(xi) - _SYM + 1, np.int32)
    for base in range(0, len(out), _ZC_PART):
        stop = base + _ZC_PART + _SYM - 1
        _zc_magnitude_part(xi[base:stop], xq[base:stop], out[base:base + _ZC_PART])
    return out


def _zc_magnitude_part(xi: np.ndarray, xq: np.ndarray, out: np.ndarray) -> None:
    signs = np.empty(len(xi), np.complex64)
    signs.real = np.where(xi >= 0, np.float32(1), np.float32(-1))
    signs.imag = np.where(xq >= 0, np.float32(1), np.float32(-1))
    for phase in range(min(_SEARCH_STEP, len(out))):
        line = signs[phase::_SEARCH_STEP]
        wanted = len(range(phase, len(out), _SEARCH_STEP))
        blocks = -(-wanted // _HOP)
        padded = np.zeros(blocks * _HOP + _FFT - _HOP, np.complex64)
        padded[:min(len(line), len(padded))] = line[:len(padded)]
        frames = np.lib.stride_tricks.sliding_window_view(padded, _FFT)[::_HOP]
        corr = np.fft.ifft(np.fft.fft(frames, axis=1) * _search_spectrum(), axis=1)[:, :_HOP].reshape(-1)[:wanted]
        real, imag = np.abs(np.rint(corr.real)).astype(np.int32), np.abs(np.rint(corr.imag)).astype(np.int32)
        out[phase::_SEARCH_STEP] = np.maximum(real, imag) + ((3 * np.minimum(real, imag)) >> 3)


def _zc_match(xi: np.ndarray, xq: np.ndarray, ends: np.ndarray, root: int, num: int):
    """每個位置最佳的 lag、有沒有過門檻與分數。"""
    real, imag, energy = _zc_reference(root)
    index = ends[:, None, None] - (_SYM - 1) + _LAGS[None, :, None] + _ZC_POS[None, None, :]
    si, sq = xi[index].astype(np.int64), xq[index].astype(np.int64)
    ci, cq = si @ real + sq @ imag, sq @ real - si @ imag
    power = ci * ci + cq * cq
    best = np.argmax(power, axis=1)
    rows = np.arange(len(ends))
    power = power[rows, best]
    received = np.sum(si[rows, best] ** 2 + sq[rows, best] ** 2, axis=1)
    passed = (received > 0) & (64 * power >= num * received * energy)
    return _LAGS[best], passed, np.sqrt(power / np.maximum(received * energy, 1))


def detect_dji(xi: np.ndarray, xq: np.ndarray, channel: int, first: int, own: tuple[int, int]) -> tuple[list[Candidate], int]:
    """first 是 xi[0] 在段落內的位置；回報峰值落在 own 範圍內的封包，以及候選數。"""
    if len(xi) < _SYM + _GROUP_GAP:
        return [], 0
    magnitude = _zc_magnitude(xi, xq)
    above = np.flatnonzero(magnitude > _SEARCH_THR)
    above = above[above + first >= _SEARCH_MIN - (_SYM - 1)]
    if not above.size:
        return [], 0
    ends = []
    for group in np.split(above, np.flatnonzero(np.diff(above) > _GROUP_GAP + 1) + 1):
        if group[-1] + _GROUP_GAP + 1 < len(magnitude):       # 否則這一組還沒結束
            ends.append(group[int(np.argmax(magnitude[group]))] + _SYM - 1)
    ends = np.array(ends, np.int64)
    ends = ends[(ends + first >= own[0]) & (ends + first < own[1])]
    candidates = len(ends)
    # 視窗與兩個符號後的 ZC147 都要在資料內
    ends = ends[(ends - 4391 - DJI_PRE - 1 >= 0) & (ends + 1 - 4391 - DJI_PRE + DJI_WINDOW <= len(xi))]
    if not len(ends):
        return [], candidates
    lag, passed, score = _zc_match(xi, xq, ends, 600, 13)
    ends, lag, score = ends[passed], lag[passed], score[passed]
    if not len(ends):
        return [], candidates
    _, passed, score147 = _zc_match(xi, xq, ends + lag + _ZC147_OFFSET, 147, 4)
    out = []
    for k in np.flatnonzero(passed):
        peak = int(ends[k] + lag[k])
        start = peak - 4391 - DJI_PRE
        window = np.stack([xi[start:start + DJI_WINDOW], xq[start:start + DJI_WINDOW]], axis=1)
        out.append(Candidate("dji", channel, (int(ends[k]) + first,), int(ends[k]) + first, peak + first + _DJI_HOLDOFF,
                             (start + first) / NARROW_HZ, window,
                             info={"score": float(score[k]), "score147": float(score147[k]), "lag": int(lag[k])}))
    return out, candidates


# ── DSSS ─────────────────────────────────────────────────
def _dsss_bits(xi: np.ndarray, xq: np.ndarray) -> np.ndarray:
    """15 個相位各自的 DBPSK 位元：bits[相位, 符號]。"""
    count = len(xi) - 15
    symbols = (count - _PHASES - _ORIGIN) * 25 // 384 - 2      # 最後一個符號的 15 個相位都要在資料內
    if symbols < 64:
        return np.zeros((_PHASES, 0), np.uint8)
    bits = np.empty((_PHASES, symbols), np.uint8)
    for base in range(0, symbols, _DSSS_PART):
        size = min(_DSSS_PART, symbols - base)
        index = (np.arange(base, base + size + 1, dtype=np.int64) + _K_FIRST) * 384 // 25 + _ORIGIN
        start = int(index[0])
        index -= start
        need = int(index[-1]) + _PHASES
        out = None
        for x in (xi, xq):
            wide = x[start:start + need + 15].astype(np.int16)
            corr = np.zeros(need, np.int16)
            for k, sign in enumerate(_TEMPLATE):
                if sign > 0:
                    corr += wide[k:k + need]
                else:
                    corr -= wide[k:k + need]
            picked = np.stack([corr[index + p] for p in range(_PHASES)]).astype(np.int32)
            product = picked[:, 1:] * picked[:, :-1]
            out = product if out is None else out + product
        bits[:, base:base + size] = out < 0
    return bits


def detect_dsss(xi: np.ndarray, xq: np.ndarray, channel: int, first: int, own: tuple[int, int]) -> list[Candidate]:
    """回報 SFD 落在 own 範圍（15.36 MS/s 樣本）內的 frame；FCS 不對的也回報，才能套用忙碌的規則。"""
    bits = _dsss_bits(xi, xq)
    size = bits.shape[1]
    if size < 96:
        return []
    bits[:, 7:] ^= (bits[:, 3:-4] ^ bits[:, :-7]).copy()
    ones = bits.copy()
    for width in (1, 2, 4, 8):            # 連續 16 個 1
        ones = ones[:, :-width] & ones[:, width:]
    phases, at = np.nonzero(ones[:, :size - 31])
    for i, bit in enumerate(_SFD):
        keep = bits[phases, at + 16 + i] == bit
        phases, at = phases[keep], at[keep]
    base = first * 25 // 384              # 這一塊的第 0 個符號
    low, high = own[0] * 25 // 384, own[1] * 25 // 384
    out = []
    for phase, k in sorted(zip(phases.tolist(), (at + 32).tolist()), key=lambda hit: (hit[1], hit[0])):
        if not low <= k + base < high or k + 48 > size:
            continue
        line = bits[phase]
        header = np.packbits(line[k:k + 48], bitorder="little")
        length = int(header[2]) | int(header[3]) << 8
        valid = header[0] == 0x0A and 14 * 8 <= length <= _MAX_PSDU * 8 and length % 8 == 0 and k + 48 + length <= size
        item = Candidate("dsss", channel, (k + base, phase), k + base, k + base + 48 + (length if valid else 0),
                         (k + base) * 384 / 25 / NARROW_HZ)
        if valid:
            psdu = np.packbits(line[k + 48:k + 48 + length], bitorder="little").tobytes()
            if zlib.crc32(psdu[:-4]) == int.from_bytes(psdu[-4:], "little"):
                item.psdu = psdu
                item.info["odid"] = any(s in psdu for s in _SIGNATURES)   # FPGA 只把這種送給主機
        out.append(item)
    return out


# ── OFDM ─────────────────────────────────────────────────
def _moving_sum(values: np.ndarray) -> np.ndarray:
    total = np.empty(len(values) + 1, np.int32)
    total[0] = 0
    np.cumsum(values, dtype=np.int32, out=total[1:])    # 溢位會繞回，相減後仍然正確
    return total[_WINLEN:] - total[:-_WINLEN]


def detect_ofdm(xi: np.ndarray, xq: np.ndarray, channel: int, first: int, own: tuple[int, int]) -> tuple[list[Candidate], int]:
    """回報前導結束在 own 範圍（25.6 MS/s 樣本）內的視窗，以及前導數。"""
    if len(xi) < _LAG + _WINLEN + _RUN_MAX:
        return [], 0
    count = len(xi) - _LAG - _WINLEN + 1
    met = np.zeros(count + 2, np.int8)
    for base in range(0, count, _OFDM_PART):
        part = slice(base, base + _OFDM_PART + _LAG + _WINLEN - 1)
        i, q = xi[part].astype(np.int32), xq[part].astype(np.int32)
        ai, aq, bi, bq = i[_LAG:], q[_LAG:], i[:-_LAG], q[:-_LAG]
        power = _moving_sum(ai * ai + aq * aq)
        real, imag = np.abs(_moving_sum(ai * bi + aq * bq)), np.abs(_moving_sum(aq * bi - ai * bq))
        magnitude = np.maximum(real, imag) + ((3 * np.minimum(real, imag)) >> 3)
        met[1 + base:1 + base + len(power)] = (4 * magnitude > 3 * power) & (power >= _PMIN)
    edges = np.diff(met)
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    length = ends - starts
    n_end = ends + _LAG + _WINLEN - 1
    keep = (length >= _RUN_MIN) & (length <= _RUN_MAX) & (n_end + first >= own[0]) & (n_end + first < own[1])
    if first:
        keep &= starts > 0                # 塊的開頭切到的，前一塊會回報
    out = []
    for end, size in zip(n_end[keep], length[keep]):
        start = int(end - size - (_LAG + _WINLEN) - _OFDM_PRE)
        window = np.stack([xi[start:start + OFDM_WINDOW], xq[start:start + OFDM_WINDOW]], axis=1) \
            if start >= 0 and start + OFDM_WINDOW <= len(xi) else None      # 段落結束時沒收完的視窗
        out.append(Candidate("ofdm", channel, (int(end) + first,), start + first, start + first + OFDM_WINDOW + 1,
                             (start + first) / WIDE_HZ, window))
    return out, int(keep.sum())


# ── 分塊與依序的規則 ─────────────────────────────────────
def scan_block(raw: np.ndarray, first: int, own: tuple[int, int], receivers: list[Receiver]) -> tuple[list[Candidate], dict]:
    """在一塊 IQ 內找封包。raw[0] 是段落內的第 first 個樣本（``ALIGN`` 的倍數），own 是這一塊負責的範圍。"""
    if first % ALIGN or own[0] % ALIGN:
        raise ValueError("區塊沒有對齊")
    narrow = tuple(-(-v // 5) for v in own)
    wide = tuple(-(-v // 3) for v in own)
    found, counts = [], {}
    for rx in receivers:
        if rx.kind == "dji":
            (x,) = downconvert(raw, rx.step, [(5, DJI_SHIFT[rx.centre_mhz < 3000])])
            items, counts[f"dji:{rx.channel}"] = detect_dji(*x, rx.channel, first // 5, narrow)
            found += items
            continue
        outputs = [(5, rx.wifi_shift)] * rx.dsss + [(3, rx.ofdm_shift)] * rx.ofdm
        results = downconvert(raw, rx.step, outputs)
        if rx.dsss:
            found += detect_dsss(*results.pop(0), rx.channel, first // 5, narrow)
        if rx.ofdm:
            items, counts[f"ofdm:{rx.channel}"] = detect_ofdm(*results.pop(0), rx.channel, first // 3, wide)
            found += items
    return found, counts


class Sequencer:
    """依時間順序套用「忙碌中略過」：和 FPGA 一樣，一個接收器一次只處理一個封包。每個段落用一個新的。"""

    def __init__(self) -> None:
        self._busy: dict[tuple[str, int], int] = {}

    def accept(self, found: list[Candidate]) -> list[Candidate]:
        out = []
        for item in sorted(found, key=lambda c: (c.phy, c.channel, c.order)):
            key = (item.phy, item.channel)
            busy = self._busy.get(key)
            if item.phy == "dji":
                skip = busy is not None and item.start < busy
            elif item.phy == "dsss":
                skip = busy is not None and item.start <= busy
            else:
                skip = item.start < 0 or busy is not None and item.start < busy
            if skip:
                continue
            self._busy[key] = item.end
            out.append(item)
        return out


def blocks(total: int, size: int) -> list[tuple[int, int, tuple[int, int]]]:
    """把 total 個樣本分塊：每塊是（讀取起點, 讀取終點, 負責的範圍）。size 會對齊到 ``ALIGN``。"""
    size = max(1, size // ALIGN) * ALIGN
    return [(max(0, at - MARGIN_BEFORE), min(total, at + size + MARGIN_AFTER), (at, min(total, at + size)))
            for at in range(0, total, size)]
