"""bladeRF FPGA 時頻圖來源：直接收時頻圖版影像在 FPGA 內算好的 STFT。

需要成對的時頻圖版：FPGA 影像 ``iwave_rx_stft-v<版本>-xA4.rbf``（v1.0.3 起）與同版的 libbladeRF／Python binding。
FPGA 固定為 61.44 MS/s、384 點 Kaiser β5、hop 268，與 IQ 來源的預設相同；差別是補零到 512 點，
每張 416 個 120 kHz 的 bin。前處理的模糊與縮放以 bin 為單位，頻點變密會改變 YOLO 的偵測結果
（iWave_bladeRF2_rx_FPGA doc/memo/memo_stft_offload.md 第 11 節），所以預設內插回 312 個 160 kHz 的 bin。
"""

from __future__ import annotations

import math
import time

import numpy as np

from ...stft_stream import (CHUNK_FRAMES, META_FLAG_RX_NOW, RX_MUX_BASEBAND, RX_MUX_STFT, STREAM_CONFIG, FrameReader,
                            clip_counts, codes, frame_format, timestamps)
from .. import rf_profile as rp
from ..dsp.stft import StftParams, geometry
from ..dsp.windows import make_window, window_metrics
from ..frames import KIND_SPECTROGRAM, Frame
from .base import SourceError
from .bladerf_source import BladeRFSource

FFT_SIZE = 512
WINDOW_SIZE = 384
HOP = 268
KAISER_BETA = 5.0
NATIVE_BINS = 416
FRAMES = 3514                                        # 預設的擷取長度有這麼多幀，與 IQ 來源相同
DB_PER_CODE = 10 * math.log10(2) / 1024

RECEIVE_TIMEOUT_S = 1.0

LIBRARY_HINT = ("目前載入的 libbladeRF／Python binding 不是時頻圖版。請到「版本管理」的"
                "「改用其他 libbladeRF」切換到標示「時頻圖版」的那一份，"
                "或以 ./run.sh --lib <安裝前綴> 啟動")
IMAGE_HINT = "請到「版本管理」的「影像與燒錄」載入時頻圖版的影像"


def frame_count(capture_s: float) -> int:
    """這個擷取長度的幀數，與 IQ 來源以相同的長度算出來的一樣多。"""
    return max(1, (rp.calc_num_samples(rp.SAMPLE_RATE_HZ, capture_s) - WINDOW_SIZE) // HOP + 1)


def span_samples(frames: int) -> int:
    """這些幀涵蓋的樣本數。"""
    return (frames - 1) * HOP + WINDOW_SIZE


def clip_components(frames: int) -> int:
    """每張檢查削波的 I、Q 個數。"""
    return frames * HOP * 2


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
    """416 個 120 kHz 的 bin → IQ 來源的 312 個 160 kHz 的 bin（dB 上做 Catmull-Rom 內插）。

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


def spectrogram_db(values: np.ndarray, db_offset: float, bins: int) -> np.ndarray:
    """FPGA 的對數功率 → 指定 bin 數的 dB 時頻圖。"""
    db = codes_to_db(values, db_offset)
    return db if bins == NATIVE_BINS else to_main_system_bins(db)


def spectrogram_params(bins: int, frames: int = FRAMES) -> dict:
    return {"fft_size": FFT_SIZE if bins == NATIVE_BINS else WINDOW_SIZE, "window_size": WINDOW_SIZE, "hop": HOP,
            "window": "kaiser", "kaiser_beta": KAISER_BETA, "num_samples": span_samples(frames)}


def stft_geometry(bins: int, frames: int = FRAMES) -> dict:
    """FPGA 時頻圖的尺寸與解析度，欄位與 ``dsp.stft.geometry`` 相同。"""
    geo = geometry(StftParams(), span_samples(frames), rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)   # 預設參數與 FPGA 相同
    if bins == NATIVE_BINS:
        start = (FFT_SIZE - NATIVE_BINS) // 2
        geo.update(fft_size=FFT_SIZE, freq_bins=bins, shape=[frames, bins], crop_start=start, crop_stop=FFT_SIZE - start,
                   freq_res_hz=rp.SAMPLE_RATE_HZ / FFT_SIZE)
    return geo


def window_info(bins: int) -> dict:
    window = make_window("kaiser", WINDOW_SIZE, KAISER_BETA)
    if bins == NATIVE_BINS:
        window = np.pad(window, (0, FFT_SIZE - WINDOW_SIZE))
    return {"name": "kaiser", **window_metrics(window)}


class BladeRFStftSource(BladeRFSource):
    """串流一直開著，換頻與增益沿用 ``BladeRFSource``（quick tune 與 settle）。

    ``iwave_rx.capture_stft()`` 只在啟動時用一次；接收模式選 iWaveRx 時改用 ``bladerf_iwave_source``，每張都走它。
    """

    name = "bladerf_stft"
    label = "bladeRF FPGA 時頻圖（時頻圖版影像）"
    provides = KIND_SPECTROGRAM

    def __init__(self, settings: dict, open_guard=None):
        super().__init__(settings, open_guard)
        self._bins = int(settings["rf"]["stft_bins"])
        self._frames = frame_count(self._profile.capture_s)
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
        caps = getattr(image, "caps", 0)
        if frame_format(caps) > 1 and not hasattr(self._iwave, "CAP_ZC"):
            raise SourceError("板子上是 v1.0.4 以後的時頻圖版影像，目前的 libbladeRF 是較早的時頻圖版，不能搭配。請到「版本管理」改用同版本的 libbladeRF")
        # 這一次擷取提供影像的 dB 換算常數，並選好 STFT 用哪支天線
        receiver = self._iwave.Receiver(device=self._dev)
        try:
            self._db_offset = receiver.capture_stft(rp.mhz_to_hz(self._freqs_mhz[0]), frames=1,
                                                    **({"channel": 1} if self._profile.antenna else {})).db_offset
        finally:
            receiver.close()
        self._meta = self._bl.ffi.new("struct bladerf_metadata *")
        self._reader = FrameReader(self._read_words, frame_format(caps))
        super()._setup()

    def _configure_stream(self) -> None:
        bl = self._bl
        self._dev.set_rx_mux(RX_MUX_STFT)
        # RX2 要兩個接收通道都啟用；雙通道的串流啟用 RX1 就會兩個一起啟動（與 device.py 相同）
        layouts = bl.ChannelLayout
        self._dev.sync_config(layout=layouts.RX_X2 if self._profile.antenna else layouts.RX_X1,
                              fmt=bl.Format.SC16_Q11_META, stream_timeout=self._stream["timeout_ms"], **STREAM_CONFIG)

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
        self._dev.sync_rx(buffer, buffer.size, self._stream["timeout_ms"], self._meta)
        return self._meta.actual_count

    def _timestamp(self) -> int:
        value = self._bl.ffi.new("uint64_t *")
        self._bl._check_error(self._bl.libbladeRF.bladerf_get_timestamp(self._dev.dev[0], 0, value))
        return int(value[0])

    def _receive(self, first_timestamp: int, timings: dict) -> tuple[np.ndarray, float]:
        """從 ``first_timestamp`` 起收連續的 ``_frames`` 張 frame，回傳 (dB, 削波比例)；途中遺失就從後面重新收。"""
        perf = time.perf_counter
        db = np.empty((self._frames, self._bins), dtype=np.float32)
        got = clipped = following = 0
        convert = 0.0
        t_start = t_first = perf()
        while got < self._frames:
            if perf() - t_start > RECEIVE_TIMEOUT_S:
                raise SourceError(f"FPGA 時頻圖持續遺失 frame，{RECEIVE_TIMEOUT_S:g} 秒內收不到連續的一張")
            frames = self._reader.read(min(CHUNK_FRAMES, self._frames - got))
            if got == 0:
                frames = frames[timestamps(frames) >= first_timestamp]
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
            db[got:got + len(frames)] = spectrogram_db(codes(frames), self._db_offset, self._bins)
            convert += perf() - t0
            clipped += int(clip_counts(frames).sum())
            got += len(frames)
        timings["rf.drain"] = t_first - t_start
        timings["rf.stft"] = perf() - t_first - convert
        timings["rf.stft_db"] = convert
        return db, clipped / clip_components(self._frames)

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

        now = self._poll_temperature()
        return Frame(
            seq=self._next_seq(), source=self.name,
            center_freq_hz=fc_mhz * 1e6, sample_rate_hz=rp.SAMPLE_RATE_HZ,
            bandwidth_hz=rp.BANDWIDTH_HZ, captured_at=now, capture_started=t_start,
            spectrogram_db=db, gain_db=self._gain,
            spectrogram_params=spectrogram_params(self._bins, self._frames),
            timings=timings, info={"clip_ratio": clip_ratio, "retune": retune_kind},
        )

    def describe(self) -> dict:
        info = super().describe()
        info["stft_bins"] = self._bins
        return info
