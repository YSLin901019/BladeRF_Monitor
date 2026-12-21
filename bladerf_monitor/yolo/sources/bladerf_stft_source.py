"""bladeRF FPGA 時頻圖來源：直接收 v1.0.3 影像在 FPGA 內算好的 STFT。

需要成對的時頻圖版：FPGA 影像 ``iwave_rx_stft-v1.0.3-xA4.rbf`` 與同版的 libbladeRF／Python binding。
FPGA 固定為 61.44 MS/s、384 點 Kaiser β5、hop 268，與主系統預設相同；差別是補零到 512 點，
每張 416 個 120 kHz 的 bin。主系統的模糊與縮放以 bin 為單位，頻點變密會改變 YOLO 的偵測結果
（iWave_bladeRF2_rx_FPGA doc/memo/memo_stft_offload.md 第 11 節），所以預設內插回 312 個 160 kHz 的 bin。
"""

from __future__ import annotations

import math
import time

import numpy as np

from .. import rf_profile as rp
from ..dsp.stft import StftParams, geometry
from ..dsp.windows import make_window, window_metrics
from ..frames import KIND_SPECTROGRAM, Frame
from .base import SourceError
from .bladerf_source import TEMP_INTERVAL_S, BladeRFSource

FFT_SIZE = 512
WINDOW_SIZE = 384
HOP = 268
KAISER_BETA = 5.0
NATIVE_BINS = 416
FRAMES = 3514                                        # 與主系統一次擷取的幀數相同
SPAN_SAMPLES = (FRAMES - 1) * HOP + WINDOW_SIZE      # 這些幀涵蓋的樣本數
DB_PER_CODE = 10 * math.log10(2) / 1024

# 字流格式（stft_frame.h）：5 個檔頭字、208 個資料字、1 個 XOR
FRAME_WORDS = 214
HEADER_WORDS = 5
HEAD = 0x00015354            # magic 與版本
HEAD_MASK = 0xE1FFFFFF       # 含必須為 0 的保留旗標
CHUNK_FRAMES = 256           # 一次處理約 1.1 ms，換算 dB 就能在等資料的空檔做完
RECEIVE_TIMEOUT_S = 1.0

RX_MUX_BASEBAND, RX_MUX_STFT = 0, 3
META_FLAG_RX_NOW = 1 << 31

LIBRARY_HINT = ("目前載入的 libbladeRF／Python binding 不是時頻圖版（v1.0.3）。請到「總覽」的"
                "「改用其他 libbladeRF」切換到標示「時頻圖版」的那一份，"
                "或以 ./run.sh --lib <安裝前綴> 啟動")
IMAGE_HINT = "請載入 iwave_rx_stft-v1.0.3-xA4.rbf（bladeRF-cli -l <檔案>）"


def _iwave_module():
    try:
        from bladerf import iwave_rx
    except Exception as exc:
        raise SourceError(f"無法載入 bladerf.iwave_rx（{exc}）。{LIBRARY_HINT}") from exc
    if not hasattr(iwave_rx.Receiver, "capture_stft"):
        raise SourceError(LIBRARY_HINT)
    return iwave_rx


def codes_to_db(codes: np.ndarray, db_offset: float) -> np.ndarray:
    """FPGA 的 uint16 對數功率 → float32 dB（與 ``StftCapture.to_db()`` 相同）。"""
    db = codes.astype(np.float32)
    db *= np.float32(DB_PER_CODE)
    db -= np.float32(db_offset)
    return db


def to_main_system_bins(db: np.ndarray) -> np.ndarray:
    """416 個 120 kHz 的 bin → 主系統的 312 個 160 kHz 的 bin（dB 上做 Catmull-Rom 內插）。

    每 3 個輸出對應 4 個輸入，位置固定在 0、1/3、2/3，權重因此是常數。
    """
    p = np.pad(db, ((0, 0), (0, 1)), mode="edge")
    a, b, c, d, e = p[:, 0:-1:4], p[:, 1::4], p[:, 2::4], p[:, 3::4], p[:, 4::4]
    w0, w1, w2, w3 = (np.float32(w / 27) for w in (-2, 21, 9, -1))
    out = np.empty((db.shape[0], db.shape[1] * 3 // 4), dtype=np.float32)
    out[:, 0::3] = a
    out[:, 1::3] = w0 * a + w1 * b + w2 * c + w3 * d
    out[:, 2::3] = w3 * b + w2 * c + w1 * d + w0 * e
    return out


def stft_geometry(bins: int) -> dict:
    """FPGA 時頻圖的尺寸與解析度，欄位與 ``dsp.stft.geometry`` 相同。"""
    geo = geometry(StftParams(), SPAN_SAMPLES, rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)   # 預設參數與 FPGA 相同
    if bins == NATIVE_BINS:
        start = (FFT_SIZE - NATIVE_BINS) // 2
        geo.update(fft_size=FFT_SIZE, freq_bins=bins, shape=[FRAMES, bins], crop_start=start, crop_stop=FFT_SIZE - start,
                   freq_res_hz=rp.SAMPLE_RATE_HZ / FFT_SIZE)
    return geo


def window_info(bins: int) -> dict:
    window = make_window("kaiser", WINDOW_SIZE, KAISER_BETA)
    if bins == NATIVE_BINS:
        window = np.pad(window, (0, FFT_SIZE - WINDOW_SIZE))
    return {"name": "kaiser", **window_metrics(window)}


class FrameReader:
    """把連續的字流切成 STFT frame（格式見 bladeRF/fpga_common/include/stft_frame.h）。

    ``read_words(buffer)`` 填入 uint32 並回傳實際字數。
    """

    def __init__(self, read_words):
        self._read_words = read_words
        self._words = np.empty(CHUNK_FRAMES * FRAME_WORDS, dtype=np.uint32)
        self._have = 0

    def read(self, count: int) -> np.ndarray:
        """回傳序號連續的 frame (k, FRAME_WORDS)，下次呼叫前有效。遇到遺失或損壞時 k 小於 count，可能是 0。"""
        words, need = self._words, count * FRAME_WORDS
        while self._have < need:
            self._have += self._read_words(words[self._have:need])
        frames = words[:need].reshape(count, FRAME_WORDS)
        intact = ((frames[:, 0] & HEAD_MASK) == HEAD) & (np.bitwise_xor.reduce(frames, axis=1) == 0)
        usable = intact.copy()
        usable[1:] &= np.diff(frames[:, 1]) == 1
        good = count if usable.all() else int(usable.argmin())
        start = good * FRAME_WORDS
        if good < count and not intact[good]:      # 對齊跑掉：找下一個 frame 開頭
            start += 1
            heads = np.flatnonzero((words[start:self._have] & HEAD_MASK) == HEAD)
            start = start + int(heads[0]) if heads.size else self._have
        frames = frames[:good]
        if start < self._have:
            frames = frames.copy()
            words[:self._have - start] = words[start:self._have].copy()
        self._have -= start
        return frames


class BladeRFStftSource(BladeRFSource):
    """串流一直開著，換頻與增益沿用 ``BladeRFSource``（主系統的 quick tune 與 settle）。

    ``iwave_rx.capture_stft()`` 每次都重開串流，多花約 13 ms，所以只在啟動時用它一次。
    """

    name = "bladerf_stft"
    label = "bladeRF FPGA 時頻圖（v1.0.3 影像）"
    provides = KIND_SPECTROGRAM

    def __init__(self, settings: dict, open_guard=None):
        super().__init__(settings, open_guard)
        self._bins = int(settings["rf"]["stft_bins"])
        self._iwave = None
        self._reader = None
        self._meta = None
        self._db_offset = 0.0
        self._counts["lost"] = 0

    def open(self) -> None:
        self._iwave = _iwave_module()
        super().open()

    def _setup(self) -> None:
        image = self._iwave.check_fpga(self._dev)
        if not image.supported:
            version = ".".join(map(str, image.version))
            raise SourceError(f"板子上的 FPGA（{version}）不是時頻圖影像。{IMAGE_HINT}")
        # 這一次擷取提供影像的 dB 換算常數，並把 STFT 輸入選在 RX1
        receiver = self._iwave.Receiver(device=self._dev)
        try:
            self._db_offset = receiver.capture_stft(rp.mhz_to_hz(self._freqs_mhz[0]), frames=1).db_offset
        finally:
            receiver.close()
        self._meta = self._bl.ffi.new("struct bladerf_metadata *")
        self._reader = FrameReader(self._read_words)
        super()._setup()

    def _configure_stream(self) -> None:
        bl = self._bl
        self._dev.set_rx_mux(RX_MUX_STFT)
        # frame 只有在帶 metadata 的串流才有時戳；緩衝可容納約 42 ms
        self._dev.sync_config(layout=bl.ChannelLayout.RX_X1, fmt=bl.Format.SC16_Q11_META, num_buffers=128,
                              buffer_size=16384, num_transfers=32, stream_timeout=rp.SYNC_STREAM_TIMEOUT_MS)

    def close(self) -> None:
        reader, self._reader = self._reader, None
        if self._dev is not None and reader is not None:      # 影像不符時沒有動過 mux
            try:
                self._dev.set_rx_mux(RX_MUX_BASEBAND)
            except Exception:
                pass            # 裝置已失聯；仍要繼續關閉
        super().close()

    def _read_words(self, buffer: np.ndarray) -> int:
        self._meta.flags = META_FLAG_RX_NOW
        self._dev.sync_rx(buffer, buffer.size, rp.SYNC_STREAM_TIMEOUT_MS, self._meta)
        return self._meta.actual_count

    def _timestamp(self) -> int:
        value = self._bl.ffi.new("uint64_t *")
        self._bl._check_error(self._bl.libbladeRF.bladerf_get_timestamp(self._dev.dev[0], 0, value))
        return int(value[0])

    def _receive(self, first_timestamp: int, timings: dict) -> tuple[np.ndarray, float]:
        """從 ``first_timestamp`` 起收連續的 FRAMES 張 frame，回傳 (dB, 削波比例)；途中遺失就從後面重新收。"""
        perf = time.perf_counter
        db = np.empty((FRAMES, self._bins), dtype=np.float32)
        got = clipped = following = 0
        convert = 0.0
        t_start = t_first = perf()
        while got < FRAMES:
            if perf() - t_start > RECEIVE_TIMEOUT_S:
                raise SourceError(f"FPGA 時頻圖持續遺失 frame，{RECEIVE_TIMEOUT_S:g} 秒內收不到連續的一張")
            frames = self._reader.read(min(CHUNK_FRAMES, FRAMES - got))
            if got == 0:
                stamps = frames[:, 2] | frames[:, 3].astype(np.uint64) << np.uint64(32)
                frames = frames[stamps >= first_timestamp]
            if not len(frames):
                continue
            if got and int(frames[0, 1]) != following:
                self._counts["lost"] += 1
                got = clipped = 0
            if got == 0:
                t_first = perf()
                convert = 0.0
            following = (int(frames[-1, 1]) + 1) & 0xFFFFFFFF
            t0 = perf()
            part = codes_to_db(frames[:, HEADER_WORDS:-1].view(np.uint16), self._db_offset)
            db[got:got + len(frames)] = part if self._bins == NATIVE_BINS else to_main_system_bins(part)
            convert += perf() - t0
            clipped += int((frames[:, 4] & 0xFFFF).sum())
            got += len(frames)
        timings["rf.drain"] = t_first - t_start
        timings["rf.stft"] = perf() - t_first - convert
        timings["rf.stft_db"] = convert
        return db, clipped / (FRAMES * HOP * 2)

    def _apply_rf(self, rf: dict) -> None:
        super()._apply_rf(rf)
        self._bins = int(rf["stft_bins"])

    def read(self) -> Frame:
        if self._dev is None:
            raise SourceError("bladeRF 尚未開啟")
        fc_mhz = self._next_frequency()
        timings: dict[str, float] = {}
        t_start = time.perf_counter()
        try:
            retune_kind = self._apply(fc_mhz, self._gain, timings)
            settle_ms = 0.0
            if self._needs_drain:
                settle_ms = self._drain_settle_ms
                self._needs_drain = False
                self._counts["drain"] += 1
            db, clip_ratio = self._receive(self._timestamp() + int(settle_ms * rp.SAMPLE_RATE_HZ / 1e3), timings)
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(f"FPGA 時頻圖擷取失敗：{exc}") from exc
        self._counts["captures"] += 1

        now = time.time()
        if now - self._last_temp_at >= TEMP_INTERVAL_S:
            self._last_temp_at = now
            self._info["rfic_temp_c"] = self._read_temperature()

        native = self._bins == NATIVE_BINS
        return Frame(
            seq=self._next_seq(), source=self.name,
            center_freq_hz=fc_mhz * 1e6, sample_rate_hz=rp.SAMPLE_RATE_HZ,
            bandwidth_hz=rp.BANDWIDTH_HZ, captured_at=now, capture_started=t_start,
            spectrogram_db=db, gain_db=self._gain,
            spectrogram_params={"fft_size": FFT_SIZE if native else WINDOW_SIZE, "window_size": WINDOW_SIZE,
                                "hop": HOP, "window": "kaiser", "kaiser_beta": KAISER_BETA,
                                "num_samples": SPAN_SAMPLES},
            timings=timings, info={"clip_ratio": clip_ratio, "retune": retune_kind},
        )

    def describe(self) -> dict:
        info = super().describe()
        info["stft_bins"] = self._bins
        return info
