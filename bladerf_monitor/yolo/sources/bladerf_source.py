"""bladeRF 2.0 IQ 來源：以 sync_rx 擷取，可選換頻方式。

- 手動增益、SC16_Q11；取樣率、頻寬、擷取長度、天線、串流緩衝與穩定時間都來自 ``rf`` 設定（``rf_profile.RxProfile``）
- 預設 61.44 MS/s、類比頻寬 50 MHz、每次 15.36 ms（對齊後 942,080 點），16 buffers × 8192、8 transfers
- 接收模式 quick：換頻優先走 quick tune（bladerf_schedule_retune NOW），未命中走完整調諧；
  normal：每次都完整調諧；iwave 由 ``bladerf_iwave_source`` 處理
- 參數變更後先 drain：整個 host ring backlog + settle（預設 quick 3 ms／gain 3 ms／其他 10 ms）
- int16 × (1/2048) 單一 pass 寫成 complex64；抽樣估計削波比例
"""

from __future__ import annotations

import logging
import time
from contextlib import nullcontext

import numpy as np

from .. import rf_profile as rp
from ..frames import KIND_IQ, Frame
from ..hw_holders import busy_hint, holders_of, usb_node
from .base import FrameSource, SourceError

logger = logging.getLogger("bladerf_monitor.yolo.bladerf")

BLADERF_RETUNE_NOW = 0
TEMP_INTERVAL_S = 5.0


def _bladerf_module():
    try:
        from bladerf import _bladerf
    except Exception as exc:  # pragma: no cover - 依環境而定
        raise SourceError(f"無法載入 bladerf Python binding：{exc}") from exc
    return _bladerf


def to_complex(raw: np.ndarray) -> tuple[np.ndarray, float]:
    """交錯 I/Q（SC16_Q11 的 int16，或舊版 iWaveRx 的 int8）→ (±1.0 的 complex64, 抽樣估計的削波比例)。"""
    step = 16 if raw.dtype == np.int8 else 1        # int8 是 12 位元 ADC 的高 8 位元
    sub = raw[::rp.CLIP_STRIDE].astype(np.int16)
    clip = float(np.count_nonzero(np.abs(sub) > rp.CLIP_THRESHOLD_I16 // step) / sub.size)
    iq = np.empty(raw.size // 2, dtype=np.complex64)
    np.multiply(raw, np.float32(rp.IQ_SCALE * step), out=iq.view(np.float32), casting="unsafe")
    return iq, clip


class BladeRFSource(FrameSource):
    name = "bladerf"
    label = "bladeRF（IQ）"
    provides = KIND_IQ

    def __init__(self, settings: dict, open_guard=None):
        """open_guard：列舉與開啟裝置期間要持有的鎖（與 Monitor 的其他裝置操作互斥）。"""
        super().__init__(settings)
        self._open_guard = open_guard or nullcontext()
        self._bl = None
        self._dev = None
        self._rx = None
        self._devinfo = None
        rf = settings["rf"]
        self._freqs_mhz = list(rf["frequencies_mhz"])
        self._hop = bool(rf["hop"])
        self._gain = int(rf["gain_db"])
        self._mode = rf["receive_mode"]
        self._qt_mode = rf["quick_tune"] if self._mode == "quick" else "off"
        self._freq_idx = 0
        self._serial = settings["source"]["serial"] or None

        self._quick_tunes: dict[int, object] = {}
        self._profile = rp.RxProfile.from_settings(rf)
        self._stream = self._profile.stream
        self._cur = {"sr": None, "bw": None, "fc": None, "gain": None}
        self._enabled = False
        self._needs_drain = False
        self._drain_settle_ms = self._stream["settle_ms"]
        self._num_samples = self._profile.num_samples
        self._rx_buffer = bytearray(self._num_samples * 4)
        self._raw_i16 = np.frombuffer(self._rx_buffer, dtype=np.int16)
        self._drain_buffer = bytearray(0)
        self._info: dict = {}
        self._last_temp_at = 0.0
        self._counts = {"retune_quick": 0, "retune_full": 0, "drain": 0, "captures": 0}

    # ── 開關 ────────────────────────────────────────────────────────────
    def open(self) -> None:
        bl = self._bl = _bladerf_module()
        with self._open_guard:
            self._devinfo = self._find_devinfo()
            if self._devinfo is None:
                raise SourceError("找不到 bladeRF" + (f"（序號 {self._serial}）" if self._serial else ""))
            try:
                self._dev = bl.BladeRF(devinfo=self._devinfo)
            except Exception as exc:
                node = usb_node(self._devinfo.usb_bus, self._devinfo.usb_addr)
                hint = busy_hint(holders_of(node))
                raise SourceError(f"無法開啟 bladeRF：{exc}。{hint}".strip()) from exc
        try:
            self._setup()
        except SourceError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise SourceError(f"bladeRF 初始化失敗：{exc}") from exc

    def _setup(self) -> None:
        bl = self._bl
        self._rx = self._dev.Channel(bl.CHANNEL_RX(self._profile.antenna))
        self._rx.gain_mode = bl.GainMode.Manual
        self._configure_stream()
        self._info = self._read_device_info()
        # 先設好取樣率／頻寬／增益與第一個頻點，再預載 quick tune
        self._apply(self._freqs_mhz[0], self._gain, {})
        self._preload(self._freqs_mhz)

    def _configure_stream(self) -> None:
        bl = self._bl
        self._dev.sync_config(
            layout=bl.ChannelLayout.RX_X1,
            fmt=bl.Format.SC16_Q11,
            num_buffers=self._stream["num_buffers"],
            buffer_size=self._stream["buffer_size"],
            num_transfers=self._stream["num_transfers"],
            stream_timeout=self._stream["timeout_ms"],
        )

    def close(self) -> None:
        dev, self._dev = self._dev, None
        if dev is None:
            return
        try:
            if self._enabled:
                self._rx.enable = False
        except Exception:
            pass
        self._enabled = False
        # 重新開啟後板子回到預設值，先前的設定紀錄與 quick tune profile 都不能沿用
        self._cur = dict.fromkeys(self._cur)
        self._quick_tunes.clear()
        try:
            dev.close()
        except Exception:
            pass

    def _find_devinfo(self):
        try:
            devs = self._bl.get_device_list()
        except Exception:
            return None
        for d in devs or []:
            serial = d.serial.decode() if isinstance(d.serial, (bytes, bytearray)) else str(d.serial)
            if not self._serial or serial.lower() == self._serial.lower():
                return d
        return None

    def _read_device_info(self) -> dict:
        info: dict = {}
        d = self._devinfo
        info["serial"] = d.serial.decode() if isinstance(d.serial, (bytes, bytearray)) else str(d.serial)
        info["usb"] = f"bus {d.usb_bus} addr {d.usb_addr}"
        for key, getter in (
            ("board", lambda: self._dev.board_name),
            ("fpga_version", lambda: str(self._dev.fpga_version)),
            ("fw_version", lambda: str(self._dev.fw_version)),
            ("lib_version", lambda: str(self._bl.version())),
            ("fpga_size", lambda: str(self._dev.fpga_size)),
            ("usb_speed", lambda: str(self._dev.device_speed)),
        ):
            try:
                val = getter()
                info[key] = val.decode() if isinstance(val, (bytes, bytearray)) else str(val)
            except Exception:
                pass
        return info

    # ── quick tune（bladeRF_quicktune.py）────────────────────────────────
    def _preload(self, freqs_mhz) -> None:
        bl = self._bl
        wanted = rp.build_preload_frequencies_hz(self._qt_mode, freqs_mhz)
        wanted = [hz for hz in wanted if hz not in self._quick_tunes]
        if not wanted:
            return
        t0 = time.perf_counter()
        ch = self._rx.channel
        size = bl.ffi.sizeof("struct bladerf_quick_tune")
        for hz in wanted:
            err = bl.libbladeRF.bladerf_set_frequency(self._dev.dev[0], ch, int(hz))
            bl._check_error(err)
            tmp = bl.ffi.new("struct bladerf_quick_tune *")
            bl._check_error(bl.libbladeRF.bladerf_get_quick_tune(self._dev.dev[0], ch, tmp))
            stored = bl.ffi.new("struct bladerf_quick_tune *")
            bl.ffi.memmove(stored, tmp, size)
            self._quick_tunes[int(hz)] = stored
        elapsed = time.perf_counter() - t0
        self._info["quick_tune_profiles"] = len(self._quick_tunes)
        self._info["quick_tune_preload_s"] = round(elapsed, 3)
        logger.info("quick tune 預載 %d 個頻點，耗時 %.2fs", len(wanted), elapsed)
        # 預載時硬體頻率被改到清單最後一個；強制下次重新套用
        self._cur["fc"] = None

    # ── 參數套用（bladeRF.set_parameters）──────────────────────────────────
    def _mark_drain(self, settle_ms: float) -> None:
        if self._needs_drain:
            self._drain_settle_ms = max(self._drain_settle_ms, settle_ms)
        else:
            self._drain_settle_ms = settle_ms
        self._needs_drain = True

    def _apply(self, fc_mhz: float, gain: int, timings: dict) -> str | None:
        perf = time.perf_counter
        sr, bw = int(self._profile.sample_rate_hz), int(self._profile.bandwidth_hz)
        fc = rp.mhz_to_hz(fc_mhz)
        retune_kind = None
        if self._cur["sr"] != sr:
            t0 = perf()
            self._rx.sample_rate = sr
            timings["rf.setup"] = timings.get("rf.setup", 0.0) + perf() - t0
            self._cur["sr"] = sr
            if self._enabled:
                self._mark_drain(self._stream["settle_ms"])
        if self._cur["bw"] != bw:
            t0 = perf()
            self._rx.bandwidth = bw
            timings["rf.setup"] = timings.get("rf.setup", 0.0) + perf() - t0
            self._cur["bw"] = bw
            if self._enabled:
                self._mark_drain(self._stream["settle_ms"])
        if self._cur["fc"] != fc:
            t0 = perf()
            qt = self._quick_tunes.get(fc)
            if qt is not None:
                err = self._bl.libbladeRF.bladerf_schedule_retune(
                    self._dev.dev[0], self._rx.channel, BLADERF_RETUNE_NOW, fc, qt)
                self._bl._check_error(err)
                timings["rf.retune"] = perf() - t0
                retune_kind = "quick"
                settle = self._stream["quick_settle_ms"]
                self._counts["retune_quick"] += 1
            else:
                self._rx.frequency = fc
                timings["rf.retune"] = perf() - t0
                retune_kind = "full"
                settle = self._stream["settle_ms"]
                self._counts["retune_full"] += 1
            self._cur["fc"] = fc
            if self._enabled:
                self._mark_drain(settle)
        if self._cur["gain"] != gain:
            t0 = perf()
            self._rx.gain = gain
            timings["rf.gain"] = perf() - t0
            self._cur["gain"] = gain
            if self._enabled:
                self._mark_drain(self._stream["gain_settle_ms"])
        if not self._enabled:
            t0 = perf()
            self._rx.enable = True
            self._enabled = True
            timings["rf.setup"] = timings.get("rf.setup", 0.0) + perf() - t0
            self._mark_drain(self._stream["settle_ms"])
        return retune_kind

    def _apply_rf(self, rf: dict) -> None:
        self._freqs_mhz = list(rf["frequencies_mhz"])
        self._hop = bool(rf["hop"])
        self._gain = int(rf["gain_db"])
        self._freq_idx %= len(self._freqs_mhz)
        try:
            self._preload(self._freqs_mhz)
        except Exception as exc:
            logger.warning("新增頻點 quick tune 預載失敗，改走完整調諧：%s", exc)

    def _next_frequency(self) -> float:
        """套用待生效的 RF 設定，回傳這次要擷取的頻點（MHz）。"""
        rf = self._take_pending_rf()
        if rf is not None:
            self._apply_rf(rf)
        fc_mhz = self._freqs_mhz[self._freq_idx]
        if self._hop:
            self._freq_idx = (self._freq_idx + 1) % len(self._freqs_mhz)
        return fc_mhz

    # ── 擷取（bladeRF.start_capture_iq）───────────────────────────────────
    def read(self) -> Frame:
        if self._dev is None:
            raise SourceError("bladeRF 尚未開啟")
        fc_mhz = self._next_frequency()
        perf = time.perf_counter
        timings: dict[str, float] = {}
        t_start = perf()
        try:
            retune_kind = self._apply(fc_mhz, self._gain, timings)
            drain_n = 0
            if self._needs_drain:
                t0 = perf()
                drain_n = self._profile.drain_samples(self._drain_settle_ms)
                if len(self._drain_buffer) < drain_n * 4:
                    self._drain_buffer = bytearray(drain_n * 4)
                self._dev.sync_rx(self._drain_buffer, drain_n)
                timings["rf.drain"] = perf() - t0
                self._needs_drain = False
                self._counts["drain"] += 1
            t0 = perf()
            self._dev.sync_rx(self._rx_buffer, self._num_samples)
            timings["rf.capture"] = perf() - t0
        except Exception as exc:
            raise SourceError(f"bladeRF 擷取失敗：{exc}") from exc

        t0 = perf()
        iq, clip = to_complex(self._raw_i16[:self._num_samples * 2])
        timings["rf.convert"] = perf() - t0
        self._counts["captures"] += 1

        now = self._poll_temperature()
        return Frame(
            seq=self._next_seq(), source=self.name,
            center_freq_hz=fc_mhz * 1e6, sample_rate_hz=self._profile.sample_rate_hz,
            bandwidth_hz=self._profile.bandwidth_hz, captured_at=now, capture_started=t_start,
            iq=iq, gain_db=self._gain, timings=timings,
            info={"clip_ratio": clip, "retune": retune_kind, "drain_samples": drain_n},
        )

    def _poll_temperature(self) -> float:
        """隔一段時間讀一次 RFIC 溫度；回傳現在的時間，當成這張的擷取時間。"""
        now = time.time()
        if now - self._last_temp_at >= TEMP_INTERVAL_S:
            self._last_temp_at = now
            self._info["rfic_temp_c"] = self._read_temperature()
        return now

    def _read_temperature(self) -> float | None:
        try:
            value = self._bl.ffi.new("float *")
            err = self._bl.libbladeRF.bladerf_get_rfic_temperature(self._dev.dev[0], value)
            self._bl._check_error(err)
            return round(float(value[0]), 1)
        except Exception:
            return None

    def describe(self) -> dict:
        info = super().describe()
        info.update(self._info)
        info["counts"] = dict(self._counts)
        info["frequencies_mhz"] = list(self._freqs_mhz)
        info["gain_db"] = self._gain
        info["antenna"] = self._profile.antenna
        info["receive_mode"] = self._mode
        if self._mode == "quick":
            info["quick_tune_mode"] = self._qt_mode
        return info
