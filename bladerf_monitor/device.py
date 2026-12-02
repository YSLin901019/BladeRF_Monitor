"""單一 bladeRF 的操作層（只做接收，不寫 flash、不載入 FPGA）。

呼叫端必須保證同一時間只有一個執行緒使用同一個 ``BladeDevice``。
IQ 擷取與 sweep 的步驟順序比照主系統 ``packages/receiver/sa``，量到的時間才有可比性。
"""

from __future__ import annotations

import logging
import math

import numpy as np

logger = logging.getLogger("bladerf_monitor.device")

try:
    from bladerf import _bladerf
except (ImportError, OSError) as exc:  # 沒有 libbladeRF 的環境仍可跑測試
    _bladerf = None
    IMPORT_ERROR = str(exc)
else:
    IMPORT_ERROR = None

SYNC_NUM_BUFFERS = 16
SYNC_BUFFER_SIZE = 8192
SYNC_NUM_TRANSFERS = 8
SYNC_TIMEOUT_MS = 3500
RETUNE_SETTLE_MS = 10.0
# quick tune 換頻後的穩定時間。實測（2026-12-01，61.44 MS/s、增益 40 dB）：呼叫後約 0.25 ms
# 才生效，頻譜在 0.1–0.3 ms 內就正確；只有 2.4↔5 GHz 這類大跳躍有直流偏移暫態，
# 0.5 ms 約 7 LSB、1 ms 約 3 LSB、2 ms 回到量測底限（雜訊 σ 約 9 LSB）。取 2 ms 再加 1 ms 餘裕。
# 一般換頻、改取樣率／頻寬／增益與新建串流仍用 RETUNE_SETTLE_MS（未量測，比照主系統）。
QUICK_RETUNE_SETTLE_MS = 3.0
# 只改增益後的穩定時間。實測（2026-12-02）：set_gain 約 2.3 ms，新增益在呼叫返回時生效，
# 直流暫態最壞（2455 MHz、40→55 dB）約 2 ms 內回到量測底限，一般 1.5 ms 內。同樣取 2 ms + 1 ms 餘裕。
GAIN_SETTLE_MS = 3.0
SWEEP_TIMEOUT_MS = 2000

GRID_STEP_HZ = 50_000_000
# quick tune 預載的格點 (MHz)，每個 LO 涵蓋 ±25 MHz；與主系統
# SaProcess.BLADERF_PRELOAD_FREQUENCIES_MHZ 前段相同。
# sweep 依序讀取這些 quick tune 槽位，順序與連續性不可改動。
GRID_MHZ: tuple[int, ...] = (
    75, 125, 175, 225, 275, 325, 375, 425, 475, 525,
    575, 625, 675, 725, 775, 825, 875, 925, 975, 1025,
    1075, 1125, 1175, 1225, 1275, 1325, 1375, 1425, 1475, 1525,
    1575, 1625, 1675, 1725, 1775, 1825, 1875, 1925, 1975, 2025,
    2075, 2125, 2175, 2225, 2275, 2325, 2375, 2425, 2475, 2525,
    2575, 2625, 2675, 2725, 2775, 2825, 2875, 2925, 2975, 3025,
    3075, 3125, 3175, 3225, 3275, 3325, 3375, 3425, 3475, 3525,
    3575, 3625, 3675, 3725, 3775, 3825, 3875, 3925, 3975, 4025,
    4075, 4125, 4175, 4225, 4275, 4325, 4375, 4425, 4475, 4525,
    4575, 4625, 4675, 4725, 4775, 4825, 4875, 4925, 4975, 5025,
    5075, 5125, 5175, 5225, 5275, 5325, 5375, 5425, 5475, 5525,
    5575, 5625, 5675, 5725, 5775, 5825, 5875, 5925, 5975,
)
GRID_HZ = tuple(mhz * 1_000_000 for mhz in GRID_MHZ)
# IQ 專用的 quick tune 頻率 (MHz)，預載時接在格點後面（比照主系統）。
# 不在格點上的 IQ 頻率要加在這裡；加進 GRID_MHZ 會打亂 sweep 的 LO 順序與範圍。
IQ_PRELOAD_MHZ: tuple[float, ...] = (
    5750, 5800, 5850,
)
IQ_PRELOAD_HZ = tuple(int(round(mhz * 1e6)) for mhz in IQ_PRELOAD_MHZ)
QUICK_SWEEP_RATE = 61_440_000
QUICK_SWEEP_BW = 50_000_000
PROFILE_SLOTS = 256  # Nios 端 fastlock profile 數量
GENERAL_SWEEP_RATE = 61_440_000
RX_BW_RANGE_HZ = (200_000, 56_000_000)


def general_sweep_bandwidth(usable_bw_mhz: float) -> int:
    """一般 sweep_plan 會把 RF 頻寬設成多少（libbladeRF 的規則：可用頻寬 × 1.25）。

    IQ 步驟用這個頻寬與 61.44 MS/s 時，plan 不會過期。
    """
    usable = int(usable_bw_mhz * 1e6)
    return min(max(usable + usable // 4, RX_BW_RANGE_HZ[0]), RX_BW_RANGE_HZ[1])


class DeviceError(RuntimeError):
    """給使用者看的裝置錯誤訊息。"""


def grid_los_for(start_hz: float, stop_hz: float) -> list[int]:
    """涵蓋 [start_hz, stop_hz) 的連續格點 LO。

    Raises:
        ValueError: 範圍為空或超出 50–6000 MHz。
    """
    half = GRID_STEP_HZ // 2
    if not GRID_HZ[0] - half <= start_hz < stop_hz <= GRID_HZ[-1] + half:
        raise ValueError("quick tune sweep 範圍需在 50–6000 MHz 內且起點小於終點")
    return [lo for lo in GRID_HZ if lo + half > start_hz and lo - half < stop_hz]


def drain_samples(sample_rate: int, settle_ms: float = RETUNE_SETTLE_MS) -> int:
    """參數變更後要丟棄的樣本數：host ring backlog + settling，對齊 buffer。"""
    required = SYNC_NUM_BUFFERS * SYNC_BUFFER_SIZE + math.ceil(sample_rate * settle_ms / 1000.0)
    return -(-required // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE


def capture_samples(sample_rate: int, duration_ms: float) -> int:
    """擷取樣本數，對齊到 sync buffer 的整數倍（至少一個）。"""
    raw = int(sample_rate * duration_ms / 1000.0)
    return max(1, raw // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE


def library_version() -> str:
    if _bladerf is None:
        return "unavailable"
    return _bladerf.version().describe


def _general_key(params: dict) -> tuple:
    """一般 sweep plan 的快取鍵；相同鍵可沿用同一個 plan。"""
    return (params["channel"], int(round(params["start_mhz"] * 1e6)),
            int(round(params["stop_mhz"] * 1e6)), params["dwell_us"], params["usable_bw_mhz"])


def library_path() -> str | None:
    """實際載入的 libbladeRF 檔案路徑（自編版與安裝版的版本字串可能相同）。"""
    try:
        with open("/proc/self/maps", encoding="utf-8") as maps:
            for line in maps:
                path = line.split()[-1]
                if "libbladeRF.so" in path:
                    return path
    except OSError:
        pass
    return None


# sweep 串流統計中代表資料出錯的欄位（frames_foreign 是停止後殘留的舊 frame，不算錯誤）
STREAM_ERROR_FIELDS = ("frames_corrupt", "resyncs", "steps_missing", "steps_duplicate",
                       "fft_overflows", "sync_timeouts")


def list_devices() -> list[dict]:
    """列舉目前接上的 bladeRF（不開啟裝置，被別的程式占用也列得出來）。"""
    if _bladerf is None:
        raise DeviceError(f"無法載入 libbladeRF Python binding：{IMPORT_ERROR}")
    try:
        found = _bladerf.get_device_list()
    except _bladerf.NoDevError:
        return []
    return [
        {"serial": info.serial_str, "usb_bus": info.usb_bus, "usb_addr": info.usb_addr,
         "instance": info.instance, "backend": str(info.backend)}
        for info in found
    ]


class BladeDevice:
    """一片已開啟的 bladeRF 2.0。"""

    def __init__(self, serial: str):
        if _bladerf is None:
            raise DeviceError(f"無法載入 libbladeRF Python binding：{IMPORT_ERROR}")
        match = [d for d in _bladerf.get_device_list() if d.serial_str == serial]
        if not match:
            raise DeviceError("找不到這片 bladeRF，可能已拔除")
        try:
            self.handle = _bladerf.BladeRF(devinfo=match[0])
        except _bladerf.BladeRFError as exc:
            raise DeviceError(
                f"開啟失敗（{type(exc).__name__}）。裝置可能正被其他程式占用，"
                "例如主系統 ismartwave 或 bladeRF-cli。") from exc
        try:
            if self.handle.board_name != "bladerf2":
                raise DeviceError(f"只支援 bladeRF 2.0 micro，這片是 {self.handle.board_name}")
            self.handle.set_tuning_mode(_bladerf.TuningMode.Host)
            self._reset_rx_mux()
        except Exception:
            self.handle.close()
            raise
        self.serial = serial
        self._forget_rf_state()
        self._stream_channel: int | None = None
        self._quick_tunes: dict[tuple[int, int], object] = {}
        self._grid_channels: set[int] = set()
        self._plan = None
        self._plan_key = None
        self._rx_buffer = bytearray(0)
        self._drain_buffer = bytearray(0)
        self._manual_gain: set[int] = set()  # 已設成手動增益的通道（每次都設要多 4 ms）
        self.last_stream_errors: dict[str, int] | None = None

    # ── 基本 ────────────────────────────────────────────────
    def _forget_rf_state(self) -> None:
        self._rf: dict[tuple[int, str], int] = {}
        self._needs_drain = True
        self._settle_ms = RETUNE_SETTLE_MS

    def _need_drain(self, settle_ms: float = RETUNE_SETTLE_MS) -> None:
        """下次擷取前要丟棄舊樣本；穩定時間取所有待處理變更中最長的。"""
        self._needs_drain = True
        self._settle_ms = max(self._settle_ms, settle_ms)

    def _forget_rf(self, *names: str) -> None:
        """只讓指定項目的快取失效（兩個通道）。

        重寫取樣率與頻寬要數十 ms，沒被硬體改過就不要作廢。
        """
        for channel in range(2):
            for name in names:
                self._rf.pop((channel, name), None)
        self._need_drain()

    def _reset_rx_mux(self) -> None:
        """前一個程式在 sweep 中被強制結束時，RX mux 會停在 FFT 模式。"""
        lib = _bladerf.libbladeRF
        _bladerf._check_error(lib.bladerf_set_rx_mux(self.handle.dev[0], lib.BLADERF_RX_MUX_BASEBAND))

    def close(self) -> None:
        try:
            self.release_rx()
        except Exception as exc:  # 拔除後停用通道會失敗，仍要關 handle
            logger.warning("release before close failed: %s", exc)
        self.handle.close()

    def release_rx(self) -> None:
        """停用 RX 通道（會 sync_deinit），下次擷取時重建。"""
        if self._stream_channel is None:
            return
        channel, self._stream_channel = self._stream_channel, None
        self.handle.enable_module(_bladerf.CHANNEL_RX(channel), False)

    def _apply(self, channel: int, name: str, value: int) -> None:
        """只在值改變時寫入硬體。"""
        if self._rf.get((channel, name)) == value:
            return
        ch = _bladerf.CHANNEL_RX(channel)
        if name == "sample_rate":
            self.handle.set_sample_rate(ch, value)
        elif name == "bandwidth":
            self.handle.set_bandwidth(ch, value)
        elif name == "frequency":
            self.handle.set_frequency(ch, value)
        else:
            if channel not in self._manual_gain:
                self.handle.set_gain_mode(ch, _bladerf.GainMode.Manual)
                self._manual_gain.add(channel)
            self.handle.set_gain(ch, value)
        # RX1/RX2 共用取樣率、頻寬與 LO，寫一邊另一邊的快取也失效
        if name != "gain":
            self._rf.pop((1 - channel, name), None)
        self._rf[(channel, name)] = value
        self._need_drain(GAIN_SETTLE_MS if name == "gain" else RETUNE_SETTLE_MS)

    # ── 資訊 ────────────────────────────────────────────────
    def static_info(self) -> dict:
        handle = self.handle
        flash_bytes, flash_guess = handle.get_flash_size()
        info = {
            "serial": handle.get_serial(),
            "board": handle.board_name,
            "usb_speed": handle.get_device_speed().name,
            "firmware": handle.get_fw_version().describe,
            "fpga": handle.get_fpga_version().describe,
            "fpga_size_kle": int(handle.get_fpga_size()),
            "fpga_source": self._fpga_source(),
            "flash_mbit": flash_bytes * 8 // (1 << 20),
            "flash_size_guessed": bool(flash_guess),
            "libbladerf": library_version(),
            "libbladerf_path": library_path(),
            "rx_channels": handle.rx_channel_count,
            "tx_channels": handle.tx_channel_count,
        }
        ranges = {}
        for name, getter in (("rx_frequency_hz", "bladerf_get_frequency_range"),
                             ("rx_sample_rate", "bladerf_get_sample_rate_range"),
                             ("rx_bandwidth_hz", "bladerf_get_bandwidth_range"),
                             ("rx_gain_db", "bladerf_get_gain_range")):
            ranges[name] = self._range(getter)
        info["ranges"] = ranges
        try:
            cal = handle.sweep_spur_cal_info()
            info["spur_cal"] = {
                "present": cal["present"], "timestamp": cal["timestamp"],
                "rates_hz": cal["rates_hz"], "gains_db": cal["gains_db"],
                "channel_mask": cal["channel_mask"], "entries": cal["entries"],
            }
        except (AttributeError, _bladerf.BladeRFError):
            info["spur_cal"] = None
        return info

    def _range(self, getter: str) -> list[float] | None:
        out = _bladerf.ffi.new("struct bladerf_range **")
        ret = getattr(_bladerf.libbladeRF, getter)(self.handle.dev[0], _bladerf.CHANNEL_RX(0), out)
        if ret != 0:
            return None
        r = out[0]
        return [r.min * r.scale, r.max * r.scale]

    def _fpga_source(self) -> str:
        try:
            source = _bladerf.ffi.new("bladerf_fpga_source *")
            if _bladerf.libbladeRF.bladerf_get_fpga_source(self.handle.dev[0], source) != 0:
                return "unknown"
            lib = _bladerf.libbladeRF
            return {lib.BLADERF_FPGA_SOURCE_FLASH: "SPI flash",
                    lib.BLADERF_FPGA_SOURCE_HOST: "USB host (RAM)"}.get(source[0], "unknown")
        except AttributeError:
            return "unknown"

    def telemetry(self) -> dict:
        """目前的溫度與 RX 設定值（會讀硬體）。"""
        data: dict = {"rfic_temp_c": self.handle.get_rfic_temperature(), "rx": []}
        for channel in range(2):
            ch = _bladerf.CHANNEL_RX(channel)
            data["rx"].append({
                "frequency_hz": self.handle.get_frequency(ch),
                "sample_rate": self.handle.get_sample_rate(ch),
                "bandwidth_hz": self.handle.get_bandwidth(ch),
                "gain_db": self.handle.get_gain(ch),
            })
        return data

    # ── quick tune ─────────────────────────────────────────
    def _clear_quick_tunes(self) -> None:
        self._quick_tunes.clear()
        self._grid_channels.clear()

    def _capture_quick_tune(self, channel: int, frequency: int) -> None:
        self.handle.set_frequency(_bladerf.CHANNEL_RX(channel), frequency)
        self._quick_tunes[(channel, frequency)] = self.handle.get_quick_tune(_bladerf.CHANNEL_RX(channel))

    def ensure_quick_tunes(self, channel: int, extra_hz: list[int], timer) -> None:
        """確保格點（必須連續排在前面）與 extra_hz 都有 quick tune。"""
        if channel not in self._grid_channels:
            extra_hz = [*IQ_PRELOAD_HZ, *extra_hz]  # 第一次預載時一併載入 IQ 專用頻率
        missing = [f for f in dict.fromkeys(extra_hz)
                   if f not in GRID_HZ and (channel, f) not in self._quick_tunes]
        if channel in self._grid_channels and not missing:
            return
        needed = len(missing) + (0 if channel in self._grid_channels else len(GRID_HZ))
        if len(self._quick_tunes) + needed > PROFILE_SLOTS:
            self._clear_quick_tunes()
            missing = [f for f in dict.fromkeys([*IQ_PRELOAD_HZ, *extra_hz]) if f not in GRID_HZ]
        self.release_rx()
        with timer("quick tune 預載"):
            # 預載本身會讓裝置上的一般 sweep plan 過期
            self._plan = self._plan_key = None
            if channel not in self._grid_channels:
                for frequency in GRID_HZ:
                    self._capture_quick_tune(channel, frequency)
                self._grid_channels.add(channel)
            for frequency in missing:
                if (channel, frequency) not in self._quick_tunes:
                    self._capture_quick_tune(channel, frequency)
        self._forget_rf("frequency")

    def prepare(self, steps: list[dict], timer) -> None:
        """任務鏈開始前先做一次性的準備（quick tune 預載或一般 sweep 規劃）。

        不做的話這些工作會落在第一個循環，讓它比穩態慢好幾秒。
        """
        enabled = [s for s in steps if s["enabled"]]
        general = {_general_key(s) for s in enabled if s["type"] == "sweep" and s["mode"] == "plan"}
        quick: dict[int, list[int]] = {}
        for step in enabled:
            if step["type"] == "sweep" and step["mode"] == "quick":
                quick.setdefault(step["channel"], [])
            elif step["type"] == "iq" and step["tune"] == "quick":
                quick.setdefault(step["channel"], []).extend(
                    int(round(f * 1e6)) for f in step["freqs_mhz"])
        if general and quick:
            return  # 兩者共用 fastlock profile，每個循環都得重做，事先準備沒有用
        if len(general) == 1:
            key = next(iter(general))
            if self._plan is None or self._plan_key != key:
                self.release_rx()
                self._plan_general(_bladerf.CHANNEL_RX(key[0]), key, timer)
            return
        sweeps = [s for s in enabled if s["type"] == "sweep" and s["mode"] == "quick"]
        for channel, frequencies in quick.items():
            # 先套用第一個步驟的取樣率與頻寬：之後再寫會讓 plan 過期，而剛開啟的裝置
            # 不是 61.44 MS/s / 50 MHz，留給第一個循環要多花約 100 ms
            first = next(s for s in enabled if s["channel"] == channel and s in sweeps
                         or s["channel"] == channel and s["type"] == "iq" and s["tune"] == "quick")
            if first["type"] == "sweep":
                rate, bandwidth = QUICK_SWEEP_RATE, QUICK_SWEEP_BW
            else:
                rate = int(round(first["sample_rate_msps"] * 1e6))
                bandwidth = int(round(first["bandwidth_mhz"] * 1e6))
            with timer("設定 RF 參數"):
                self._apply(channel, "sample_rate", rate)
                self._apply(channel, "bandwidth", bandwidth)
            self.ensure_quick_tunes(channel, frequencies, timer)
        if len(sweeps) == 1:  # 多個 quick sweep 會輪流取代 plan，預先規劃沒有用
            step = sweeps[0]
            self._plan_quick(step["channel"], int(round(step["start_mhz"] * 1e6)),
                             int(round(step["stop_mhz"] * 1e6)), int(step["gain_db"]),
                             step["dwell_us"], timer)

    # ── IQ ─────────────────────────────────────────────────
    def capture_iq(self, channel: int, frequency: int, sample_rate: int, bandwidth: int,
                   gain: int, num_samples: int, quick: bool, timer) -> np.ndarray:
        """擷取一段 IQ，回傳 int16 交錯 I/Q 的 view（下次擷取前有效）。"""
        if self._stream_channel not in (None, channel):
            self.release_rx()
        with timer("設定 RF 參數"):
            self._apply(channel, "sample_rate", sample_rate)
            self._apply(channel, "bandwidth", bandwidth)
            self._apply(channel, "gain", gain)
        if quick:
            self.ensure_quick_tunes(channel, [frequency], timer)
            # 預載可能清掉了 RF 快取；這些值硬體上沒變時重寫成本很低
            self._apply(channel, "sample_rate", sample_rate)
            self._apply(channel, "bandwidth", bandwidth)
            self._apply(channel, "gain", gain)
        if self._rf.get((channel, "frequency")) != frequency:
            with timer("換頻 (quick tune)" if quick else "換頻 (一般)"):
                if quick:
                    self.handle.schedule_retune(_bladerf.CHANNEL_RX(channel), 0, frequency,
                                                self._quick_tunes[(channel, frequency)])
                    self._rf.pop((1 - channel, "frequency"), None)
                    self._rf[(channel, "frequency")] = frequency
                    self._need_drain(QUICK_RETUNE_SETTLE_MS)
                else:
                    self._apply(channel, "frequency", frequency)
        if self._stream_channel is None:
            with timer("建立串流"):
                self.handle.sync_config(
                    layout=_bladerf.ChannelLayout.RX_X1, fmt=_bladerf.Format.SC16_Q11,
                    num_buffers=SYNC_NUM_BUFFERS, buffer_size=SYNC_BUFFER_SIZE,
                    num_transfers=SYNC_NUM_TRANSFERS, stream_timeout=SYNC_TIMEOUT_MS)
                self.handle.enable_module(_bladerf.CHANNEL_RX(channel), True)
                self._stream_channel = channel
                self._need_drain()
        if self._needs_drain:
            with timer("丟棄舊樣本"):
                count = drain_samples(sample_rate, self._settle_ms)
                if len(self._drain_buffer) < count * 4:
                    self._drain_buffer = bytearray(count * 4)
                self.handle.sync_rx(self._drain_buffer, count, SYNC_TIMEOUT_MS)
                self._needs_drain = False
                self._settle_ms = 0.0
        if len(self._rx_buffer) < num_samples * 4:
            self._rx_buffer = bytearray(num_samples * 4)
        with timer("IQ 擷取"):
            self.handle.sync_rx(self._rx_buffer, num_samples, SYNC_TIMEOUT_MS)
        return np.frombuffer(self._rx_buffer, dtype=np.int16, count=num_samples * 2)

    # ── Sweep ──────────────────────────────────────────────
    def sweep(self, params: dict, timer, should_stop):
        """執行一個 sweep 步驟，每掃完一次 yield 一筆結果。

        yield 的 ``avg`` / ``max`` 是下次掃描會被覆寫的 view。
        """
        channel = params["channel"]
        gain = int(params["gain_db"])
        quick = params["mode"] == "quick"
        start_hz = int(round(params["start_mhz"] * 1e6))
        stop_hz = int(round(params["stop_mhz"] * 1e6))
        ch = _bladerf.CHANNEL_RX(channel)
        self.release_rx()
        succeeded = False
        try:
            if quick:
                plan = self._plan_quick(channel, start_hz, stop_hz, gain, params["dwell_us"], timer)
            else:
                with timer("設定 RF 參數"):
                    self._apply(channel, "gain", gain)
                key = _general_key(params)
                if self._plan is None or self._plan_key != key:
                    self._plan_general(ch, key, timer)
                plan = self._plan
            result, buffer = self.handle.sweep_alloc_result(plan)
            self.last_stream_errors = None
            baseline = self._stream_stats()
            replanned = False
            done = 0
            while done < params["sweeps"] and not should_stop():
                try:
                    with timer("sweep 接收" if done else "sweep 首次接收"):
                        self.handle.sweep_run(ch, plan, result, SWEEP_TIMEOUT_MS)
                except _bladerf.InvalError:
                    # 取樣率、頻寬或 quick tune 被其他步驟改過，plan 已過期
                    if replanned:
                        raise
                    replanned = True
                    stage = "sweep 重新規劃 (plan 過期)"
                    if quick:
                        self._plan = self._plan_key = None
                        plan = self._plan_quick(channel, start_hz, stop_hz, gain,
                                                params["dwell_us"], timer, stage)
                    else:
                        self._plan_general(ch, self._plan_key, timer, stage)
                        plan = self._plan
                    result, buffer = self.handle.sweep_alloc_result(plan)
                    baseline = self._stream_stats()  # 新 plan 的統計從零開始
                    continue
                done += 1
                values = np.frombuffer(buffer, dtype=np.float32)
                bins = plan.output_bin_count
                flags = result.status_flags & ~_bladerf.BladeRF.SWEEP_STATUS_SPUR_CAL_APPLIED
                yield {
                    "avg": values[:bins],
                    "max": values[bins:2 * bins],
                    "start_hz": float(plan.output_start_freq_hz),
                    "bin_hz": float(plan.bin_width_hz),
                    "flags": int(flags),
                    "steps": int(plan.step_count),
                    "completed_steps": int(result.completed_steps),
                    "ok": not flags and result.completed_steps == plan.step_count,
                }
            end = self._stream_stats()
            if baseline is not None and end is not None:
                self.last_stream_errors = {f: end[f] - baseline[f] for f in STREAM_ERROR_FIELDS}
            succeeded = True
        except _bladerf.UnsupportedError as exc:
            raise DeviceError("目前的 FPGA 影像不支援 sweep，需要載入 sweep revision") from exc
        finally:
            with timer("sweep 結束"):
                self.handle.sweep_stop()
            if succeeded:
                # LO 停在最後一步；取樣率與頻寬只有一般 plan 會改，_plan_general 已處理。
                # 增益的 dB 換算和頻率有關，下次重寫。
                self._forget_rf("frequency", "gain")
            else:
                self._forget_rf_state()  # 中途失敗，硬體狀態不明

    def _stream_stats(self) -> dict[str, int] | None:
        """目前 sweep plan 的累計串流統計；舊版 binding 沒有此介面時回傳 None。"""
        try:
            stats = self.handle.sweep_get_stream_stats()
            return {f: int(getattr(stats, f)) for f in STREAM_ERROR_FIELDS}
        except (AttributeError, TypeError, _bladerf.BladeRFError):
            return None

    def _plan_general(self, ch: int, key: tuple, timer, stage: str = "sweep 規劃") -> None:
        _, start_hz, stop_hz, dwell_us, usable_bw_mhz = key
        with timer(stage):
            # 一般 plan 會占用 fastlock profile，先前的 quick tune 不能再用
            self._clear_quick_tunes()
            self._plan = self._plan_key = None
            self._forget_rf_state()
            self._plan = self.handle.sweep_plan(
                ch, start_hz, stop_hz, sample_rate_hz=GENERAL_SWEEP_RATE,
                usable_bandwidth_hz=int(usable_bw_mhz * 1e6),
                dwell_time_ns=int(dwell_us * 1000))
            self._plan_key = key
            # 規劃時 libbladeRF 寫入的取樣率與頻寬記進快取。之後任何一次重寫
            # （即使同值）都會讓這個 plan 過期、下次 sweep 要重新規劃約 3 秒，
            # 所以 IQ 用相同設定時必須能跳過寫入。
            bandwidth = general_sweep_bandwidth(usable_bw_mhz)
            for channel in range(2):  # RX1/RX2 共用
                self._rf[(channel, "sample_rate")] = GENERAL_SWEEP_RATE
                self._rf[(channel, "bandwidth")] = bandwidth

    def _plan_quick(self, channel: int, start_hz: int, stop_hz: int, gain: int,
                    dwell_us: float, timer, stage: str = "sweep 規劃"):
        los = grid_los_for(start_hz, stop_hz)
        with timer("設定 RF 參數"):
            self._apply(channel, "sample_rate", QUICK_SWEEP_RATE)
            self._apply(channel, "bandwidth", QUICK_SWEEP_BW)
        self.ensure_quick_tunes(channel, [], timer)
        with timer("設定 RF 參數"):
            self._apply(channel, "sample_rate", QUICK_SWEEP_RATE)
            self._apply(channel, "bandwidth", QUICK_SWEEP_BW)
            self._apply(channel, "gain", gain)
        # 沿用同一個 plan：新 plan 第一次 sweep_run 要把每個 LO 的 profile 對應
        # 逐筆寫進 Nios（每筆一次 USB 往返，119 個 LO 約 18 ms）。
        # 取樣率、頻寬或 quick tune 被改過時 sweep_run 會回 InvalError，呼叫端重新規劃。
        key = ("quick", channel, los[0], los[-1], dwell_us)
        if self._plan is not None and self._plan_key == key:
            return self._plan
        half = GRID_STEP_HZ // 2
        with timer(stage):
            self._plan = self._plan_key = None
            self._plan = self.handle.sweep_plan_profiles(
                _bladerf.CHANNEL_RX(channel), los,
                [self._quick_tunes[(channel, f)] for f in los],
                los[0] - half, los[-1] + half,
                sample_rate_hz=QUICK_SWEEP_RATE, usable_bandwidth_hz=QUICK_SWEEP_BW,
                dwell_time_ns=int(dwell_us * 1000))
            self._plan_key = key
        return self._plan
