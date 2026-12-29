"""單一 bladeRF 的操作層（接收，以及發射錄製檔；載入影像與寫 flash 在 program.py）。

呼叫端必須保證同一時間只有一個執行緒使用同一個 ``BladeDevice``（``cancel`` 除外）。
同一片板子有兩種用法，不能同時進行，切換時要丟掉另一邊的狀態：

- 一般 libbladeRF 呼叫：SC16_Q11 串流、``sweep_plan``、quick tune，以及自己開著串流接收的 STFT。
- iWaveRx（``bladerf.iwave_rx.Receiver``）：雙天線 IQ、sweep、DJI / Wi-Fi 解碼。
  影像與 libbladeRF 有兩種，要成對使用：sweep 與解碼版（v1.0.2 以前與 v1.1.0 以後）、時頻圖版（v1.0.3、v1.0.4，
  只有 IQ 與 FPGA 算好的 STFT）。版號大小分不出是哪一種，所以只看能力位元與模組內有哪些功能。

發射（``transmit``）只有原廠功能的影像能用：iWaveRx 影像都拿掉了 TX 電路，呼叫不會失敗，但送出的樣本沒有人收。
不論怎麼結束都要經過 ``stop_tx()`` 關掉 TX。
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
import math
import threading
import time
from contextlib import contextmanager

import numpy as np

from . import fpga, stft_stream, transmit
from .decode import BOTH_ANTENNAS, DECODE_BANDS, LEGACY_BANDS
from .receive import DEFAULT_STREAM

logger = logging.getLogger("bladerf_monitor.device")

try:
    from bladerf import _bladerf
except (ImportError, OSError) as exc:  # 沒有 libbladeRF 的環境仍可跑測試
    _bladerf = None
    IMPORT_ERROR = str(exc)
else:
    IMPORT_ERROR = None

try:
    from bladerf import iwave_rx
except (ImportError, OSError, AttributeError):  # v1.0.0 以前的 libbladeRF 沒有
    iwave_rx = None

# 以下的串流與穩定時間是預設值，複合任務可以在接收環境改（receive.STREAM_FIELDS）
SYNC_NUM_BUFFERS = DEFAULT_STREAM["num_buffers"]
SYNC_BUFFER_SIZE = DEFAULT_STREAM["buffer_size"]
SYNC_TIMEOUT_MS = DEFAULT_STREAM["timeout_ms"]
RETUNE_SETTLE_MS = DEFAULT_STREAM["settle_ms"]
# quick tune 換頻後的穩定時間。實測（2026-12-01，61.44 MS/s、增益 40 dB）：呼叫後約 0.25 ms
# 才生效，頻譜在 0.1–0.3 ms 內就正確；只有 2.4↔5 GHz 這類大跳躍有直流偏移暫態，
# 0.5 ms 約 7 LSB、1 ms 約 3 LSB、2 ms 回到量測底限（雜訊 σ 約 9 LSB）。取 2 ms 再加 1 ms 餘裕。
# 一般換頻、改取樣率／頻寬／增益與新建串流仍用 RETUNE_SETTLE_MS（未量測）。
QUICK_RETUNE_SETTLE_MS = DEFAULT_STREAM["quick_settle_ms"]
# 只改增益後的穩定時間。實測（2026-12-02）：set_gain 約 2.3 ms，新增益在呼叫返回時生效，
# 直流暫態最壞（2455 MHz、40→55 dB）約 2 ms 內回到量測底限，一般 1.5 ms 內。同樣取 2 ms + 1 ms 餘裕。
GAIN_SETTLE_MS = DEFAULT_STREAM["gain_settle_ms"]
SWEEP_TIMEOUT_MS = 2000

GRID_STEP_HZ = 50_000_000
# quick tune 預載的格點 (MHz)，每個 LO 涵蓋 ±25 MHz。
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
# IQ 專用的 quick tune 頻率 (MHz)，預載時接在格點後面。
# 不在格點上的 IQ 頻率要加在這裡；加進 GRID_MHZ 會打亂 sweep 的 LO 順序與範圍。
IQ_PRELOAD_MHZ: tuple[float, ...] = (
    5750, 5800, 5850,
)
IQ_PRELOAD_HZ = tuple(int(round(mhz * 1e6)) for mhz in IQ_PRELOAD_MHZ)
QUICK_SWEEP_RATE = 61_440_000
QUICK_SWEEP_BW = 50_000_000
PROFILE_SLOTS = 256  # Nios 端 fastlock profile 數量
GENERAL_SWEEP_RATE = 61_440_000
IWAVE_RATE_HZ = 76_800_000  # iWaveRx IQ 的預設取樣率；舊版 libbladeRF 只有這個值
RECORD_TUNE_SAMPLES = 8192  # 錄製前換頻用的那一次擷取，內容不使用
RECORD_STREAM = {"num_buffers": 256, "buffer_size": 16384, "num_transfers": 32}  # 一般錄製的緩衝，61.44 MS/s 時約 68 ms
RECORD_READ_S = 0.05        # 一次最多讀這麼長，取樣率低時才能很快停止並更新進度
IWAVE_BW_MHZ = 56  # iWaveRx 的預設頻寬；舊版 libbladeRF 只有這個值
RX_BW_RANGE_HZ = (200_000, 56_000_000)
STFT_RATE_HZ = 61_440_000  # 時頻圖版影像的固定規格（iWaveRx.h 的 IWAVE_RX_STFT_*）
STFT_HOP = 268
STFT_BINS = 416
STFT_BIN_HZ = 120_000
STFT_RF_CHANNEL = 0     # 兩支天線共用 LO 與濾波器；STFT 不論用哪一支都經 RX1 設定（與 iWaveRx 相同）
STFT_SELECT_HZ = 2_440_000_000  # 選天線時順便擷取的那一個 frame 用的頻率，內容不使用
STFT_IDLE_S = 0.02      # 超過這麼久沒讀，緩衝（約 42 ms）可能已滿，要多等一段才不會收到斷掉的資料
STFT_RECEIVE_TIMEOUT_S = 1.0
TX_OFF_ATTEMPTS = 3
TX_TIMEOUT_MS = 1000    # 送樣本最多等這麼久；影像沒有 TX 時會逾時
POWER_INTERVAL_S = 2.0  # 功耗要走 I2C 讀電源晶片，不必每個步驟都讀

# sweep 的狀態旗標（bladeRF2.h 的 BLADERF_SWEEP_STATUS_*）。標 True 的代表資料不完整，
# 其餘是時序提示，頻譜本身可用。
SWEEP_FLAGS: tuple[tuple[int, str, bool], ...] = (
    (1 << 0, "沒有頻譜資料", True), (1 << 1, "步進延遲", False), (1 << 2, "PLL 未鎖定", True),
    (1 << 3, "缺少步進", True), (1 << 4, "frame 損毀", True), (1 << 5, "FFT 溢位", True),
    (1 << 6, "dwell 重新開始", False),
)
SWEEP_DATA_FLAGS = sum(bit for bit, _, data in SWEEP_FLAGS if data)
SWEEP_SPUR_CAL_APPLIED = 1 << 7


def sweep_flag_names(flags: int) -> list[str]:
    return [name for bit, name, _ in SWEEP_FLAGS if flags & bit]


def _renumber(on_event, real: dict[int, int]):
    """把事件裡的 Wi-Fi 頻道編號換成實際收聽的頻道。"""
    def forward(event):
        channel = getattr(event, "wifi_channel", None)
        on_event(dataclasses.replace(event, wifi_channel=real[channel]) if channel in real else event)
    return forward


def library_wifi_channels() -> int:
    """這版 libbladeRF 一次能要求幾個 Wi-Fi 頻道；沒有 iWaveRx 介面或沒有解碼功能時是 0。"""
    if not hasattr(iwave_rx, "decode_config"):
        return 0
    if hasattr(iwave_rx, "CAP_WIFI3"):
        return 3
    return 2 if hasattr(iwave_rx, "CAP_WIFI2") else 1


def library_stft() -> bool:
    """這版 libbladeRF 是不是時頻圖版（能收 FPGA 算好的 STFT）。"""
    return hasattr(iwave_rx, "STFT_BINS")


def library_zc() -> bool:
    """這版時頻圖版的 libbladeRF 認不認得 v1.0.4 起的影像（frame 格式不同，另有 DJI 偵測）。"""
    return hasattr(iwave_rx, "CAP_ZC")


def library_sets_iwave_bandwidth() -> bool:
    """這版 libbladeRF 能不能改 iWaveRx 的頻寬；不能時固定 56 MHz。"""
    return hasattr(getattr(iwave_rx, "Receiver", None), "set_bandwidth")


def library_keeps_stft_stream() -> bool:
    """iWaveRx 能不能讓 STFT 的串流一直開著；沒有這個功能的版本每次擷取都重開。"""
    return hasattr(getattr(iwave_rx, "Receiver", None), "begin_stft")


def library_iq_16bit() -> bool:
    """這版 libbladeRF 的 iWaveRx IQ 只收一支天線時會不會自動用 16 位元；不會時一律 8 位元。"""
    fields = getattr(getattr(iwave_rx, "IqInfo", None), "__dataclass_fields__", {})
    return "sample_bits" in fields


def library_iq_option(name: str, module=None) -> bool:
    """這版 libbladeRF 的 iWaveRx IQ 有沒有這個參數：antenna（沒有時一律兩支天線）、sample_rate_hz（沒有時一律 76.8 MS/s）。"""
    capture = getattr(getattr(module or iwave_rx, "Receiver", None), "capture_iq", None)
    try:
        return capture is not None and name in inspect.signature(capture).parameters
    except (TypeError, ValueError):
        return False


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


def drain_samples(sample_rate: int, settle_ms: float = RETUNE_SETTLE_MS, num_buffers: int = SYNC_NUM_BUFFERS,
                  buffer_size: int = SYNC_BUFFER_SIZE) -> int:
    """參數變更後要丟棄的樣本數：host ring backlog + settling，對齊 buffer。"""
    required = num_buffers * buffer_size + math.ceil(sample_rate * settle_ms / 1000.0)
    return -(-required // buffer_size) * buffer_size


def capture_samples(sample_rate: int, duration_ms: float) -> int:
    """擷取樣本數，對齊到 sync buffer 的整數倍（至少一個）。"""
    raw = int(sample_rate * duration_ms / 1000.0)
    return max(1, raw // SYNC_BUFFER_SIZE) * SYNC_BUFFER_SIZE


def stft_frames(duration_ms: float) -> int:
    """這段時間對應的 STFT frame 數（至少一個）。"""
    return max(1, round(duration_ms * STFT_RATE_HZ / 1000.0 / STFT_HOP))


def library_version() -> str:
    if _bladerf is None:
        return "unavailable"
    return _bladerf.version().describe


def uses_iwave(step: dict) -> bool:
    """這個步驟是不是走 iWaveRx 介面。"""
    return step["type"] == "decode" or "iwave" in (step.get("tune"), step.get("mode"))


def quick_channel(step: dict) -> int | None:
    """這個步驟要用哪個通道的 quick tune；不用 quick tune 時是 None。"""
    if "quick" not in (step.get("tune"), step.get("mode")):
        return None
    return STFT_RF_CHANNEL if step["type"] == "stft" else step["channel"]


def no_sweep_circuit(iwave: dict | None) -> bool:
    """影像確定沒有 sweep 電路（能力位元 0 是 0，例如原廠功能的影像）；讀不到能力位元時當作有。"""
    return iwave is not None and not iwave["caps"] & 1


def tx_problem(handle, iwave: dict | None, sweep: bool | None = None) -> str | None:
    """不能發射的原因；可以時是 None。

    sweep 是影像有沒有 sweep 電路，只在 libbladeRF 沒有 iWaveRx 介面（讀不到能力位元）時用到，不知道時是 None。
    """
    if not hasattr(handle, "sync_tx"):
        return "目前的 libbladeRF 沒有發射功能"
    if iwave is None and sweep is False:
        return None
    if iwave is None and sweep is None:
        return "目前的 libbladeRF 無法確認影像有沒有 TX 電路，請改用 iWaveRx 的 libbladeRF"
    if iwave is None or iwave["tx_removed"] or iwave["supported"] or iwave["image_stft"] or not no_sweep_circuit(iwave):     # 有 sweep 電路的影像都拿掉了 TX
        return "板子上的 FPGA 影像沒有 TX 電路，請載入「原廠功能（含 TX）」的影像"
    return None


def image_mismatch(iwave: dict) -> str | None:
    """影像與 libbladeRF 不是同一種時的說明；成對或無從判斷時是 None。"""
    if iwave["image_stft"] and not iwave["library_stft"]:
        return "板子上是 STFT 時頻圖影像，目前的 libbladeRF 不支援；請到「版本管理」改用時頻圖版的 libbladeRF，或載入其他影像"
    if iwave["image_stft"] and iwave["caps"] & fpga.CAP_ZC and not library_zc():
        return "板子上是 v1.0.4 以後的時頻圖版影像，目前的 libbladeRF 是較早的時頻圖版，不能搭配；請到「版本管理」改用同版本的 libbladeRF"
    # 沒有 sweep 電路的（原廠功能）影像不屬於任何一種，用哪一份 libbladeRF 都可以
    if not no_sweep_circuit(iwave) and not iwave["image_stft"] and iwave["library_stft"] and not iwave["library_wifi"]:
        return "目前的 libbladeRF 是時頻圖版，板子上不是 STFT 時頻圖影像；請到「版本管理」載入該影像，或改用其他 libbladeRF"
    return None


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

    _tx_channel: int | None = None      # 可能正開著的 TX；確定關掉後才清除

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
                f"開啟失敗（{type(exc).__name__}）。" + (
                    "FPGA 沒有回應，請到「版本管理」重新載入影像，或把板子的電源拔掉再接回" if type(exc).__name__ == "TimeoutError"
                    else "裝置可能正被其他程式使用，例如 bladeRF-cli")) from exc
        try:
            if self.handle.board_name != "bladerf2":
                raise DeviceError(f"只支援 bladeRF 2.0 micro，這片是 {self.handle.board_name}")
            if not self.handle.is_fpga_configured():
                raise DeviceError("這片板子沒有載入 FPGA 影像，請到「版本管理」選一個版本載入")
            self.handle.set_tuning_mode(_bladerf.TuningMode.Host)
            self._reset_rx_mux()
        except Exception:
            self.handle.close()
            raise
        self.serial = serial
        self._stream = dict(DEFAULT_STREAM)
        self._forget_rf_state()
        self._stream_channel: int | None = None
        self._stft_reader: stft_stream.FrameReader | None = None   # 目前的串流是 STFT 時才有
        self._stft_read_at = 0.0
        self._stft_input: int | None = None  # FPGA 的 STFT 目前接哪支天線；None 是不確定
        self._stft_db_offset = 0.0
        self._quick_tunes: dict[tuple[int, int], object] = {}
        self._grid_channels: set[int] = set()
        self._plan = None
        self._plan_key = None
        self._rx_buffer = bytearray(0)
        self._drain_buffer = bytearray(0)
        self._manual_gain: set[int] = set()  # 已設成手動增益的通道（每次都設要多 4 ms）
        self.last_stream_errors: dict[str, int] | None = None
        self._receiver = None
        self._receiver_lock = threading.Lock()  # cancel() 從別的執行緒呼叫，不能碰到已關閉的 Receiver
        self._iwave_streaming = False
        self._iwave_rate: int | None = None  # iWaveRx 目前實際使用的取樣率
        # v1.1.0 起的 libbladeRF 拿掉這個呼叫，改由 sweep_plan 自己重用 fastlock 槽位
        self._has_profile_sweep = hasattr(self.handle, "sweep_plan_profiles")
        self._has_sweep_plan = hasattr(self.handle, "sweep_plan")  # 時頻圖版的 libbladeRF 沒有任何 sweep
        self._iwave_info: dict | None = None
        self._sweep_circuit: bool | None = None   # 影像有沒有 sweep 電路；static_info() 才會查
        self._power: dict = {}
        self._power_at = -math.inf

    # ── 基本 ────────────────────────────────────────────────
    def _forget_rf_state(self) -> None:
        self._rf: dict[tuple[int, str], int] = {}
        self._needs_drain = True
        self._settle_ms = self._stream["settle_ms"]

    def _need_drain(self, kind: str = "settle_ms") -> None:
        """下次擷取前要丟棄舊樣本；穩定時間取所有待處理變更中最長的。"""
        self._needs_drain = True
        self._settle_ms = max(self._settle_ms, self._stream[kind])

    def set_stream_options(self, options: dict | None = None) -> None:
        """設定串流緩衝與穩定時間（``receive.STREAM_FIELDS``），沒給的用預設值。iWaveRx 自己管理這些，只影響其他接收模式。"""
        options = {**DEFAULT_STREAM, **(options or {})}
        if options != self._stream:
            self.release_rx()       # 下次使用時以新的設定重建
            self._stream = options
            self._needs_drain, self._settle_ms = True, options["settle_ms"]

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
        """停用 RX 通道（會 sync_deinit）並離開 iWaveRx，下次使用時重建。上次沒能關掉的 TX 也在這裡再關一次。"""
        self.stop_tx()
        self._close_receiver()
        if self._stream_channel is None:
            return
        channel, self._stream_channel = self._stream_channel, None
        reader, self._stft_reader = self._stft_reader, None
        if reader is not None:
            self._reset_rx_mux()
            self.handle.enable_module(_bladerf.CHANNEL_RX(0), False)
            if channel == 0:
                return
        self.handle.enable_module(_bladerf.CHANNEL_RX(channel), False)

    # ── iWaveRx ─────────────────────────────────────────────
    def open_iwave(self, timer):
        """取得 iWaveRx 的 Receiver；第一次呼叫會接手這片板子的 RX。"""
        if self._receiver is None:
            if iwave_rx is None:
                raise DeviceError("這版 libbladeRF 沒有 iWaveRx 介面，請改用 iWaveRx 的 libbladeRF")
            self.release_rx()
            with timer("切換到 iWaveRx"):
                try:
                    receiver = iwave_rx.Receiver(device=self.handle)
                except iwave_rx.IWaveRxError as exc:
                    raise DeviceError(f"無法使用 iWaveRx：{exc}") from exc
            with self._receiver_lock:
                self._receiver = receiver
            self._forget_shared_state()
        return self._receiver

    @contextmanager
    def _iwave(self, timer):
        """使用 Receiver 的一段；失敗時關掉它，硬體狀態不明，下次重新接手。"""
        receiver = self.open_iwave(timer)
        try:
            yield receiver
        except Exception:
            self._close_receiver()
            raise

    def _close_receiver(self) -> None:
        if self._receiver is None:
            return
        with self._receiver_lock:
            receiver, self._receiver = self._receiver, None
            receiver.close()
        self._iwave_streaming = False
        self._iwave_rate = None
        self._forget_shared_state()

    def _forget_shared_state(self) -> None:
        """兩種用法共用 fastlock 槽位、取樣率、增益與 LO，換手後先前的設定都不能沿用。"""
        self._clear_quick_tunes()
        self._plan = self._plan_key = None
        self._manual_gain.clear()
        self._forget_rf_state()

    def cancel(self) -> None:
        """讓進行中的解碼停留提早結束；可以從其他執行緒呼叫。時頻圖版沒有解碼，也沒有這個呼叫。"""
        with self._receiver_lock:
            cancel = getattr(self._receiver, "cancel", None)
            if cancel is not None:
                cancel()

    def iwave_info(self) -> dict | None:
        """影像的能力位元與 iWaveRx 支援的功能；讀不到時是 None。"""
        if iwave_rx is None:
            return None
        try:
            found = iwave_rx.check_fpga(self.handle)
        except iwave_rx.IWaveRxError as exc:
            logger.warning("check_fpga failed: %s", exc)
            return None
        caps = found.sweep_caps if hasattr(found, "sweep_caps") else found.caps  # 時頻圖版改了名稱
        supported = bool(found.supported)
        has_sweep = bool(getattr(found, "has_sweep", False))
        library = library_wifi_channels()
        # 位元 3 有兩種意義：位元 0（sweep 偵測器）是 0 時代表 STFT 影像，是 1 時代表第 2 個 Wi-Fi 頻道。
        # 位元 4 是第 3 個 Wi-Fi 頻道；[19:16] 在 sweep 影像是 FFT 點數的 log2，0 是欄位出現之前的 1024 點
        image_stft = caps & 0b1001 == 0b1000
        decode = supported and not image_stft and library > 0
        image = 1 + bool(caps & 1 << 3) + bool(caps & 1 << 4) if supported and not image_stft else 0
        log2_points = caps >> 16 & 15
        dual = decode and int(self.handle.get_fpga_size()) == 301
        info = {
            "supported": supported,
            "caps": caps,
            "tx_removed": bool(found.tx_removed),
            "image_stft": image_stft,
            "library_stft": library_stft(),
            # 各步驟類型能不能走 iWaveRx
            "iq": supported,
            "sweep": supported and has_sweep and hasattr(iwave_rx, "sweep_config"),
            "decode": decode,
            "stft": supported and image_stft and library_stft() and not (caps & fpga.CAP_ZC and not library_zc()),
            "fft_points": (1 << log2_points if log2_points else 1024) if has_sweep else None,
            "image_wifi": image,
            "library_wifi": library,
            "wifi_channels": min(image, library),
            "set_bandwidth": library_sets_iwave_bandwidth(),
            "stft_stream": library_keeps_stft_stream(),
            "iq_antenna": library_iq_option("antenna"),
            "iq_rate": library_iq_option("sample_rate_hz"),
            "iq_16bit": library_iq_16bit(),
            "bands": [name for name, band in DECODE_BANDS.items() if dual or not band["dual"]]
            if decode else [],
        }
        info["mismatch"] = image_mismatch(info)
        return info

    def check_steps(self, steps: list[dict]) -> None:
        """任務開始前先擋掉這片板子或這版 libbladeRF 做不到的步驟。

        Raises:
            ValueError: 訊息可直接顯示給使用者。
        """
        iwave = self._iwave_info
        for index, step in enumerate(steps):
            if not step["enabled"]:
                continue
            where = f"步驟 {index + 1}："
            if step["type"] == "transmit":
                problem = tx_problem(self.handle, iwave, self._sweep_circuit)
                if problem:
                    raise ValueError(f"{where}{problem}")
                continue
            if step["type"] == "sweep" and step["mode"] != "iwave" and not self._has_sweep_plan:
                raise ValueError(f"{where}這版 libbladeRF 沒有 sweep 功能（時頻圖版只有 IQ 與 STFT）")
            if step["type"] == "sweep" and iwave and iwave["image_stft"]:
                raise ValueError(f"{where}板子上是 STFT 時頻圖影像，沒有 sweep 功能")
            if step["type"] == "sweep" and (no_sweep_circuit(iwave) or self._sweep_circuit is False):
                raise ValueError(f"{where}板子上的 FPGA 影像沒有 sweep 電路")
            if step["type"] == "sweep" and step["mode"] == "quick" and not self._has_profile_sweep:
                raise ValueError(f"{where}這版 libbladeRF 沒有 quick tune sweep（已改由 sweep_plan 自動重用"
                                 "槽位），請改用 iWaveRx 或一般 sweep")
            if not uses_iwave(step) and step["type"] != "stft":  # STFT 不論哪種接收模式都要成對的時頻圖版
                continue
            if iwave is None:
                raise ValueError(f"{where}這版 libbladeRF 沒有 iWaveRx 介面，請用 run.sh --lib 指定 iWaveRx 的版本")
            if not iwave["supported"]:
                raise ValueError(f"{where}{iwave['mismatch'] or '目前載入的 FPGA 影像不支援 iWaveRx'}")
            if step["type"] == "record":
                if not (iwave["iq_16bit"] and iwave["iq_antenna"]):
                    raise ValueError(f"{where}錄製需要能只收一支天線、16 位元的 iWaveRx IQ，目前載入的 libbladeRF 沒有，"
                                     "請在「版本管理」改用較新的版本")
            elif not iwave[step["type"]]:
                name = {"sweep": "sweep", "decode": "解碼", "stft": "STFT 時頻圖"}[step["type"]]
                raise ValueError(f"{where}目前的 FPGA 影像與 libbladeRF 沒有{name}功能")
            if step["type"] == "stft":  # 頻寬是每次擷取自己的參數，沒有下面的限制
                continue
            if step.get("bandwidth_mhz", IWAVE_BW_MHZ) != IWAVE_BW_MHZ and not iwave["set_bandwidth"]:
                raise ValueError(f"{where}目前載入的 libbladeRF 不能改 iWaveRx 的頻寬，請設為 {IWAVE_BW_MHZ} MHz，"
                                 "或在「版本管理」改用較新的版本")
            if step["type"] == "iq" and step["antenna"] != BOTH_ANTENNAS and not iwave["iq_antenna"]:
                raise ValueError(f"{where}目前載入的 libbladeRF 的 iWaveRx IQ 只能兩支天線同時收，請選 RX1 + RX2，"
                                 "或在「版本管理」改用較新的版本")
            if step["type"] in ("iq", "record") and round(step["sample_rate_msps"] * 1e6) != IWAVE_RATE_HZ and not iwave["iq_rate"]:
                raise ValueError(f"{where}目前載入的 libbladeRF 的 iWaveRx IQ 只有 76.8 MS/s，請改選 76.8，"
                                 "或在「版本管理」改用較新的版本")
            if step["type"] != "decode":
                continue
            if step["band"] not in iwave["bands"]:
                raise ValueError(f"{where}{step['band']} 只有 xA9 的雙天線影像能用")
            count = len(step["wifi_channels"])
            if not DECODE_BANDS[step["band"]]["dual"] and count > iwave["wifi_channels"]:
                side = "FPGA 影像" if iwave["image_wifi"] < count else "libbladeRF"
                raise ValueError(f"{where}目前的 {side} 一次只能解 {iwave['wifi_channels']} 個 Wi-Fi 頻道")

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
        self._need_drain("gain_settle_ms" if name == "gain" else "settle_ms")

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
        info["quick_sweep"] = self._has_profile_sweep
        info["plan_sweep"] = self._has_sweep_plan
        info["iwave"] = self._iwave_info = self.iwave_info()
        sweep = info["sweep_circuit"] = self._find_sweep_circuit()
        info["tx_problem"] = tx_problem(handle, self._iwave_info, sweep)
        info["plan_sweep"] = info["plan_sweep"] and sweep is not False
        info["quick_sweep"] = info["quick_sweep"] and sweep is not False
        info["fpga_images"] = fpga.candidates(fpga.load_table(), info["fpga_size_kle"], info["iwave"], info["fpga"])
        info["image_kinds"] = fpga.kinds(self._iwave_info, info["fpga"], sweep)
        return info

    def _find_sweep_circuit(self) -> bool | None:
        """影像有沒有 sweep 電路；無法得知時是 None。FPGA 在裝置開著的期間不會換，所以只查一次。

        bladeRF2_sweep_ext 的 libbladeRF 沒有讀能力位元的函式，但規劃 sweep 時會先檢查它，再檢查取樣率。故意要求和目前
        不同的取樣率，就只會得到「不支援」（沒有電路）或「參數錯誤」（有電路），不會改動任何設定。
        """
        if self._iwave_info is not None:
            self._sweep_circuit = not no_sweep_circuit(self._iwave_info)
        elif iwave_rx is None and self._has_profile_sweep and self._sweep_circuit is None:
            ch = _bladerf.CHANNEL_RX(0)
            rate = 20_000_000 if self.handle.get_sample_rate(ch) != 20_000_000 else 30_000_000
            _bladerf.set_verbosity(_bladerf.libbladeRF.BLADERF_LOG_LEVEL_SILENT)     # 這裡的錯誤是預期的，不要印出來
            try:
                self.handle.sweep_plan_profiles(ch, [2_440_000_000], [_bladerf.ffi.new("struct bladerf_quick_tune *")],
                                                2_435_000_000, 2_445_000_000, sample_rate_hz=rate, usable_bandwidth_hz=10_000_000)
            except _bladerf.BladeRFError as exc:
                self._sweep_circuit = {"UnsupportedError": False, "InvalError": True}.get(type(exc).__name__)
            finally:
                _bladerf.set_verbosity(_bladerf.libbladeRF.BLADERF_LOG_LEVEL_INFO)
        return self._sweep_circuit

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
        data: dict = {"rfic_temp_c": self.handle.get_rfic_temperature(), "rx": [], **self._read_power()}
        for channel in range(2):
            ch = _bladerf.CHANNEL_RX(channel)
            data["rx"].append({
                "frequency_hz": self.handle.get_frequency(ch),
                # 超取樣模式下 libbladeRF 讀回的是兩倍，以實際設定的為準
                "sample_rate": self._iwave_rate or self.handle.get_sample_rate(ch),
                "bandwidth_hz": self.handle.get_bandwidth(ch),
                "gain_db": self.handle.get_gain(ch),
            })
        return data

    def _read_power(self) -> dict:
        if time.monotonic() - self._power_at >= POWER_INTERVAL_S:
            self._power_at = time.monotonic()
            try:
                self._power = {"power_w": float(self.handle.bus_power),
                               "power_source": {"DC_Barrel": "DC 插座", "USB_VBUS": "USB"}.get(
                                   self.handle.power_source.name)}
            except (AttributeError, _bladerf.BladeRFError) as exc:
                logger.debug("power monitor unavailable: %s", exc)
                self._power = {}
        return self._power

    # ── quick tune ─────────────────────────────────────────
    def _clear_quick_tunes(self) -> None:
        self._quick_tunes.clear()
        self._grid_channels.clear()

    def _capture_quick_tune(self, channel: int, frequency: int) -> None:
        self.handle.set_frequency(_bladerf.CHANNEL_RX(channel), frequency)
        self._quick_tunes[(channel, frequency)] = self.handle.get_quick_tune(_bladerf.CHANNEL_RX(channel))

    def ensure_quick_tunes(self, channel: int, extra_hz: list[int], timer) -> None:
        """確保格點（必須連續排在前面）與 extra_hz 都有 quick tune。"""
        grid = GRID_HZ if self._has_profile_sweep else ()  # 格點是給 quick sweep 用的
        if channel not in self._grid_channels:
            extra_hz = [*IQ_PRELOAD_HZ, *extra_hz]  # 第一次預載時一併載入 IQ 專用頻率
        missing = [f for f in dict.fromkeys(extra_hz)
                   if f not in grid and (channel, f) not in self._quick_tunes]
        if channel in self._grid_channels and not missing:
            return
        needed = len(missing) + (0 if channel in self._grid_channels else len(grid))
        if len(self._quick_tunes) + needed > PROFILE_SLOTS:
            self._clear_quick_tunes()
            missing = [f for f in dict.fromkeys([*IQ_PRELOAD_HZ, *extra_hz]) if f not in grid]
        self.release_rx()
        with timer("quick tune 預載"):
            # 預載本身會讓裝置上的一般 sweep plan 過期
            self._plan = self._plan_key = None
            if channel not in self._grid_channels:
                for frequency in grid:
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
        if any(map(uses_iwave, enabled)):
            if all(uses_iwave(s) or s["type"] == "wait" for s in enabled):
                self._prepare_iwave(enabled, timer)
            return  # 混用時每個循環都要換手，事先準備沒有用
        stft = next((s for s in enabled if s["type"] == "stft"), None)
        if stft is not None:  # 選天線會清掉 quick tune，要在預載之前
            self._select_stft_input(stft["channel"], timer)
        general = {_general_key(s) for s in enabled if s["type"] == "sweep" and s["mode"] == "plan"}
        quick: dict[int, list[int]] = {}
        for step in enabled:
            channel = quick_channel(step)
            if channel is not None:
                quick.setdefault(channel, []).extend(int(round(f * 1e6)) for f in step.get("freqs_mhz", ()))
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
            first = next(s for s in enabled if quick_channel(s) == channel)
            if first["type"] == "sweep":
                rate, bandwidth = QUICK_SWEEP_RATE, QUICK_SWEEP_BW
            else:
                rate = STFT_RATE_HZ if first["type"] == "stft" else int(round(first["sample_rate_msps"] * 1e6))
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

    def _tune(self, channel: int, frequency: int, sample_rate: int, bandwidth: int, gain_channel: int, gain: int,
              quick: bool, timer) -> None:
        """不經 iWaveRx 時的 RF 設定與換頻；只寫入有變動的值。"""
        with timer("設定 RF 參數"):
            self._apply(channel, "sample_rate", sample_rate)
            self._apply(channel, "bandwidth", bandwidth)
            self._apply(gain_channel, "gain", gain)
        if quick:
            self.ensure_quick_tunes(channel, [frequency], timer)
            # 預載可能清掉了 RF 快取；這些值硬體上沒變時重寫成本很低
            self._apply(channel, "sample_rate", sample_rate)
            self._apply(channel, "bandwidth", bandwidth)
            self._apply(gain_channel, "gain", gain)
        if self._rf.get((channel, "frequency")) == frequency:
            return
        with timer("換頻 (quick tune)" if quick else "換頻 (一般)"):
            if quick:
                self.handle.schedule_retune(_bladerf.CHANNEL_RX(channel), 0, frequency,
                                            self._quick_tunes[(channel, frequency)])
                self._rf.pop((1 - channel, "frequency"), None)
                self._rf[(channel, "frequency")] = frequency
                self._need_drain("quick_settle_ms")
            else:
                self._apply(channel, "frequency", frequency)

    # ── IQ ─────────────────────────────────────────────────
    def capture_iq(self, channel: int, frequency: int, sample_rate: int, bandwidth: int,
                   gain: int, num_samples: int, quick: bool, timer) -> np.ndarray:
        """擷取一段 IQ，回傳 int16 交錯 I/Q 的 view（下次擷取前有效）。"""
        self._close_receiver()
        if self._stream_channel not in (None, channel) or self._stft_reader is not None:
            self.release_rx()
        self._tune(channel, frequency, sample_rate, bandwidth, channel, gain, quick, timer)
        if self._stream_channel is None:
            with timer("建立串流"):
                self.handle.sync_config(
                    layout=_bladerf.ChannelLayout.RX_X1, fmt=_bladerf.Format.SC16_Q11,
                    num_buffers=self._stream["num_buffers"], buffer_size=self._stream["buffer_size"],
                    num_transfers=self._stream["num_transfers"], stream_timeout=self._stream["timeout_ms"])
                self.handle.enable_module(_bladerf.CHANNEL_RX(channel), True)
                self._stream_channel = channel
                self._need_drain()
        if self._needs_drain:
            with timer("丟棄舊樣本"):
                count = drain_samples(sample_rate, self._settle_ms, self._stream["num_buffers"],
                                      self._stream["buffer_size"])
                if len(self._drain_buffer) < count * 4:
                    self._drain_buffer = bytearray(count * 4)
                self.handle.sync_rx(self._drain_buffer, count, self._stream["timeout_ms"])
                self._needs_drain = False
                self._settle_ms = 0.0
        if len(self._rx_buffer) < num_samples * 4:
            self._rx_buffer = bytearray(num_samples * 4)
        with timer("IQ 擷取"):
            self.handle.sync_rx(self._rx_buffer, num_samples, self._stream["timeout_ms"])
        return np.frombuffer(self._rx_buffer, dtype=np.int16, count=num_samples * 2)

    @staticmethod
    def _set_iwave_bandwidth(receiver, bandwidth_mhz: float) -> None:
        if library_sets_iwave_bandwidth():  # 不能設的版本固定 56 MHz，check_steps() 已擋下其他值
            receiver.set_bandwidth(int(round(bandwidth_mhz * 1e6)))

    def capture_iq_iwave(self, frequency: int, bandwidth_mhz: float, gain: int, num_samples: int, timer,
                         antenna: int = BOTH_ANTENNAS, sample_rate: int = IWAVE_RATE_HZ):
        """iWaveRx 的 IQ：sample_rate 是 76.8 或 61.44 MS/s，antenna 是 0（RX1）、1（RX2）或 BOTH_ANTENNAS（兩支同一時刻）。

        回傳 (rx1, rx2, info)，(n, 2) 陣列；沒有收的天線是 None。新版 libbladeRF 只收一支時是 int16
        （12 位元），兩支時是 int8（USB 頻寬不夠兩支都用 16 位元），info.sample_bits 是 12 或 8；舊版一律 int8。
        """
        # 舊版 binding 沒有這些參數，預設值不傳；其他值已由 check_steps() 擋下
        options = {} if antenna == BOTH_ANTENNAS else {"antenna": iwave_rx.Antenna(antenna)}
        if sample_rate != IWAVE_RATE_HZ:
            options["sample_rate_hz"] = sample_rate
        with self._iwave(timer) as receiver:
            self._set_iwave_bandwidth(receiver, bandwidth_mhz)
            if not self._iwave_streaming:
                with timer("建立串流"):
                    receiver.begin_iq()
                self._iwave_streaming = True
            with timer("IQ 擷取（含換頻）"):
                capture = receiver.capture_iq(frequency, gain, num_samples, **options)
            self._iwave_rate = sample_rate
        return capture.rx1, capture.rx2, capture.info

    def record_iq(self, frequency: int, bandwidth_mhz: float, gain: int, num_samples: int, antenna: int,
                  take, put, should_stop, timer, sample_rate: int = IWAVE_RATE_HZ) -> None:
        """換到 frequency 後連續接收 num_samples 個 16 位元樣本，中間沒有空隙。

        take() 給一塊 (n, 2) int16 緩衝區，put(緩衝區, 樣本數, 第一個樣本的時戳) 交出去；掉樣本時時戳會跳。
        ``capture_iq`` 每次都要重新對時，兩次之間會漏，所以換頻與增益交給它，之後直接讀它開著的串流。
        """
        options = {} if sample_rate == IWAVE_RATE_HZ else {"sample_rate_hz": sample_rate}   # 舊版 binding 沒有這個參數
        with self._iwave(timer) as receiver:
            self._set_iwave_bandwidth(receiver, bandwidth_mhz)
            if not self._iwave_streaming:
                with timer("建立串流"):
                    receiver.begin_iq()
                self._iwave_streaming = True
            with timer("換頻"):
                receiver.capture_iq(frequency, gain, RECORD_TUNE_SAMPLES, antenna=iwave_rx.Antenna(antenna), **options)
            self._iwave_rate = sample_rate
            with timer("錄製"):
                self._record_stream(num_samples, sample_rate, take, put, should_stop)

    def record_iq_general(self, frequency: int, bandwidth_mhz: float, gain: int, num_samples: int, channel: int,
                          take, put, should_stop, timer, sample_rate: int) -> None:
        """和 ``record_iq`` 相同，但走一般 libbladeRF：任何影像都能用，取樣率 0.521–61.44 MS/s。"""
        self._close_receiver()
        self.release_rx()
        try:
            self._tune(channel, frequency, sample_rate, int(round(bandwidth_mhz * 1e6)), channel, gain, False, timer)
            with timer("建立串流"):
                self.handle.sync_config(layout=_bladerf.ChannelLayout.RX_X1, fmt=_bladerf.Format.SC16_Q11_META,
                                        stream_timeout=SYNC_TIMEOUT_MS, **RECORD_STREAM)
                self._stream_channel = channel      # 先記下，啟用失敗時 release_rx() 才會還原
                self.handle.enable_module(_bladerf.CHANNEL_RX(channel), True)
            with timer("丟棄舊樣本"):
                self._record_stream(math.ceil(sample_rate * self._stream["settle_ms"] / 1000), sample_rate, take,
                                    lambda buffer, count, timestamp: put(buffer, 0, timestamp), should_stop)
            with timer("錄製"):
                self._record_stream(num_samples, sample_rate, take, put, should_stop)
        finally:
            self.release_rx()       # 串流格式和 IQ 擷取不同，不能沿用
            self._need_drain()

    def _record_stream(self, num_samples: int, sample_rate: int, take, put, should_stop) -> None:
        """從已經開著、帶 metadata 的串流連續讀 num_samples 個樣本。"""
        meta = _bladerf.ffi.new("struct bladerf_metadata *")
        most = max(8192, int(sample_rate * RECORD_READ_S))
        left = num_samples
        while left > 0 and not should_stop():
            buffer = take()
            count = min(left, len(buffer), most)
            meta.flags = stft_stream.META_FLAG_RX_NOW
            self.handle.sync_rx(buffer[:count], count, SYNC_TIMEOUT_MS, meta)
            put(buffer, meta.actual_count, meta.timestamp)
            left -= meta.actual_count

    # ── 發射 ───────────────────────────────────────────────
    def transmit(self, channel: int, sample_rate: int, bandwidth_mhz: float, gain: int, runs, should_stop, timer, on_sent) -> None:
        """把樣本連續送到一個 TX 通道，直到送完或 should_stop()；返回或丟出例外之前一定先關掉 TX。

        runs 逐一給出 (頻率, ``transmit.Reader``)，換到下一個之前會關掉 TX、重新設定。on_sent(count) 在每次送出後呼叫。

        Raises:
            DeviceError: TX 沒有在收樣本（影像沒有 TX），或關不掉 TX。
        """
        self.release_rx()
        wide = sample_rate <= transmit.NORMAL_RATE_HZ
        options = transmit.stream_options(sample_rate)
        ch = _bladerf.CHANNEL_TX(channel)
        try:
            for frequency, reader in runs:
                with timer("設定發射"):
                    self._setup_tx(ch, frequency, sample_rate, int(round(bandwidth_mhz * 1e6)), gain)
                    self.handle.sync_config(layout=_bladerf.ChannelLayout.TX_X1,
                                            fmt=_bladerf.Format.SC16_Q11 if wide else _bladerf.Format.SC8_Q7,
                                            stream_timeout=TX_TIMEOUT_MS, **options)
                with timer("預先讀檔"):
                    reader.wait_ready(should_stop)
                if should_stop():
                    return
                with timer("發射"):
                    self._tx_channel = channel      # 先記下：啟用到一半失敗也要關
                    self.handle.enable_module(ch, True)
                    if not self._send(reader, options, wide, should_stop, on_sent):
                        return
                with timer("關閉發射"):
                    self.stop_tx()
                if should_stop():
                    return
        except _bladerf.BladeRFError as exc:
            if type(exc).__name__ == "TimeoutError":
                raise DeviceError("TX 沒有收走樣本（逾時），已停止發射。板子上的影像可能沒有 TX 電路，或 USB 連線有問題") from exc
            raise
        finally:
            try:
                self.stop_tx()
            finally:       # 關不掉時更要把增益降到最低
                self._restore_after_tx(ch, wide)

    def _setup_tx(self, ch: int, frequency: int, sample_rate: int, bandwidth: int, gain: int) -> None:
        """TX 關閉時設定 RF。超取樣模式下不能校正濾波器，所以頻率與頻寬先在一般模式設好，再切換。"""
        handle = self.handle
        fast = sample_rate > transmit.NORMAL_RATE_HZ
        handle.set_gain(ch, transmit.GAIN_RANGE_DB[0])
        handle.enable_feature(_bladerf.Feature.Default, True)
        handle.set_sample_rate(ch, transmit.NORMAL_RATE_HZ if fast else sample_rate)
        handle.set_frequency(ch, frequency)
        handle.set_bandwidth(ch, bandwidth)
        if fast:
            handle.enable_feature(_bladerf.Feature.Oversample, True)
            handle.set_sample_rate(ch, sample_rate)
        handle.set_gain(ch, gain)

    def _send(self, reader, options: dict, wide: bool, should_stop, on_sent) -> bool:
        """送完 reader 的樣本並等它們播完；中途停止時回傳 False。"""
        for data, count in reader:
            if should_stop():
                return False
            self.handle.sync_tx(data, len(data), TX_TIMEOUT_MS)
            on_sent(count)
        # sync_tx 只是放進佇列。再送一整圈的零：全部放得進去，表示前面的樣本都已經送到 FPGA
        silence = np.zeros((options["buffer_size"], 2), np.int16 if wide else np.int8)
        for _ in range(options["num_buffers"] + options["num_transfers"]):
            if should_stop():
                return False
            self.handle.sync_tx(silence, len(silence), TX_TIMEOUT_MS)
        return True

    def stop_tx(self) -> None:
        """立刻關掉 TX（還在佇列的樣本不會送出）；沒開過就不動作。

        Raises:
            DeviceError: 關不掉；下次 ``release_rx()`` 或 ``close()`` 會再試。
        """
        if self._tx_channel is None:
            return
        ch = _bladerf.CHANNEL_TX(self._tx_channel)
        for attempt in range(TX_OFF_ATTEMPTS):
            try:
                self.handle.enable_module(ch, False)
                self._tx_channel = None
                return
            except _bladerf.BladeRFError as exc:
                logger.error("cannot disable TX (attempt %d): %s", attempt + 1, exc)
                error = exc
        raise DeviceError("無法確認 TX 已經關閉，請立刻拔掉板子的電源") from error

    @property
    def tx_open(self) -> bool:
        """TX 正開著，或上次沒能確認關掉。"""
        return self._tx_channel is not None

    def _restore_after_tx(self, ch: int, wide: bool) -> None:
        """發射之後：增益降到最低，離開超取樣模式。取樣率與 RX 共用，先前的 RF 設定都不能沿用。"""
        self._forget_shared_state()
        try:
            self.handle.set_gain(ch, transmit.GAIN_RANGE_DB[0])
            self.handle.enable_feature(_bladerf.Feature.Default, True)
            if not wide:
                self.handle.set_sample_rate(ch, transmit.NORMAL_RATE_HZ)
        except _bladerf.BladeRFError as exc:
            logger.warning("cannot restore the RF settings after transmitting: %s", exc)

    # ── STFT ───────────────────────────────────────────────
    def capture_stft(self, frequency: int, channel: int, bandwidth_mhz: float, gain: int, frames: int, timer,
                     tune: str = "iwave"):
        """FPGA 算好的時頻圖，回傳 ``iwave_rx.StftCapture`` 或同欄位的 ``StftFrames``；途中遺失 frame 時是 None（這一筆沒有資料可用）。

        tune 是接收模式：iwave 交給 iWaveRx；quick 與 normal 自己開串流，換頻用 quick tune 或一般調頻。
        三種的串流都一直開著，只有不支援 begin_stft() 的 libbladeRF 用 iwave 時每次重開。
        """
        if tune != "iwave":
            try:
                return self._capture_stft_stream(frequency, channel, int(round(bandwidth_mhz * 1e6)), gain, frames,
                                                 tune == "quick", timer)
            except Exception:
                try:  # 串流狀態不明，下次重建
                    self.release_rx()
                except Exception as exc:
                    logger.warning("release after a failed STFT capture failed: %s", exc)
                raise
        bandwidth = None if bandwidth_mhz == IWAVE_BW_MHZ else int(round(bandwidth_mhz * 1e6))
        with self._iwave(timer) as receiver:
            self._stft_input = None        # 這裡可能換了天線
            self._iwave_streaming = False  # STFT 會自行結束 IQ 串流
            self._iwave_rate = STFT_RATE_HZ
            try:
                with timer("STFT 擷取（含換頻）"):
                    if library_keeps_stft_stream():
                        receiver.begin_stft()  # 已經開著時不做事；IQ 等其他功能會自行結束它
                    return receiver.capture_stft(frequency, frames=frames, gain_db=gain, channel=channel,
                                                 rf_bandwidth_hz=bandwidth)
            except iwave_rx.IWaveRxError as exc:
                if exc.code == iwave_rx.ErrorCode.LOST:
                    return None
                raise

    def _select_stft_input(self, channel: int, timer) -> None:
        """選 STFT 用哪支天線，並取得影像的 dB 換算常數。

        只有 iWaveRx 有這兩個功能，所以借它擷取一個 frame；選擇留在 FPGA，之後不必再做。
        """
        if self._stft_input == channel:
            return
        with self._iwave(timer) as receiver:
            self._iwave_streaming = False
            with timer("選擇 STFT 天線"):
                self._stft_db_offset = receiver.capture_stft(STFT_SELECT_HZ, frames=1, channel=channel).db_offset
        self._close_receiver()
        self._stft_input = channel

    def _open_stft_stream(self, channel: int) -> None:
        meta = _bladerf.ffi.new("struct bladerf_metadata *")

        def read_words(buffer: np.ndarray) -> int:
            meta.flags = stft_stream.META_FLAG_RX_NOW
            self.handle.sync_rx(buffer, buffer.size, self._stream["timeout_ms"], meta)
            return meta.actual_count

        self._stream_channel = channel   # 先記下，途中失敗時 release_rx() 才會還原
        self._stft_reader = stft_stream.FrameReader(read_words, stft_stream.frame_format((self._iwave_info or {}).get("caps", 0)))
        self.handle.set_rx_mux(stft_stream.RX_MUX_STFT)
        # RX2 要兩個接收通道都啟用；雙通道的串流啟用 RX1 就會兩個一起啟動
        layouts = _bladerf.ChannelLayout
        self.handle.sync_config(layout=layouts.RX_X2 if channel else layouts.RX_X1, fmt=_bladerf.Format.SC16_Q11_META,
                                stream_timeout=self._stream["timeout_ms"], **stft_stream.STREAM_CONFIG)
        self.handle.enable_module(_bladerf.CHANNEL_RX(0), True)

    def _timestamp(self) -> int:
        value = _bladerf.ffi.new("uint64_t *")
        _bladerf._check_error(_bladerf.libbladeRF.bladerf_get_timestamp(
            self.handle.dev[0], _bladerf.libbladeRF.BLADERF_RX, value))
        return int(value[0])

    def _capture_stft_stream(self, frequency: int, channel: int, bandwidth: int, gain: int, count: int, quick: bool,
                             timer) -> stft_stream.StftFrames | None:
        self._select_stft_input(channel, timer)
        self._close_receiver()
        if self._stream_channel is not None and (self._stft_reader is None or self._stream_channel != channel):
            self.release_rx()
        self._tune(STFT_RF_CHANNEL, frequency, STFT_RATE_HZ, bandwidth, channel, gain, quick, timer)
        if self._stream_channel is None:
            with timer("建立串流"):
                self._open_stft_stream(channel)
                self._need_drain()
        elif time.perf_counter() - self._stft_read_at > STFT_IDLE_S:
            self._need_drain()
        reader = self._stft_reader
        with timer("丟棄舊樣本"):   # frame 有時戳，指定從穩定之後開始收
            settle_ms = self._settle_ms if self._needs_drain else 0.0
            start = self._timestamp() + math.ceil(STFT_RATE_HZ * settle_ms / 1000.0)
            deadline = time.perf_counter() + settle_ms / 1000.0 + STFT_RECEIVE_TIMEOUT_S
            part = np.empty((0, reader.frame_words), np.uint32)
            while not len(part):
                if time.perf_counter() > deadline:
                    raise DeviceError(f"{STFT_RECEIVE_TIMEOUT_S:g} 秒內收不到完整的 STFT frame")
                part = reader.read(min(stft_stream.CHUNK_FRAMES, count))
                part = part[stft_stream.timestamps(part) >= start]
            self._needs_drain = False
            self._settle_ms = 0.0
        bins = np.empty((count, STFT_BINS), np.uint16)
        clip_count = np.empty(count, np.uint16)
        got, following = 0, int(part[0, 1])
        with timer("STFT 擷取"):
            while True:
                self._stft_read_at = time.perf_counter()
                if not len(part) or int(part[0, 1]) != following:
                    return None
                end = got + len(part)
                bins[got:end] = stft_stream.codes(part)
                clip_count[got:end] = stft_stream.clip_counts(part)
                following = (int(part[-1, 1]) + 1) & 0xFFFFFFFF
                got = end
                if got == count:
                    return stft_stream.StftFrames(bins, clip_count, self._stft_db_offset)
                part = reader.read(min(stft_stream.CHUNK_FRAMES, count - got))

    def _prepare_iwave(self, steps: list[dict], timer) -> None:
        """先接手 RX，並做完第一次才需要的校正：每種 sweep 的規劃（全頻段約 2.6 秒）與每種頻寬（約 65 ms）。"""
        sweeps = {(s["start_mhz"], s["stop_mhz"], s["dwell_us"], s["usable_bw_mhz"]): s
                  for s in steps if s["type"] == "sweep"}
        with self._iwave(timer) as receiver:
            for step in sweeps.values():
                with timer("sweep 規劃"):
                    self._run_sweep_iwave(receiver, step)
            for bandwidth in sorted({s["bandwidth_mhz"] for s in steps if "bandwidth_mhz" in s and s["type"] != "stft"}
                                    - {IWAVE_BW_MHZ}):
                with timer("校正頻寬"):
                    self._set_iwave_bandwidth(receiver, bandwidth)
                    receiver.begin_iq()
                    receiver.end_iq()

    # ── 解碼 ────────────────────────────────────────────────
    def decode(self, step: dict, on_event, timer):
        """一次解碼停留，回傳 ``iwave_rx.DecodeStats``；事件在停留期間送到 on_event。"""
        band = DECODE_BANDS[step["band"]]
        band_id, channels = band["id"], step["wifi_channels"]
        options = {"dsss": step["dsss"], "ofdm": step["ofdm"], "dji_decode": step["dji"],
                   "antenna": iwave_rx.Antenna(step["channel"]), "gain_db": step["gain_db"],
                   "dwell_ms": step["dwell_ms"],
                   "wifi_shift": step["wifi_shift"], "ofdm_shift": step["ofdm_shift"]}
        if not step["dji"]:
            options["dji_mask"] = 0
        if step["band"] in LEGACY_BANDS and not hasattr(iwave_rx.Band, "B5G1"):
            band_id, numbers = LEGACY_BANDS[step["band"]]
            channels = [numbers[band["wifi"].index(c)] for c in channels]
            options["centre_hz"] = int(band["centre_mhz"] * 1e6)
            on_event = _renumber(on_event, dict(zip(numbers, band["wifi"])))
        if band["dual"]:
            options["wifi_mask"] = sum(1 << band["wifi"].index(c) for c in channels)
        else:
            names = ("wifi_channel", "wifi_channel2", "wifi_channel3")
            options.update(zip(names, channels))
        config = iwave_rx.decode_config(iwave_rx.Band(band_id), **options)
        try:
            with self._iwave(timer) as receiver:
                self._iwave_streaming = False  # 解碼會自行結束 IQ 串流
                self._iwave_rate = iwave_rx.RATE_IQ_HZ
                self._set_iwave_bandwidth(receiver, step["bandwidth_mhz"])
                return receiver.decode(config, on_event).stats
        except iwave_rx.IWaveRxError as exc:
            if exc.code == iwave_rx.ErrorCode.NO_DETECTOR:
                raise DeviceError("FPGA 沒有送出偵測器資料：目前的影像沒有解碼區塊") from exc
            if exc.code == iwave_rx.ErrorCode.UNSUPPORTED:
                raise DeviceError("目前的 FPGA 影像不支援這組解碼設定") from exc
            raise

    # ── Sweep ──────────────────────────────────────────────
    def _run_sweep_iwave(self, receiver, params: dict):
        start_hz, stop_hz = (int(round(params[k] * 1e6)) for k in ("start_mhz", "stop_mhz"))
        usable = int(params["usable_bw_mhz"] * 1e6)
        dwell_us = int(round(params["dwell_us"]))
        steps = math.ceil((stop_hz - start_hz) / usable) + 1
        config = iwave_rx.sweep_config(
            gain_db=int(params["gain_db"]), dwell_us=dwell_us, usable_bandwidth_hz=usable,
            # 預設 3 秒只夠短 dwell；兩個通道各停留一次，另留換頻時間
            timeout_ms=3000 + math.ceil(steps * 2 * dwell_us / 1000))
        self._iwave_streaming = False  # sweep 會自行結束 IQ 串流
        self._iwave_rate = iwave_rx.RATE_SWEEP_HZ
        return receiver.sweep([(start_hz, stop_hz)], config)

    def _sweep_iwave(self, params: dict, timer, should_stop):
        self.last_stream_errors = None
        for done in range(params["sweeps"]):
            if should_stop():
                return
            with self._iwave(timer) as receiver, timer("sweep 接收" if done else "sweep 首次接收"):
                result = self._run_sweep_iwave(receiver, params)
            trace = result.segments[0]
            flags = result.status_flags & ~SWEEP_SPUR_CAL_APPLIED
            yield {
                "avg": trace.mean_dbfs[params["channel"]],
                "max": trace.max_dbfs[params["channel"]],
                "start_hz": float(trace.first_bin_hz),
                "bin_hz": float(trace.bin_width_hz),
                "flags": int(flags),
                "steps": int(result.step_count),
                "completed_steps": None,  # iWaveRx 以旗標回報缺少的步進
                "ok": not flags & SWEEP_DATA_FLAGS,
            }

    def sweep(self, params: dict, timer, should_stop):
        """執行一個 sweep 步驟，每掃完一次 yield 一筆結果。

        yield 的 ``avg`` / ``max`` 是下次掃描會被覆寫的 view。
        """
        if params["mode"] == "iwave":
            yield from self._sweep_iwave(params, timer, should_stop)
            return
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
                flags = result.status_flags & ~SWEEP_SPUR_CAL_APPLIED
                yield {
                    "avg": values[:bins],
                    "max": values[bins:2 * bins],
                    "start_hz": float(plan.output_start_freq_hz),
                    "bin_hz": float(plan.bin_width_hz),
                    "flags": int(flags),
                    "steps": int(plan.step_count),
                    "completed_steps": int(result.completed_steps),
                    "ok": not flags & SWEEP_DATA_FLAGS and result.completed_steps == plan.step_count,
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
