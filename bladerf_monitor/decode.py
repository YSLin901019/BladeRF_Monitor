"""Wi-Fi / DJI 解碼步驟：接收配置、計數累計與解出的 frame（不碰硬體）。"""

from __future__ import annotations

import dataclasses
import enum
import math
import threading
import time
from collections import deque

# 解碼偵測器的接收配置（iWaveRx.h 的 enum iwave_rx_band）。一般配置同時能聽幾個 Wi-Fi 頻道
# 要看影像；dual 是 xA9 雙天線影像才有的配置，每支天線各有一組偵測器。
DECODE_BANDS: dict[str, dict] = {
    "2.4": {"id": 0, "centre_mhz": 2437.0, "wifi": list(range(1, 12)), "dsss": True, "gain_db": 30,
            "dji_mhz": [2414.5, 2429.5, 2444.5], "dual": False},
    "2.4v": {"id": 1, "centre_mhz": 2437.0, "wifi": list(range(1, 12)), "dsss": True, "gain_db": 30,
             "dji_mhz": [2429.5, 2444.5, 2459.5], "dual": False},
    "5.8": {"id": 2, "centre_mhz": 5765.0, "wifi": [149, 153, 157], "dsss": False, "gain_db": 35,
            "dji_mhz": [5756.5, 5776.5, 5796.5], "dual": False},
    "5.8v": {"id": 3, "centre_mhz": 5806.5, "wifi": [157, 161, 165], "dsss": False, "gain_db": 35,
             "dji_mhz": [5796.5, 5816.5, 5836.5], "dual": False},
    # 5.1 GHz 沒有已知的 DJI DroneID 頻率，只收 Wi-Fi
    "5.1": {"id": 6, "centre_mhz": 5200.0, "wifi": [36, 40, 44], "dsss": False, "gain_db": 35,
            "dji_mhz": [], "dual": False},
    "5.1v": {"id": 7, "centre_mhz": 5221.5, "wifi": [40, 44, 48], "dsss": False, "gain_db": 35,
             "dji_mhz": [], "dual": False},
    "2.4all": {"id": 4, "centre_mhz": 2437.0, "wifi": [1, 6, 11], "dsss": True, "gain_db": 30,
               "dji_mhz": None, "dual": True},
    "5.8all": {"id": 5, "centre_mhz": 5786.5, "wifi": [153, 157, 161], "dsss": False, "gain_db": 35,
               "dji_mhz": None, "dual": True},
}
# 較舊的 libbladeRF（v1.4.0 正式版以前）5.8v 的中心是 5786.5、也沒有 5.1 GHz。FPGA 只固定各頻道與中心的差，
# 所以用同樣排列的配置、改中心頻率，收到的頻道相同：(配置, 它的 Wi-Fi 頻道編號，依序對應上面的 wifi)
LEGACY_BANDS = {"5.8v": (3, [153, 157, 161]), "5.1": (2, [149, 153, 157]), "5.1v": (3, [153, 157, 161])}
MAX_WIFI_CHANNELS = 3
BOTH_ANTENNAS = 2

FRAME_LIMIT = 300  # 保留最近幾筆解出的 frame
TARGET_LIMIT = 100  # 超過時移除最久沒收到的目標
# 收聽這麼久都沒收到就當作消失。實測持續發送的目標，間隔 95% 在 4 秒內，偶爾超過 8 秒
TARGET_LOST_S = 10.0
# 內容解不開的 DJI 封包，同步符號（ZC600）的相關分數低於這個值就當成 FPGA 誤觸發，不列為目標。
# 實測誤觸發約 0.1、純雜訊 500 個視窗最高 0.262，空中收到的弱封包在 0.28 以上
DJI_MIN_SCORE = 0.27

# 每架 DJI 固定每 0.64 秒送一次，相位因機而異，沒有識別碼時靠它分辨。
# 實測 88 次停留的時間基準誤差在 ±4 ms 內
DJI_PERIOD_S = 0.64
DJI_PHASE_TOLERANCE_S = 0.015
DJI_PENDING_LIMIT = 50  # 還沒等到第二筆的封包最多留幾個
DJI_SHARED_KEY = "dji:"  # 分不出是哪一架的封包合併在這一列

DJI_ENCRYPTED = ("INFP", "CRYP")  # 加密的 DJI 封包種類，同一架會輪流送

_MGMT_SUBTYPES = {0: "Association Request", 1: "Association Response", 2: "Reassociation Request",
                  3: "Reassociation Response", 4: "Probe Request", 5: "Probe Response", 8: "Beacon",
                  9: "ATIM", 10: "Disassociation", 11: "Authentication", 12: "Deauthentication",
                  13: "Action", 14: "Action No Ack"}
# 固定欄位之後才是 IE：beacon 與 probe response 有 12 位元組，probe request 沒有
_IE_OFFSET = {4: 24, 5: 36, 8: 36}


def describe_frame(psdu: bytes) -> dict:
    """802.11 MAC 標頭的摘要：種類、位址與 SSID。"""
    out = {"length": len(psdu), "kind": None, "source": None, "bssid": None, "ssid": None}
    if len(psdu) < 24:
        return out
    kind, subtype = psdu[0] >> 2 & 3, psdu[0] >> 4
    out["kind"] = _MGMT_SUBTYPES.get(subtype, f"管理 frame {subtype}") if kind == 0 else \
        {1: "控制 frame", 2: "資料 frame"}.get(kind, "其他 frame")
    out["source"], out["bssid"] = psdu[10:16].hex(":"), psdu[16:22].hex(":")
    offset = _IE_OFFSET.get(subtype) if kind == 0 else None
    while offset is not None and offset + 2 <= len(psdu) - 4:  # 最後 4 位元組是 FCS
        tag, size = psdu[offset], psdu[offset + 1]
        if tag == 0:
            name = psdu[offset + 2:offset + 2 + size]
            out["ssid"] = name.decode("utf-8", "replace") if any(name) else ""
            break
        offset += 2 + size
    return out


def plain(value):
    """iwave_rx 的 dataclass 轉成可序列化的 dict；NaN（發射端標示未知）變成 None。"""
    if dataclasses.is_dataclass(value):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Flag):
        return [m.name.lower() for m in type(value) if m in value]
    if isinstance(value, enum.Enum):
        return value.name.lower()
    if isinstance(value, bytes):
        return value.hex(":") if len(value) == 6 else value.hex()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _counter_rows(step: dict, statuses: dict) -> tuple[list[dict], list[dict]]:
    """把各接收器最後的 FPGA 計數整理成每個 Wi-Fi 頻道一列與每個 DJI 通道一列。"""
    wifi: dict[tuple, dict] = {}
    dji = []
    for status in statuses.values():
        source, antenna = status.source.name, int(status.antenna)
        if source == "DJI":
            if step["dji"]:
                dji.append({"channel": status.dji_channel, "mhz": status.channel_hz / 1e6, "antenna": antenna,
                            "cp": status.a, "zc": status.b, "dropped": status.c})
            continue
        name = "dsss" if source == "WIFI_DSSS" else "ofdm"
        if not step[name] or status.wifi_channel not in step["wifi_channels"]:
            continue
        row = wifi.setdefault((status.wifi_channel, antenna),
                              {"channel": status.wifi_channel, "antenna": antenna})
        names = ("sfd", "fcs_ok", "odid") if name == "dsss" else ("preambles", "windows", "overflow")
        row[name] = dict(zip(names, (status.a, status.b, status.c)))
    order = {c: i for i, c in enumerate(step["wifi_channels"])}
    return (sorted(wifi.values(), key=lambda r: (order[r["channel"]], r["antenna"])),
            sorted(dji, key=lambda r: (r["channel"], r["antenna"])))


def _accumulate(total: dict, new: dict) -> None:
    for key, value in new.items():
        if isinstance(value, dict):
            _accumulate(total.setdefault(key, {}), value)
        elif key in ("channel", "antenna", "mhz"):
            total[key] = value
        else:
            total[key] = total.get(key, 0) + value


class DecodeCollector:
    """收一次停留的事件，結束後整理成一筆結果。"""

    def __init__(self, step: dict):
        self.step = step
        self.frames: list[dict] = []
        self._statuses: dict[tuple, object] = {}
        self._start = math.inf  # 停留開始的時刻：每個事件送到時已晚了一段，取最早的估計

    def on_event(self, event) -> None:
        kind = type(event).__name__
        now = time.time()
        self._start = min(self._start, now - event.time_s)
        if kind == "Status":
            self._statuses[(event.source, event.dji_channel, event.wifi_channel, event.antenna)] = event
            return
        if kind == "OdidEvent":  # 緊接在帶有它的 WifiFrame 之後
            if self.frames and self.frames[-1]["type"] == "wifi":
                self.frames[-1]["odid"] = plain(event.record)
            return
        if kind not in ("WifiFrame", "DjiDecoded"):
            return
        row = {"t": now, "time_s": event.time_s, "antenna": int(event.antenna)}
        if kind == "WifiFrame":
            row.update(type="wifi", phy=event.phy.name.removeprefix("WIFI_").lower(),
                       channel=event.wifi_channel, odid=None, **describe_frame(event.psdu))
        else:
            row.update(type="dji", phy="dji", channel=event.dji_channel, mhz=event.channel_hz / 1e6,
                       valid=event.result.valid, crc24_ok=event.result.crc24_ok, score=event.result.zc600_score,
                       aircraft_id=event.result.aircraft_id)
        self.frames.append(row)

    def finish(self, stats, wall_s: float, cpu_s: float) -> dict:
        """一次停留的結果。``stats`` 是 ``iwave_rx.DecodeStats``。"""
        for row in self.frames:
            row["air_s"] = self._start + row["time_s"]
        wifi, dji = _counter_rows(self.step, self._statuses)
        windows = sum(r["ofdm"]["windows"] for r in wifi if "ofdm" in r)
        # FPGA 的視窗計數只有 8 位元、每次停留從零開始；主機收到的比較多就是回繞了
        wrapped = windows < stats.ofdm_windows
        if wrapped and len(wifi) == 1:
            wifi[0]["ofdm"]["windows"] = stats.ofdm_windows  # 只有一個接收器，主機的數字就是它的
            wrapped = False
        frames = {}
        for row in self.frames:
            if row["type"] == "wifi":
                key = (row["channel"], row["antenna"], row["phy"])
                frames[key] = frames.get(key, 0) + 1
        for row in wifi:
            for phy in ("dsss", "ofdm"):
                if phy in row:
                    row[phy]["frames"] = frames.get((row["channel"], row["antenna"], phy), 0)
        results = {code.name.lower(): count for code, count in stats.ofdm_results.items()}
        dwell = self.step["dwell_ms"] / 1000.0
        return {
            "cancelled": bool(stats.cancelled),
            "dwell_s": min(dwell, wall_s) if stats.cancelled else dwell,
            "wall_s": wall_s,
            "cpu_s": cpu_s,
            "wrapped": wrapped,
            "wifi": wifi,
            "dji": dji,
            "counts": {
                "stream_bytes": stats.stream_bytes, "resync_words": stats.resync_words,
                "dsss_frames": stats.wifi_dsss_frames,
                "ofdm_windows": stats.ofdm_windows, "ofdm_incomplete": stats.ofdm_windows_incomplete,
                "ofdm_short": stats.ofdm_windows_short, "ofdm_dropped": stats.ofdm_windows_dropped,
                "ofdm_decoded": sum(results.values()), "ofdm_ok": results.get("ok", 0),
                "odid": stats.odid_records,
                "dsss_sfd": sum(r["dsss"]["sfd"] for r in wifi if "dsss" in r),
                "dsss_fcs_ok": sum(r["dsss"]["fcs_ok"] for r in wifi if "dsss" in r),
                "ofdm_overflow": sum(r["ofdm"]["overflow"] for r in wifi if "ofdm" in r),
                "dji_packets": stats.dji_packets, "dji_decoded": stats.dji_decoded,
                "dji_dropped": stats.dji_decode_dropped,
            },
            "results": results,
        }


def _dji_id(frame: dict) -> tuple[str, bool]:
    """DJI 的機身編號與內容是否加密。INFP 與 CRYP 只取後面相同的編號。"""
    kind, _, number = frame["aircraft_id"].partition(":")
    return (number, True) if kind in DJI_ENCRYPTED else (frame["aircraft_id"], False)


def _phase_gap(a: float, b: float) -> float:
    """兩個時刻在 DJI 發送週期中的相位差（秒）。"""
    return abs((a - b + DJI_PERIOD_S / 2) % DJI_PERIOD_S - DJI_PERIOD_S / 2)


def _update_target(target: dict, frame: dict) -> None:
    """併入目標最新的一筆。一則 OpenDroneID 可能只帶部分欄位，沒帶到的保留先前的值。"""
    target["count"] = target.get("count", 0) + 1
    target.update({k: frame[k] for k in ("t", "type", "phy", "channel", "antenna")})
    if frame["type"] == "dji":
        number, encrypted = _dji_id(frame)
        target["mhz"] = frame["mhz"]
        if not number:
            target.setdefault("id", None)
            target.setdefault("encrypted", False)
            result = "intact" if frame["crc24_ok"] else "undecoded"  # 完整收到、只是認不出內容；或解不開
            target[result] = target.get(result, 0) + 1
            return
        target.update(id=number, encrypted=encrypted)
        if encrypted:
            kinds = target.setdefault("kinds", {k: {"count": 0, "t": None} for k in DJI_ENCRYPTED})
            kind = kinds[frame["aircraft_id"][:4]]
            kind.update(count=kind["count"] + 1, t=frame["t"])
        return
    odid = target.setdefault("odid", {})
    odid.update({k: v for k, v in frame["odid"].items() if v not in (None, "")})
    target.update(source=frame["source"], id=odid.get("serial"))


class DecodeLog:
    """各解碼步驟的累計、收到的目標與最近解出的 frame（執行緒安全）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frames: deque[dict] = deque(maxlen=FRAME_LIMIT)
        self._frame_seq = 0
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._seq = 0
            self._steps: dict[int, dict] = {}
            self._listen_s = 0.0  # 所有解碼步驟的收聽時間
            self._targets: dict[str, dict] = {}  # 依第一次收到的次序，畫面上的列才不會互換
            self._dji_pending: deque[tuple[dict, float]] = deque(maxlen=DJI_PENDING_LIMIT)
            self._dji_unknown = 0  # 已編到第幾架沒有識別碼的 DJI
            self._frames.clear()  # 序號繼續遞增，瀏覽器據此只取新的

    def add(self, index: int, step: dict, dwell: dict, frames: list[dict]) -> None:
        with self._lock:
            self._seq += 1
            entry = self._steps.setdefault(index, {
                "step": index, "setup": step, "dwells": 0, "dwell_s": 0.0, "wall_s": 0.0, "cpu_s": 0.0,
                "wrapped": False, "counts": {}, "results": {}, "wifi": {}, "dji": {}})
            entry["seq"] = self._seq
            entry["dwells"] += 1
            for key in ("dwell_s", "wall_s", "cpu_s"):
                entry[key] += dwell[key]
            entry["wrapped"] |= dwell["wrapped"]
            _accumulate(entry["counts"], dwell["counts"])
            _accumulate(entry["results"], dwell["results"])
            for kind in ("wifi", "dji"):
                for row in dwell[kind]:
                    _accumulate(entry[kind].setdefault((row["channel"], row["antenna"]), {}), row)
            entry["last"] = dwell
            started = self._listen_s
            self._listen_s += dwell["dwell_s"]
            for frame in frames:
                self._frame_seq += 1
                self._frames.append({"seq": self._frame_seq, "step": index, **frame})
                key = self._target_key(frame, started)
                if key is None:
                    continue
                target = self._targets.setdefault(key, {"key": key, "since_s": started})
                _update_target(target, frame)
                target["last_s"] = self._listen_s
                if frame["type"] == "dji" and key != DJI_SHARED_KEY:
                    target["air_s"] = frame["air_s"]  # 跟著最新一筆，才不會隨兩邊時脈的差異漂走
                if len(self._targets) > TARGET_LIMIT:
                    oldest = min(self._targets, key=lambda k: self._targets[k]["t"])
                    del self._targets[oldest]
                    if oldest == DJI_SHARED_KEY:
                        self._dji_pending.clear()

    def _target_key(self, frame: dict, started: float) -> str | None:
        """這個 frame 來自哪個目標（無人機）；一般 Wi-Fi 與 DJI 誤觸發不是目標。"""
        if frame["type"] != "dji":
            return f"odid:{frame['source']}" if frame.get("odid") else None
        if number := _dji_id(frame)[0]:
            return f"dji:{number}"
        clear = frame["score"] >= DJI_MIN_SCORE
        if not frame["crc24_ok"] and not clear:
            return None
        # 解不開的封包可能來自有識別碼的那幾架；內容完整卻沒有識別碼的不會
        candidates = [t for t in self._targets.values() if "air_s" in t and ("unknown" in t or not frame["crc24_ok"])]
        nearest = min(candidates, key=lambda t: _phase_gap(t["air_s"], frame["air_s"]), default=None)
        if nearest and _phase_gap(nearest["air_s"], frame["air_s"]) <= DJI_PHASE_TOLERANCE_S:
            return nearest["key"]
        # 內容全 0 時 CRC24 一定通過，所以同步分數也要夠
        return self._separate_dji(frame, started) if frame["crc24_ok"] and clear else DJI_SHARED_KEY

    def _separate_dji(self, frame: dict, started: float) -> str:
        """同一相位收到第二個封包才另列一架，單獨一個留在合併的那一列。"""
        same = [p for p in self._dji_pending if _phase_gap(p[0]["air_s"], frame["air_s"]) <= DJI_PHASE_TOLERANCE_S]
        # 兩支天線會同時收到同一個封包，不算第二個
        if not any(abs(frame["air_s"] - p[0]["air_s"]) > DJI_PERIOD_S / 2 for p in same):
            self._dji_pending.append((frame, started))
            return DJI_SHARED_KEY
        self._dji_unknown += 1
        key = f"dji:#{self._dji_unknown}"
        target = self._targets[key] = {"key": key, "since_s": same[0][1], "unknown": self._dji_unknown}
        shared = self._targets[DJI_SHARED_KEY]
        for pending in same:
            self._dji_pending.remove(pending)
            _update_target(target, pending[0])
            shared["count"] -= 1
            shared["intact"] -= 1
        if not shared["count"]:
            del self._targets[DJI_SHARED_KEY]
        return key

    def snapshot(self, frames_since: int = 0) -> dict:
        with self._lock:
            return {
                "steps": [{**e, "counts": dict(e["counts"]), "results": dict(e["results"]),
                           "wifi": _copy_rows(e["wifi"]), "dji": _copy_rows(e["dji"])}
                          for _, e in sorted(self._steps.items())],
                "targets": [{**t, "per_s": t["count"] / (self._listen_s - t["since_s"]),
                             "lost": self._listen_s - t["last_s"] >= TARGET_LOST_S,
                             **({"odid": dict(t["odid"])} if "odid" in t else {}),
                             **({"kinds": {k: dict(v) for k, v in t["kinds"].items()}} if "kinds" in t else {})}
                            for t in self._targets.values()],
                "frames": [f for f in self._frames if f["seq"] > frames_since],
                "frame_seq": self._frame_seq,
            }


def _copy_rows(rows: dict) -> list[dict]:
    return [{k: dict(v) if isinstance(v, dict) else v for k, v in row.items()} for row in rows.values()]
