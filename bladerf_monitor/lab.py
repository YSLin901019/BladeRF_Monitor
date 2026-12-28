"""錄製檔的回放、疊加雜訊測試與統計。同時只跑一個工作，結果存成 JSON。

SNR 測試的做法：先把原始檔解一遍當作基準，記下每個解出的封包的時間、來源與 SNR；再把同一個檔案疊加不同強度的雜訊，
看這些封包還剩多少解得出來。比對靠時間位置（±50 µs），所以知道每一個封包在每個 SNR 下的結果，不只是總數。
"""

from __future__ import annotations

import bisect
import json
import logging
import math
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from . import detector, dsp, noise, replay
from .recording import RATE_HZ, RecordingStore, summary

logger = logging.getLogger("bladerf_monitor.lab")

MATCH_S = 50e-6
MAX_LEVELS = 80               # 近距離的錄製約 50 dB，逐 dB 降到 -9 dB 要 60 個左右
MAX_REPEATS = 20
MAX_PACKETS = 5000            # 回放結果最多列出幾個封包
VIEW_ROWS = 2000
VIEW_COLS = 256
RESULT_LIMIT = 200
BACKLOG_S = 5e-3              # 最長的封包約 4.2 ms；前一塊的封包可能影響這一塊開頭的封包
DETECT_S = 1e-3               # 封包歸在偵測到的那一塊，比 time_s 晚（DJI 約 0.3 ms），可能已是下一塊
ID = re.compile(r"^[0-9a-f]{12}$")


class Stopped(Exception):
    pass


def wilson(successes: int, total: int) -> tuple[float, float]:
    """成功率的 95% 信賴區間（Wilson）；次數少或接近 0%、100% 時仍然合理。"""
    if not total:
        return 0.0, 1.0
    z = 1.959964
    p, zz = successes / total, z * z / total
    centre, half = p + zz / 2, z * math.sqrt(p * (1 - p) / total + zz / (4 * total))
    return max(0.0, (centre - half) / (1 + zz)), min(1.0, (centre + half) / (1 + zz))


def _number(body: dict, key: str, low: float, high: float, default, label: str) -> float:
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{label}需介於 {low:g} 到 {high:g}")
    return float(value)


def validate_decode(body) -> dict:
    """要開哪些解碼器。

    Raises:
        ValueError: 訊息可直接顯示給使用者。
    """
    body = body if isinstance(body, dict) else {}
    out = {name: bool(body.get(name, True)) for name in ("dji", "dsss", "ofdm")}
    channels = body.get("wifi_channels", [])
    known = {c for plan in replay.RECEIVERS.values() for c in plan["wifi"]}
    if not isinstance(channels, list) or any(isinstance(c, bool) or c not in known for c in channels):
        raise ValueError("Wi-Fi 頻道錯誤")
    out["wifi_channels"] = sorted(set(channels))
    if not channels:
        out["dsss"] = out["ofdm"] = False
    out["ofdm_shift"] = detector.check_ofdm_shift(body.get("ofdm_shift", detector.OFDM_SHIFT))
    if not (out["dji"] or out["dsss"] or out["ofdm"]):
        raise ValueError("DJI、DSSS、OFDM 至少要開一個；DSSS 與 OFDM 要選 Wi-Fi 頻道")
    return out


def validate_recipe(body, drop: float | None = None) -> dict:
    """疊加雜訊的設定；drop 有給時用它，不看 drop_db。"""
    body = body if isinstance(body, dict) else {}
    mode = body.get("mode", "distance")
    if mode not in noise.MODES:
        raise ValueError("加工方式錯誤")
    background = body.get("background") or None
    if background is not None and not (isinstance(background, str) and ID.match(background)):
        raise ValueError("背景錄製的編號錯誤")
    return {"mode": mode, "background": background, "seed": int(_number(body, "seed", 0, 2 ** 31, 1, "亂數種子")),
            "drop_db": drop if drop is not None else _number(body, "drop_db", 0, noise.MAX_DROP_DB, 0, "SNR 降低 (dB)")}


def group_key(packet: replay.Packet) -> str:
    return f"{packet.phy}|{packet.target}"


def is_noise(packet: replay.Packet) -> bool:
    """偵測器觸發了，但看起來不是封包。"""
    return bool(packet.detail.get("noise"))


class Reference:
    """原始檔解出的封包，用來核對疊加雜訊後的結果。"""

    def __init__(self, packets: list[tuple[int, replay.Packet]]):
        self.packets = [(segment, p) for segment, p in packets if p.decoded]
        self._index: dict[tuple, list[tuple[float, int]]] = {}
        for number, (segment, p) in enumerate(self.packets):
            self._index.setdefault((segment, p.phy, p.channel), []).append((p.time_s, number))
        for line in self._index.values():
            line.sort()

    def match(self, segment: int, packet: replay.Packet) -> int | None:
        """對應到第幾個基準封包；沒有時是 None。"""
        line = self._index.get((segment, packet.phy, packet.channel), [])
        at = bisect.bisect_left(line, (packet.time_s, -1))
        near = [entry for entry in line[max(0, at - 1):at + 1] if abs(entry[0] - packet.time_s) <= MATCH_S]
        return min(near, key=lambda e: abs(e[0] - packet.time_s))[1] if near else None

    def groups(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for _, p in self.packets:
            row = out.setdefault(group_key(p), {"key": group_key(p), "phy": p.phy, "target": p.target, "count": 0,
                                                "snr": [], "level": [], "input": [], "clip_pct": 0.0,
                                                "channels": set(), "names": set()})
            row["count"] += 1
            row["channels"].add(p.channel)
            if p.snr_db is not None:
                row["snr"].append(p.snr_db)
                row["level"].append(p.level_dbfs)
                row["input"].append(p.level_dbfs - p.gain_db)
                row["clip_pct"] = max(row["clip_pct"], p.clip_pct)
            odid = p.detail.get("odid")
            name = p.detail.get("aircraft_id") if p.phy == "dji" else odid and odid.get("serial")
            if name:
                row["names"].add(name)
        for row in out.values():
            for name, values in (("snr", row.pop("snr")), ("level", row.pop("level"))):
                unit = "db" if name == "snr" else "dbfs"
                row[f"{name}_low"], row[f"{name}_{unit}"], row[f"{name}_high"] = (
                    (float(v) for v in np.percentile(values, (10, 50, 90))) if values else (None, None, None))
            gained = row.pop("input")
            row["input_db"] = float(np.median(gained)) if gained else None      # 扣掉增益，不同增益的錄製才能比
            row["channels"], row["names"] = sorted(row["channels"]), sorted(row["names"])[:6]
        return dict(sorted(out.items(), key=lambda item: (not item[1]["target"], item[0])))


def pick_reference(groups: dict[str, dict], wanted: str) -> dict:
    """以哪個訊號的 SNR 為準。auto 取封包最多的無人機，沒有無人機時取一般 Wi-Fi。"""
    usable = [g for g in groups.values() if g["snr_db"] is not None]
    if wanted != "auto":
        found = next((g for g in usable if g["key"] == wanted), None)
        if found is None:
            raise ValueError("錄製檔內沒有解出指定的訊號，無法換算目標 SNR")
        return found
    if not usable:
        raise ValueError("原始檔沒有解出任何封包，沒有比較的基準。請確認頻段、Wi-Fi 頻道與發射源，或錄久一點")
    return max(usable, key=lambda g: (bool(g["target"]), g["count"]))


class Tally:
    """一個雜訊強度下的結果（可以累加多次重複）。"""

    def __init__(self, reference: Reference, groups: dict[str, dict]):
        self._reference = reference
        self._keys = [group_key(p) for _, p in reference.packets]
        self.rows = {key: {"detected": 0, "decoded": 0, "valid": 0} for key in groups}
        self.extra = 0            # 解出、但原始檔沒解出的封包
        self.false = 0            # DJI 偵測器的誤觸發
        self.sampled = self.clipped = self.samples = 0
        self.power = 0.0
        self.runs = 0

    def add_run(self, packets: list[tuple[int, replay.Packet]]) -> None:
        self.runs += 1
        best: dict[int, replay.Packet] = {}
        for segment, packet in packets:
            number = self._reference.match(segment, packet)
            if number is None:
                self.extra += packet.decoded
                self.false += is_noise(packet)
            elif number not in best or packet.decoded and not best[number].decoded:
                best[number] = packet
        for number, packet in best.items():
            row = self.rows[self._keys[number]]
            row["detected"] += 1
            row["decoded"] += packet.decoded
            row["valid"] += packet.decoded and packet.detail.get("valid", True)

    def add_block(self, task: replay.Task, result: dict) -> None:
        self.power += result["power"]
        self.sampled += result["sampled"]
        self.clipped += result["clipped"]
        self.samples += task.own[1] - task.own[0]

    def summary(self, groups: dict[str, dict], drop_db: float) -> dict:
        rows = []
        for key, row in self.rows.items():
            total = groups[key]["count"] * self.runs
            low, high = wilson(row["decoded"], total)
            snr = groups[key]["snr_db"]
            rows.append({"key": key, "total": total, **row, "rate": row["decoded"] / total, "low": low, "high": high,
                         "detect_rate": row["detected"] / total, "snr_db": None if snr is None else snr - drop_db})
        return {"drop_db": drop_db, "groups": rows, "extra": self.extra, "false": self.false,
                "clip_pct": self.clipped / max(self.samples, 1) * 100,
                "rms_dbfs": 10 * math.log10(self.power / max(self.sampled, 1) / dsp.FULL_SCALE ** 2 + 1e-20)}


class Lab:
    def __init__(self, folder: Path, store: RecordingStore, libraries, workers=replay.Workers):
        self._folder = Path(folder)
        self._store = store
        self._libraries = libraries
        self._make_workers = workers
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._job: dict | None = None
        self._rid_missed = 0
        self._floors: tuple[str, dict] | None = None     # 最近用過的一筆的雜訊底

    # ── 狀態與結果檔 ────────────────────────────────────────
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            return {"running": self.running, "job": self._job and dict(self._job)}

    def _path(self, key) -> Path:
        if not isinstance(key, str) or not ID.match(key):
            raise ValueError("結果的編號格式錯誤")
        return self._folder / f"{key}.json"

    def result(self, key) -> dict:
        try:
            return json.loads(self._path(key).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("找不到這筆結果") from exc

    def results(self) -> list[dict]:
        """所有結果的摘要，新的在前。"""
        out = []
        for path in self._folder.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                out.append({k: data[k] for k in ("id", "kind", "created", "name", "recording", "library", "recipe", "decode",
                                                 "groups", "duration_s", "elapsed_s")}
                           | {"levels": len(data.get("levels", ())), "phys": data["phys"]})
            except (OSError, ValueError, KeyError):
                logger.warning("cannot read %s", path)
        return sorted(out, key=lambda r: -r["created"])

    def rename(self, key, name) -> None:
        data = self.result(key)
        name = " ".join(str(name or "").split())[:80]
        if not name:
            raise ValueError("名稱不可空白")
        self._save({**data, "name": name})

    def delete(self, keys) -> None:
        if not isinstance(keys, list):
            raise ValueError("ids 格式錯誤")
        for path in [self._path(k) for k in keys]:
            path.unlink(missing_ok=True)

    def recordings(self) -> list[dict]:
        """能在這裡處理的錄製：取樣率和 FPGA 偵測器相同，而且是解碼用的頻段。其他的只能在「IQ 錄製」頁回放。"""
        return [r for r in self._store.list() if usable(r)]

    def _recording(self, key) -> dict:
        meta = self._store.get(key)
        if not usable(meta):
            raise ValueError("這筆錄製的取樣率或中心頻率不是解碼用的，解碼實驗室不能處理，請到「IQ 錄製」頁回放")
        return meta

    def _in_use(self, key) -> bool:
        """要先持有 ``_lock``。"""
        return self.running and key in (self._job["recording"], self._job["background"])

    def update_recording(self, key, body: dict) -> dict:
        with self._lock:      # 改名會搬動資料夾，期間不能開始工作
            return self._store.update(key, body, self._in_use(key))

    def delete_recording(self, key) -> None:
        with self._lock:
            if self._in_use(key):
                raise ValueError("這筆錄製檔正在使用，請先停止")
        self._store.delete(key)

    def _save(self, data: dict) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        temp = self._folder / f"{data['id']}.tmp"
        temp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temp.replace(self._folder / f"{data['id']}.json")
        found = sorted(self._folder.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for path in found[:-RESULT_LIMIT]:
            path.unlink(missing_ok=True)

    # ── 解碼用的 libbladeRF ─────────────────────────────────
    def decoders(self) -> list[dict]:
        """能解碼的 libbladeRF；第一個是沒指定時會用的：iWaveRx 版本最新的，相同時用目前載入的。"""
        status = self._libraries.status()
        found = [{"id": item["id"], "name": item["name"], "version": item.get("version", "")}
                 for item in status["libraries"] if item.get("decode") and not item.get("error")]

        def rank(item):
            numbers = re.findall(r"\d+", item["version"].partition("iWaveRx")[2])
            return [int(n) for n in numbers], item["id"] == status["current"]
        return sorted(found, key=rank, reverse=True)

    def _decoder(self, wanted) -> dict:
        found = self.decoders()
        if not found:
            raise ValueError("找不到有解碼功能的 libbladeRF。請執行 tools/build_libraries.sh 1.4.0 建置，再試一次")
        if wanted in (None, "auto"):
            return found[0]
        chosen = next((d for d in found if d["id"] == wanted), None)
        if chosen is None:
            raise ValueError("指定的 libbladeRF 沒有解碼功能")
        return chosen

    # ── 預覽 ────────────────────────────────────────────────
    def _floor(self, meta: dict) -> dict:
        with self._lock:
            if self._floors is not None and self._floors[0] == meta["id"]:
                return self._floors[1]
        found = noise.floors(self._store, meta)
        with self._lock:
            self._floors = (meta["id"], found)
        return found

    def preview(self, key: str, time_s: float, span_ms: float, recipe: dict) -> dict:
        """回放時間 time_s 起一小段的時頻圖，可以疊加雜訊。"""
        meta = self._recording(key)
        at = max(0, min(int(time_s * RATE_HZ), meta["samples"] - 1))
        segment = next(s for s in reversed(meta["segments"]) if s["offset"] <= at)
        count = min(int(min(max(span_ms, 0.1), 50) / 1000 * RATE_HZ), segment["samples"])
        at = min(at, segment["offset"] + segment["samples"] - count)
        data = np.memmap(self._store.path(key), np.int16, "r").reshape(-1, 2)
        raw = np.array(data[at:at + count])
        floor = self._floor(meta)
        group = (segment["centre_mhz"], segment["gain_db"])
        if recipe["drop_db"]:
            raw, _ = noise.apply(raw, at, group, noise.plan(self._store, meta, recipe, floor))
        image = dsp.spectrogram(raw.reshape(-1), nfft=512, max_cols=512)
        # 雜訊底換成 20 MHz 內的強度，方便和封包比較
        quiet = noise.band_power(floor[group], 0, 40e6) / 2
        return {**image, "time_s": at / RATE_HZ, "span_s": count / RATE_HZ, "centre_mhz": segment["centre_mhz"],
                "gain_db": segment["gain_db"], "rate_hz": RATE_HZ,
                "floor_dbfs": 10 * math.log10(max(quiet, 1e-9) / dsp.FULL_SCALE ** 2)}

    # ── 工作 ────────────────────────────────────────────────
    def start(self, kind: str, body: dict) -> dict:
        """開始一個工作。kind 是 play（回放）、test（SNR 測試）或 export（另存加工後的檔案）。

        Raises:
            ValueError: 設定錯誤或已有工作在跑；訊息可直接顯示給使用者。
        """
        meta = self._recording(body.get("recording"))
        name = " ".join(str(body.get("name") or "").split())[:80]
        job = {"id": uuid.uuid4().hex[:12], "kind": kind, "recording": meta["id"], "name": name or meta["name"], "error": None,
               "done": 0, "total": 0, "stage": "準備", "started": time.time(), "ended": None, "stopped": False, "result": None}
        if kind == "export":
            recipe = validate_recipe(body.get("recipe"))
            if not recipe["drop_db"]:
                raise ValueError("SNR 降低要大於 0 dB")
            self._store.check_space(meta["samples"])
            run, args = self._export, (meta, recipe)
            job["name"] = name or f"{meta['name']}（−{recipe['drop_db']:g} dB）"[:80]
        elif kind in ("play", "test"):
            decode = validate_decode(body.get("decode"))
            if not any(replay.receivers(s["centre_mhz"], decode) for s in meta["segments"]):
                raise ValueError("選的 Wi-Fi 頻道都不在這筆錄製的頻段內")
            decoder = self._decoder(body.get("library"))
            if kind == "play":
                recipe = validate_recipe(body.get("recipe"))
                run, args = self._play, (meta, recipe, decode, decoder)
            else:
                recipe = validate_recipe(body.get("recipe"), drop=0.0)
                run, args = self._test, (meta, recipe, decode, decoder, _levels(body), int(_number(
                    body, "repeats", 1, MAX_REPEATS, 1, "重複次數")), body.get("scope") != "all")
        else:
            raise ValueError("工作種類錯誤")
        if recipe["background"]:
            self._recording(recipe["background"])
        job["background"] = recipe["background"]
        with self._lock:
            if self.running:
                raise ValueError("已有回放或測試在執行，請先停止")
            self._stop.clear()
            self._job = job
            self._thread = threading.Thread(target=self._run, args=(run, args), name="lab", daemon=True)
            self._thread.start()
        return self.status()

    def stop(self, wait: float = 0.0) -> None:
        self._stop.set()
        if wait and self._thread is not None:
            self._thread.join(wait)

    def _update(self, **values) -> None:
        with self._lock:
            self._job.update(values)

    def _run(self, run, args) -> None:
        try:
            self._update(result=run(*args))
        except Stopped:
            self._update(stopped=True)
        except Exception as exc:
            logger.exception("lab job failed")
            self._update(error=str(exc) if isinstance(exc, (ValueError, RuntimeError)) else f"{type(exc).__name__}: {exc}")
        finally:
            self._update(ended=time.time())

    def _blocks(self, workers, tasks: list[replay.Task]):
        """跑完一批工作，逐塊回傳 (工作, 結果)，順便更新進度。"""
        count = 0
        for task, result in zip(tasks, workers.run(tasks, self._stop.is_set)):
            count += 1
            with self._lock:
                self._job["done"] += 1
            yield task, result
        if self._stop.is_set() or count < len(tasks):
            raise Stopped

    def _workers(self, prefix: str):
        workers = self._make_workers(replay.worker_count(), prefix)
        if not workers.info["decode"]:
            workers.close()
            raise ValueError("這份 libbladeRF 沒有解碼功能")
        return workers

    def _tasks(self, meta: dict, decode: dict | None, floor: dict | None, recipe: dict | None) -> list[replay.Task]:
        tasks = replay.split(meta, self._store.path(meta["id"]), recipe=recipe)
        for task in tasks:
            task.receivers = replay.receivers(task.group[0], decode) if decode else []
            task.floor = floor and floor[task.group]
        return tasks

    def _export(self, meta: dict, recipe: dict) -> str:
        """另存一份疊加雜訊後的錄製檔，段落與原始檔相同。"""
        key = self._job["id"]
        settings = noise.plan(self._store, meta, recipe, self._floor(meta))
        tasks = self._tasks(meta, None, None, settings)
        self._update(stage="疊加雜訊", total=len(tasks))
        folder = self._store.create(self._job["name"])
        path = folder / "iq.sc16"
        try:
            with open(path, "wb") as file:
                file.truncate(meta["samples"] * 4)
            levels = [[0.0, 0, 0] for _ in meta["segments"]]
            for task in tasks:
                task.output = (str(path), task.offset + task.own[0])
            with self._make_workers(replay.worker_count(), "") as workers:
                for task, result in self._blocks(workers, tasks):
                    level = levels[task.segment]
                    level[0] += result["power"]
                    level[1] += result["clipped"]
                    level[2] += result["sampled"]
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        segments = [{**s, "rms_dbfs": 10 * math.log10(p / max(n, 1) / dsp.FULL_SCALE ** 2 + 1e-20),
                     "clip_pct": c / s["samples"] * 100} for s, (p, c, n) in zip(meta["segments"], levels)]
        self._store.write_meta(folder, {**meta, "id": key, "created": time.time(), "name": self._job["name"], "segments": segments,
                                "derived": {"from": meta["id"], "from_name": meta["name"], "recipe": recipe}})
        return key

    def _scan(self, workers, tasks) -> tuple[list[tuple[int, replay.Packet]], list[tuple[replay.Task, dict]]]:
        """偵測一遍。回傳封包（含段落編號）與每塊其餘的結果。"""
        collector, packets, rest = replay.Collector(), [], []
        for task, result in self._blocks(workers, tasks):
            packets += [(task.segment, p) for p in collector.accept(task, result)]
            result["packets"] = None
            rest.append((task, result))
        self._rid_missed = collector.rid_missed()
        return packets, rest

    def _base(self, meta: dict, recipe: dict, decode: dict, decoder: dict, workers) -> dict:
        brief = summary(meta)
        return {"id": self._job["id"], "kind": self._job["kind"], "created": time.time(), "name": self._job["name"],
                "recording": {k: brief.get(k) for k in ("id", "name", "distance_m", "note", "centres", "duration_s", "antenna",
                                                        "bandwidth_mhz", "derived", "created", "device")},
                "library": {**decoder, "version": workers.info["version"]}, "recipe": recipe, "decode": decode,
                "duration_s": brief["duration_s"]}

    def _play(self, meta: dict, recipe: dict, decode: dict, decoder: dict) -> str:
        """回放一遍：瀑布圖、解出的封包與計數。"""
        floor = self._floor(meta)
        settings = noise.plan(self._store, meta, recipe, floor) if recipe["drop_db"] else None
        seen = floor
        if settings and recipe["mode"] == "add":     # 雜訊底提高後，SNR 以新的雜訊底計算
            seen = {k: v * 10 ** (recipe["drop_db"] / 10) for k, v in floor.items()}
        tasks = self._tasks(meta, decode, seen, settings)
        per_block = max(1, min(50, VIEW_ROWS // len(tasks)))
        for task in tasks:
            task.rows = max(1, round(per_block * (task.own[1] - task.own[0]) / replay.BLOCK))
        self._update(stage="回放", total=len(tasks))
        with self._workers(decoder["id"]) as workers:
            packets, rest = self._scan(workers, tasks)
            missed = self._rid_missed
            out = self._base(meta, recipe, decode, decoder, workers)
        times, views = [], []
        for task, result in rest:
            size = (task.own[1] - task.own[0]) / task.rows
            times += [(task.offset + task.own[0] + size * i) / RATE_HZ for i in range(task.rows)]
            view = result["view"]
            views.append(np.maximum.reduceat(view, np.arange(VIEW_COLS) * view.shape[1] // VIEW_COLS, axis=1))
        listed = [(s, p) for s, p in packets if p.decoded or p.phy == "dji" and not is_noise(p)]
        starts = [s["offset"] / RATE_HZ for s in meta["segments"]]
        out.update(
            groups=list(Reference(packets).groups().values()), phys=phy_counts(packets, missed), elapsed_s=time.time() - self._job["started"],
            segments=[{"t": s["offset"] / RATE_HZ, "duration_s": s["samples"] / RATE_HZ, "centre_mhz": s["centre_mhz"],
                       "gain_db": s["gain_db"]} for s in meta["segments"]],
            packets=[packet_row(p, starts[s], meta["segments"][s]) for s, p in listed[:MAX_PACKETS]], packets_total=len(listed),
            clip_pct=sum(r["clipped"] for _, r in rest) / meta["samples"] * 100,
            view={"times": [round(t, 6) for t in times], "cols": VIEW_COLS, "image": dsp.quantize_db(
                10 * np.log10(np.concatenate(views) + 1e-20))})
        self._save(out)
        return out["id"]

    def _test(self, meta: dict, recipe: dict, decode: dict, decoder: dict, levels: dict, repeats: int, only_packets: bool) -> str:
        """基準一遍，再對每個雜訊強度各跑 repeats 遍。"""
        floor = self._floor(meta)
        tasks = self._tasks(meta, decode, floor, None)
        runs = len(levels["values"]) * repeats
        self._update(stage="解原始檔", total=len(tasks) * (1 + runs))
        with self._workers(decoder["id"]) as workers:
            packets, rest = self._scan(workers, tasks)
            missed = self._rid_missed
            reference = Reference(packets)
            groups = reference.groups()
            chosen = pick_reference(groups, levels["reference"])
            if levels["by"] == "snr":
                drops = [(value, chosen["snr_db"] - value) for value in levels["values"]]
                skipped = [value for value, drop in drops if drop < 0]
                drops = sorted({max(0.0, round(drop, 3)) for _, drop in drops if drop >= 0})
                if not drops:
                    raise ValueError(f"原始檔的 SNR 只有 {chosen['snr_db']:.1f} dB，疊加雜訊只能降低，目標 SNR 要更低")
                if drops[-1] > noise.MAX_DROP_DB:
                    raise ValueError(f"最多降低 {noise.MAX_DROP_DB:g} dB")
            else:
                drops, skipped = sorted(set(levels["values"])), []
            wanted = tasks
            if only_packets:
                busy = set()
                for segment, p in reference.packets:
                    for t in (max(0.0, p.time_s - BACKLOG_S), p.time_s, p.time_s + DETECT_S):
                        busy.add((segment, int(t * RATE_HZ) // replay.BLOCK))
                wanted = [t for t in tasks if (t.segment, t.own[0] // replay.BLOCK) in busy]
            self._update(total=len(tasks) + len(wanted) * len(drops) * repeats)
            base = Tally(reference, groups)
            base.add_run(packets)
            for task, result in rest:
                base.add_block(task, result)
            rows = [base.summary(groups, 0.0)]
            for drop in drops:
                if not drop:
                    continue
                self._update(stage=f"SNR −{drop:g} dB")
                tally = Tally(reference, groups)
                for repeat in range(repeats):
                    settings = noise.plan(self._store, meta, {**recipe, "drop_db": drop, "seed": recipe["seed"] + repeat}, floor)
                    batch = [replay.Task(t.path, t.segment, t.offset, t.read, t.own, t.group, t.receivers, settings) for t in wanted]
                    got, blocks = self._scan(workers, batch)
                    tally.add_run(got)
                    for task, result in blocks:
                        tally.add_block(task, result)
                rows.append(tally.summary(groups, drop))
            out = self._base(meta, recipe, decode, decoder, workers)
        out.update(groups=list(groups.values()), phys=phy_counts(packets, missed), levels=rows, repeats=repeats, reference=chosen["key"],
                   by=levels["by"], skipped=skipped, scope="packets" if only_packets else "all",
                   elapsed_s=time.time() - self._job["started"])
        self._save(out)
        return out["id"]


def usable(meta: dict) -> bool:
    """meta 是錄製檔的說明或摘要。"""
    return meta["rate_hz"] == RATE_HZ and any(row["centre_mhz"] in replay.RECEIVERS for row in meta.get("segments") or meta["centres"])


def _levels(body: dict) -> dict:
    levels = body.get("levels")
    if not isinstance(levels, dict) or levels.get("by") not in ("snr", "drop"):
        raise ValueError("測試點的設定錯誤")
    values = levels.get("values")
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_LEVELS:
        raise ValueError(f"測試點需為 1 到 {MAX_LEVELS} 個")
    low, high, label = (-30, 60, "目標 SNR (dB)") if levels["by"] == "snr" else (0, noise.MAX_DROP_DB, "SNR 降低 (dB)")
    reference = levels.get("reference") or "auto"
    if not isinstance(reference, str):
        raise ValueError("基準訊號錯誤")
    return {"by": levels["by"], "reference": reference, "values": [_number({"v": v}, "v", low, high, 0, label) for v in values]}


def phy_counts(packets: list[tuple[int, replay.Packet]], rid_missed: int = 0) -> dict[str, dict]:
    """每種訊號偵測到幾個、解出幾個。rid_missed 見 replay.Collector。"""
    out: dict[str, dict] = {}
    for _, p in packets:
        row = out.setdefault(p.phy, {"detected": 0, "decoded": 0, "valid": 0, "noise": 0, "odid": 0, "short": 0})
        row["detected"] += 1
        row["decoded"] += p.decoded
        row["valid"] += p.decoded and p.detail.get("valid", True)
        row["noise"] += is_noise(p)
        row["odid"] += p.detail.get("odid") is not None
        row["short"] += p.detail.get("code") == "short"
    if "dsss" in out:
        out["dsss"]["rid_missed"] = rid_missed
    return out


def packet_row(packet: replay.Packet, start_s: float, segment: dict) -> dict:
    """瀏覽器用的一列；t 是回放時間。"""
    plan = replay.RECEIVERS[segment["centre_mhz"]]
    mhz = plan["dji"][packet.channel] if packet.phy == "dji" else plan["wifi"][packet.channel]
    return {"t": round(start_s + packet.time_s, 7), "phy": packet.phy, "channel": packet.channel, "mhz": mhz,
            "centre_mhz": segment["centre_mhz"], "decoded": packet.decoded, "target": packet.target, "key": group_key(packet),
            "snr_db": packet.snr_db, "level_dbfs": packet.level_dbfs, "peak_dbfs": packet.peak_dbfs, "clip_pct": packet.clip_pct,
            "gain_db": segment["gain_db"], "detail": packet.detail}
