"""接收模式 iWaveRx 的 bladeRF 來源：換頻、增益與丟棄舊資料都交給 ``bladerf.iwave_rx.Receiver``。

接收設定與 ``BladeRFSource``、``BladeRFStftSource`` 相同（串流緩衝與穩定時間由 iWaveRx 自己管理），後面的管線不必分辨是哪一種。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np

from ...device import library_iq_option
from .. import rf_profile as rp
from ..frames import KIND_SPECTROGRAM, Frame
from . import bladerf_stft_source as fpga
from .base import SourceError
from .bladerf_source import BladeRFSource, to_complex

ATTEMPTS = 3             # 掉資料時整張重收，連續這麼多次才算失敗
START_SAMPLES = 8192
FULL_BANDWIDTH_HZ = 56_000_000


def _iq_module():
    try:
        from bladerf import iwave_rx
    except Exception as exc:
        raise SourceError(f"這版 libbladeRF 沒有 iWaveRx（{exc}），請改用其他接收模式，"
                          "或在「版本管理」改用 iWaveRx 的 libbladeRF") from exc
    if not all(library_iq_option(name, iwave_rx) for name in ("antenna", "sample_rate_hz")):
        raise SourceError("這版 libbladeRF 的 iWaveRx IQ 只有 76.8 MS/s、兩支天線同時收，YOLO 需要 61.44 MS/s 的 RX1。"
                          "請改用其他接收模式，或在「版本管理」改用較新的 libbladeRF")
    return iwave_rx


class BladeRFIwaveSource(BladeRFSource):
    """IQ：只收一支天線，串流持續開啟。"""

    def __init__(self, settings: dict, open_guard=None):
        super().__init__(settings, open_guard)
        self._iwave = None
        self._receiver = None
        self._bandwidth_hz = FULL_BANDWIDTH_HZ
        self._signal = (self._profile.sample_rate_hz, self._profile.bandwidth_hz)     # 送給管線的資料的取樣率與頻寬
        self._counts = {"captures": 0, "lost": 0}

    def _module(self):
        return _iq_module()

    def open(self) -> None:
        self._iwave = self._module()
        super().open()

    def _setup(self) -> None:
        self._info = self._read_device_info()
        if not self._iwave.check_fpga(self._dev).supported:
            raise SourceError("板子上的 FPGA 影像不能搭配目前的 libbladeRF 使用 iWaveRx。"
                              "請載入成對的影像、改用其他 libbladeRF，或改用其他接收模式")
        self._receiver = self._iwave.Receiver(device=self._dev)
        # 沒有 set_bandwidth() 的版本固定 56 MHz：保留的範圍一樣是中心 ±25 MHz，只是濾波器的邊緣較遠
        adjustable = hasattr(self._iwave.Receiver, "set_bandwidth")
        self._bandwidth_hz = int(self._profile.bandwidth_hz) if adjustable else FULL_BANDWIDTH_HZ
        self._info["rf_bandwidth_mhz"] = self._bandwidth_hz / 1e6
        self._start()

    def _start(self) -> None:
        if self._bandwidth_hz != FULL_BANDWIDTH_HZ:
            self._receiver.set_bandwidth(self._bandwidth_hz)
        # begin_iq() 沿用上一次擷取的天線與取樣率，所以先收一小段
        self._capture_iq(rp.mhz_to_hz(self._freqs_mhz[0]), START_SAMPLES)
        self._receiver.begin_iq()

    def close(self) -> None:
        receiver, self._receiver = self._receiver, None
        if receiver is not None:
            try:
                receiver.close()
            except Exception:
                pass            # 裝置已失聯；仍要繼續關閉
        super().close()

    def _capture_iq(self, frequency_hz: int, num_samples: int):
        antennas = self._iwave.Antenna
        return self._receiver.capture_iq(frequency_hz, self._gain, num_samples,
                                         antenna=antennas.RX2 if self._profile.antenna else antennas.RX1,
                                         sample_rate_hz=int(self._profile.sample_rate_hz))

    def _acquire(self, frequency_hz: int, timings: dict) -> tuple[dict, float] | None:
        """擷取一張，回傳 (``Frame`` 的資料欄位, 削波比例)；途中掉資料時是 None。"""
        t0 = time.perf_counter()
        capture = self._capture_iq(frequency_hz, self._num_samples)
        timings["rf.iwave"] = time.perf_counter() - t0
        if capture.info.overrun or capture.info.num_samples != self._num_samples:
            return None
        t0 = time.perf_counter()
        iq, clip = to_complex(capture.rx1.reshape(-1))
        timings["rf.convert"] = time.perf_counter() - t0
        return {"iq": iq}, clip

    def read(self) -> Frame:
        if self._receiver is None:
            raise SourceError("bladeRF 尚未開啟")
        fc_mhz = self._next_frequency()
        t_start = time.perf_counter()
        timings: dict[str, float] = {}
        try:
            for _ in range(ATTEMPTS):
                result = self._acquire(rp.mhz_to_hz(fc_mhz), timings)
                if result is not None:
                    break
                self._counts["lost"] += 1
            else:
                raise SourceError(f"iWaveRx 連續 {ATTEMPTS} 次擷取途中掉資料")
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(f"iWaveRx 擷取失敗：{exc}") from exc
        data, clip = result
        self._counts["captures"] += 1
        return Frame(
            seq=self._next_seq(), source=self.name,
            center_freq_hz=fc_mhz * 1e6, sample_rate_hz=self._signal[0],
            bandwidth_hz=self._signal[1], captured_at=self._poll_temperature(), capture_started=t_start,
            gain_db=self._gain, timings=timings, info={"clip_ratio": clip, "retune": "iwave"}, **data,
        )


class BladeRFIwaveStftSource(BladeRFIwaveSource):
    """FPGA 時頻圖：``capture_stft()``，串流一直開著；沒有 ``begin_stft()`` 的 libbladeRF 每張重開。

    有 ``capture_stft_chunks()`` 時邊收邊換算 dB，否則收完再換算。
    """

    name = fpga.BladeRFStftSource.name
    label = fpga.BladeRFStftSource.label
    provides = KIND_SPECTROGRAM

    def __init__(self, settings: dict, open_guard=None):
        super().__init__(settings, open_guard)
        self._bins = int(settings["rf"]["stft_bins"])
        self._frames = fpga.frame_count(self._profile.capture_s)
        self._signal = (rp.SAMPLE_RATE_HZ, rp.BANDWIDTH_HZ)     # FPGA 固定的規格

    def _module(self):
        return fpga._iwave_module()

    def _start(self) -> None:
        self._keep_stream = hasattr(self._iwave.Receiver, "begin_stft")
        self._chunked = hasattr(self._iwave.Receiver, "capture_stft_chunks")

    def _apply_rf(self, rf: dict) -> None:
        super()._apply_rf(rf)
        self._bins = int(rf["stft_bins"])

    def _acquire(self, frequency_hz: int, timings: dict) -> tuple[dict, float] | None:
        db = np.empty((self._frames, self._bins), dtype=np.float32)
        got = clipped = 0
        convert = 0.0

        def add(chunk) -> None:     # 一段 frame；分段才留在快取內，比整張一次換算快
            nonlocal got, clipped, convert
            t0 = time.perf_counter()
            end = got + len(chunk.bins)
            db[got:end] = fpga.spectrogram_db(chunk.bins, chunk.db_offset, self._bins)
            clipped += int(chunk.clip_count.sum(dtype=np.int64))
            got = end
            convert += time.perf_counter() - t0

        # 56 MHz 是預設值；沒有 set_bandwidth() 的版本改用其他頻寬時，每張要多花約 80 ms
        options = {"frames": self._frames, "gain_db": self._gain, "channel": self._profile.antenna,
                   "rf_bandwidth_hz": None if self._bandwidth_hz == FULL_BANDWIDTH_HZ else self._bandwidth_hz}
        t_start = time.perf_counter()
        try:
            if self._keep_stream:
                self._receiver.begin_stft()     # 已經開著時不做事
            if self._chunked:
                self._receiver.capture_stft_chunks(frequency_hz, add, fpga.CHUNK_FRAMES, **options)
            else:
                capture = self._receiver.capture_stft(frequency_hz, **options)
                for i in range(0, self._frames, fpga.CHUNK_FRAMES):
                    part = slice(i, i + fpga.CHUNK_FRAMES)
                    add(SimpleNamespace(bins=capture.bins[part], clip_count=capture.clip_count[part],
                                        db_offset=capture.db_offset))
        except self._iwave.IWaveRxError as exc:
            if exc.code == self._iwave.ErrorCode.LOST:
                return None
            raise
        finally:
            timings["rf.iwave"] = time.perf_counter() - t_start - convert
            timings["rf.stft_db"] = convert
        clip = clipped / fpga.clip_components(self._frames)
        return {"spectrogram_db": db, "spectrogram_params": fpga.spectrogram_params(self._bins, self._frames)}, clip

    def describe(self) -> dict:
        info = super().describe()
        info["stft_bins"] = self._bins
        return info
