"""把錄下的 IQ 重新送進解碼流程：軟體版偵測器 → libbladeRF 的主機解碼，可先疊加雜訊。

工作分成一塊一塊交給多個程序（Python 的執行緒受 GIL 限制，numpy 這種小運算不會變快）。各程序自己載入 libbladeRF，
所以可以用和 Monitor 不同的版本解碼：板子是時頻圖版影像時，Monitor 用的 libbladeRF 沒有解碼功能，錄下的檔案仍然解得開。

``python -m bladerf_monitor.replay`` 是工作程序的入口：從 stdin 讀 pickle 的工作，結果寫到 stdout。
"""

from __future__ import annotations

import contextlib
import os
import pickle
import queue
import struct
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import detector, dsp, library, noise
from .recording import CLIP_LEVEL, RATE_HZ

ROOT = Path(__file__).resolve().parent.parent
BLOCK = int(0.025 * RATE_HZ) // detector.ALIGN * detector.ALIGN
VIEW_FFT = 512                       # 瀑布圖的頻率格數

# 每個中心頻率可以收的 DJI 通道與 Wi-Fi 頻道；2.4 與 2.4v 的中心相同，錄一次就涵蓋兩種配置的通道。
# 5786.5 是 5.8v 以前的中心，留著才能回放那時錄的檔案
RECEIVERS = {
    2437.0: {"dji": (2414.5, 2429.5, 2444.5, 2459.5), "wifi": {c: 2407.0 + 5 * c for c in range(1, 12)}, "dsss": True},
    5765.0: {"dji": (5756.5, 5776.5, 5796.5), "wifi": {c: 5000.0 + 5 * c for c in (149, 153, 157)}, "dsss": False},
    5786.5: {"dji": (5776.5, 5796.5, 5816.5), "wifi": {c: 5000.0 + 5 * c for c in (153, 157, 161)}, "dsss": False},
    5806.5: {"dji": (5796.5, 5816.5, 5836.5), "wifi": {c: 5000.0 + 5 * c for c in (157, 161, 165)}, "dsss": False},
    5200.0: {"dji": (), "wifi": {c: 5000.0 + 5 * c for c in (36, 40, 44)}, "dsss": False},
    5221.5: {"dji": (), "wifi": {c: 5000.0 + 5 * c for c in (40, 44, 48)}, "dsss": False},
}


def receivers(centre_mhz: float, decode: dict) -> list[detector.Receiver]:
    """這個中心頻率要開的接收器。decode 有 dji、dsss、ofdm、wifi_channels 與 ofdm_shift；不在頻段內的頻道略過。"""
    plan = RECEIVERS.get(centre_mhz)
    if plan is None:
        return []
    out = [detector.Receiver("dji", i, mhz, centre_mhz) for i, mhz in enumerate(plan["dji"])] if decode["dji"] else []
    dsss = decode["dsss"] and plan["dsss"]
    if dsss or decode["ofdm"]:
        out += [detector.Receiver("wifi", c, plan["wifi"][c], centre_mhz, dsss=dsss, ofdm=decode["ofdm"],
                                  ofdm_shift=decode.get("ofdm_shift", detector.OFDM_SHIFT))
                for c in decode["wifi_channels"] if c in plan["wifi"]]
    return out


@dataclass
class Task:
    """一塊 IQ 的工作；位置都是樣本。"""
    path: str
    segment: int
    offset: int                      # 段落在檔案內的起點
    read: tuple[int, int]            # 段落內要讀的範圍
    own: tuple[int, int]             # 段落內這一塊負責的範圍
    group: tuple[float, int]         # (中心頻率, 增益)
    receivers: list = field(default_factory=list)
    recipe: dict | None = None       # noise.plan() 的結果
    floor: np.ndarray | None = None  # 給了就量每個封包的 SNR
    rows: int = 0                    # 要幾列瀑布圖
    output: tuple[str, int] | None = None   # 處理後的 IQ 寫到（檔案, 樣本位置）


@dataclass
class Packet:
    """一個偵測結果，內容已經解碼；沒有帶 IQ。"""
    phy: str
    channel: int
    order: tuple
    start: int
    end: int
    time_s: float
    decoded: bool = False
    complete: bool = True            # 視窗在錄製結束前收完
    target: str = ""                 # dji:<識別碼>、odid:<位址>；一般 Wi-Fi 是空字串
    snr_db: float | None = None
    level_dbfs: float | None = None  # 訊號本身的強度，同頻寬的雜訊已扣掉
    peak_dbfs: float | None = None   # I 或 Q 最大的絕對值；0 就是碰到滿刻度
    clip_pct: float | None = None
    gain_db: int = 0
    detail: dict = field(default_factory=dict)


# ── 一塊的處理（在工作程序內） ─────────────────────────────
def _measure(packet: Packet, raw: np.ndarray, start: int, count: int, offset_hz: float, width_hz: float, floor: np.ndarray) -> None:
    """量封包的強度與 SNR（對同頻寬雜訊的比），封包內容本身含有的雜訊已扣掉。"""
    part = raw[max(0, start):max(0, start) + count]
    if len(part) < noise.BINS:
        return
    quiet = noise.band_power(floor, offset_hz, width_hz)
    signal = max(noise.band_power(noise.power_bins(part), offset_hz, width_hz) - quiet, quiet * 1e-3, 1e-9)
    largest = np.abs(part.astype(np.int32)).max(axis=1)
    packet.snr_db = 10 * float(np.log10(signal / max(quiet, 1e-9)))
    packet.level_dbfs = 10 * float(np.log10(signal / dsp.FULL_SCALE ** 2))
    packet.peak_dbfs = 20 * float(np.log10(max(int(largest.max()), 1) / dsp.FULL_SCALE))
    packet.clip_pct = float(np.mean(largest >= CLIP_LEVEL)) * 100


def _decode(item, api) -> Packet:
    from .decode import DJI_MIN_SCORE, _dji_id, describe_frame, plain

    packet = Packet(item.phy, item.channel, item.order, item.start, item.end, item.time_s)
    psdu = item.psdu
    if item.phy == "dji":
        result = api.dji_decode_window(item.window)
        packet.decoded = bool(result.crc24_ok)
        packet.detail = {"valid": bool(result.valid), "crc16_ok": bool(result.crc16_ok), "score": float(result.zc600_score),
                         "aircraft_id": result.aircraft_id, "cfo_hz": plain(float(result.cfo_hz)),
                         "turbo_iterations": int(result.turbo_iterations), "noise": not result.crc24_ok and result.zc600_score < DJI_MIN_SCORE}
        if packet.decoded:
            packet.target = f"dji:{_dji_id(packet.detail)[0]}"
        return packet
    if item.phy == "ofdm":
        if item.window is None:
            packet.complete = False
            return packet
        if api.ofdm_window_is_short(item.window):        # 控制 frame，即時解碼時也略過
            packet.detail = {"code": "short"}
            return packet
        result = api.ofdm_decode_window(item.window)
        packet.detail = {"code": result.code.name.lower(), "rate_mbps": result.rate_mbps}
        psdu = result.psdu
    if psdu is None:
        return packet
    packet.decoded = True
    record = api.odid_parse_psdu(psdu)
    packet.detail.update(describe_frame(psdu), odid=plain(record) if record is not None else None)
    if record is not None:
        packet.target = f"odid:{packet.detail['source']}"
    return packet


# 量強度與 SNR 的範圍：封包在接收器自己的樣本位置 → 76.8 MS/s 的（起點, 長度）
def _extent(item) -> tuple[int, int, float]:
    if item.phy == "dji":        # 視窗前有 256 點的餘裕；封包長 9 個符號，約 0.64 ms
        return round(item.time_s * RATE_HZ) + detector.DJI_PRE * 5, 9600 * 5, 15.36e6
    if item.phy == "dsss":       # SFD 結束往前 144 個符號是封包開頭
        return round((item.time_s - 144e-6) * RATE_HZ), round((144 + item.end - item.start) * 76.8), 20e6
    return round(item.time_s * RATE_HZ) + 80 * 3, 7680, 20e6      # 前 100 µs；更短的是控制 frame


def _view(raw: np.ndarray, rows: int) -> np.ndarray:
    """每列取一段時間內各頻率的最大功率，短封包才看得到。"""
    count = len(raw) // VIEW_FFT
    line = raw[:count * VIEW_FFT].astype(np.float32).reshape(-1).view(np.complex64).reshape(count, VIEW_FFT)
    spectrum = np.fft.fft(line * _HANN, axis=1)
    power = np.fft.fftshift(spectrum.real ** 2 + spectrum.imag ** 2, axes=1) * _HANN_SCALE
    edges = np.arange(rows) * count // rows
    return np.maximum.reduceat(power, edges, axis=0).astype(np.float32)


_HANN = np.hanning(VIEW_FFT).astype(np.float32)
_HANN_SCALE = np.float32(1 / (_HANN.sum() * dsp.FULL_SCALE) ** 2)


def process(task: Task, api) -> dict:
    """讀一塊、疊加雜訊、偵測並解碼。"""
    data = np.memmap(task.path, np.int16, "r").reshape(-1, 2)
    start, stop = task.read
    raw = np.array(data[task.offset + start:task.offset + stop])
    clipped = 0
    if task.recipe is not None:
        raw, clipped = noise.apply(raw, task.offset + start, task.group, task.recipe)
    mine = raw[task.own[0] - start:task.own[1] - start]
    if task.output is not None:
        path, at = task.output
        with open(path, "r+b") as file:
            file.seek(at * 4)
            file.write(mine.tobytes())
    out = {"packets": [], "counts": {}, "view": None}
    sampled = mine[::64].astype(np.int32)
    out["power"], out["sampled"] = float(np.sum(sampled * sampled)), len(sampled)
    out["clipped"] = max(clipped, 64 * int(np.count_nonzero(np.abs(sampled).max(axis=1) >= 2047)) if len(sampled) else 0)
    if task.rows:
        out["view"] = _view(mine, task.rows)
    if not task.receivers:
        return out
    found, out["counts"] = detector.scan_block(raw, start, task.own, task.receivers)
    places = {("dji" if r.kind == "dji" else "wifi", r.channel): (r.mhz - r.centre_mhz) * 1e6 for r in task.receivers}
    for item in found:
        packet = _decode(item, api)
        packet.gain_db = task.group[1]
        if task.floor is not None and (packet.decoded or item.phy == "dji"):
            at, count, width = _extent(item)
            _measure(packet, raw, at - start, count, places[("dji" if item.phy == "dji" else "wifi", item.channel)],
                     width, task.floor)
        out["packets"].append(packet)
    return out


# ── 工作程序 ─────────────────────────────────────────────
def _send(stream, value) -> None:
    data = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    stream.write(struct.pack("<Q", len(data)) + data)
    stream.flush()


def _receive(stream):
    head = stream.read(8)
    if len(head) < 8:
        raise EOFError
    return pickle.loads(stream.read(struct.unpack("<Q", head)[0]))


def worker_main() -> None:
    results = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                    # 函式庫印出的訊息不能混進結果
    from . import device
    api = device.iwave_rx
    ready = hasattr(api, "dji_decode_window") and hasattr(api, "ofdm_decode_window")
    _send(results, {"version": device.library_version(), "path": device.library_path(), "decode": ready})
    while True:
        try:
            task = _receive(sys.stdin.buffer)
        except EOFError:
            return
        try:
            reply = ("ok", process(task, api))
        except Exception as exc:
            reply = ("error", f"{type(exc).__name__}: {exc}")
        _send(results, reply)


def worker_count() -> int:
    """瓶頸在記憶體頻寬，超過實體核心數不會更快；同時留一半給其他程式。"""
    return max(1, (os.cpu_count() or 4) // 2)


class Workers:
    """一組工作程序，都載入 prefix 那一份 libbladeRF。用完要 ``close()``。"""

    def __init__(self, count: int, prefix: str):
        env = library.environment(prefix)
        env.update({name: "1" for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")})
        # 每塊都會反覆配置幾十 MB 的陣列；留著重複使用，不要每次還給系統再要回來
        env.update(MALLOC_MMAP_MAX_="0", MALLOC_TRIM_THRESHOLD_=str(1 << 32), MALLOC_TOP_PAD_=str(1 << 26))
        self._processes = [subprocess.Popen([sys.executable, "-m", "bladerf_monitor.replay"], cwd=ROOT, env=env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(count)]
        try:
            self.info = [_receive(p.stdout) for p in self._processes][0]
        except EOFError as exc:
            self.close()
            raise RuntimeError("回放的工作程序無法啟動，請看終端機的訊息") from exc

    def run(self, tasks, should_stop=lambda: False):
        """依工作的順序逐一產生結果；要求停止後提早結束。

        Raises:
            RuntimeError: 某一塊處理失敗。
        """
        tasks = list(tasks)
        todo = iter(enumerate(tasks))
        lock = threading.Lock()
        done: queue.Queue = queue.Queue()
        halt = threading.Event()

        def feed(process):
            while not halt.is_set():
                with lock:
                    number, task = next(todo, (None, None))
                if task is None:
                    return
                try:
                    _send(process.stdin, task)
                    done.put((number, _receive(process.stdout)))
                except (OSError, EOFError):
                    done.put((number, ("error", "工作程序意外結束")))
                    return

        threads = [threading.Thread(target=feed, args=(p,), daemon=True) for p in self._processes]
        for thread in threads:
            thread.start()
        waiting: dict[int, dict] = {}
        try:
            for wanted in range(len(tasks)):
                while wanted not in waiting:
                    if should_stop():
                        return
                    with contextlib.suppress(queue.Empty):
                        number, (state, value) = done.get(timeout=0.2)
                        if state == "error":
                            raise RuntimeError(f"回放失敗：{value}")
                        waiting[number] = value
                yield waiting.pop(wanted)
        finally:
            halt.set()
            for thread in threads:
                thread.join()

    def close(self) -> None:
        for process in self._processes:
            process.kill()
            process.wait()
            process.stdin.close()
            process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def split(meta: dict, path: Path, **common) -> list[Task]:
    """整筆錄製切成一塊一塊的工作。"""
    out = []
    for number, segment in enumerate(meta["segments"]):
        for start, stop, own in detector.blocks(segment["samples"], BLOCK):
            out.append(Task(str(path), number, segment["offset"], (start, stop), own,
                            (segment["centre_mhz"], segment["gain_db"]), **common))
    return out


class Collector:
    """依序收各塊的結果，套用「忙碌中略過」的規則。"""

    def __init__(self) -> None:
        self._order = detector.Sequencer()
        self._segment = -1
        self._kept: list[tuple] = []        # 解出的 DSSS RID：（段落, 頻道, 時間）
        self._other: list[tuple] = []       # 同上，但被「忙碌中略過」

    def accept(self, task: Task, result: dict) -> list[Packet]:
        if task.segment != self._segment:
            self._segment, self._order = task.segment, detector.Sequencer()
        out = self._order.accept(result["packets"])
        kept = {id(p) for p in out}
        for p in result["packets"]:
            if p.phy == "dsss" and p.detail.get("odid") is not None:
                (self._kept if id(p) in kept else self._other).append((task.segment, p.channel, p.time_s))
        return out

    def rid_missed(self) -> int:
        """訊號夠好、FPGA 卻沒解出的 DSSS RID：偵測器停在先找到 SFD 的取樣相位，那個相位解不開，別的相位可以。"""
        missed = 0
        last = None
        kept = set(self._kept)
        for segment, channel, at in sorted(kept | set(self._other)):
            place = (segment, channel, at)
            if last is None or last[0][:2] != place[:2] or at - last[0][2] > 50e-6:      # 同一個 frame 的各個相位相差不到 2 µs
                missed += last is not None and not last[1]
                last = (place, False)
            last = (last[0], last[1] or place in kept)
        return missed + (last is not None and not last[1])


def encode_view(power: np.ndarray) -> str:
    return dsp.quantize_db(10 * np.log10(power + 1e-20))


if __name__ == "__main__":
    from bladerf_monitor import replay   # 用正式的模組名稱，結果內的類別主程序才認得

    replay.worker_main()
