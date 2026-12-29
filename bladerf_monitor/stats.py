"""各階段耗時與速度統計（執行緒安全，不碰硬體）。"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager

RECENT_WINDOW = 200   # p95 取最近這麼多筆
TIMELINE_LIMIT = 400  # 單一循環最多保留的時間軸事件
RUN_LOG_LIMIT = 2000  # 逐次執行紀錄（速度趨勢圖與執行明細）

# 正在收訊號（或發射）的階段；兩個收訊階段之間的時間就是切換損失
RECEIVING = frozenset({"IQ 擷取", "IQ 擷取（含換頻）", "STFT 擷取", "STFT 擷取（含換頻）", "sweep 接收", "sweep 首次接收",
                       "解碼停留", "錄製", "發射"})
WAITING = "等待"                   # 任務串自己安排的停頓，不算損失
EMBEDDED = "擷取內的換頻與對時"      # 收訊階段比訊號長度多花的時間


class _Stage:
    __slots__ = ("count", "total", "last", "min", "max", "recent")

    def __init__(self) -> None:
        self.count = 0
        self.total = 0.0
        self.last = 0.0
        self.min = float("inf")
        self.max = 0.0
        self.recent: deque[float] = deque(maxlen=RECENT_WINDOW)

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        self.last = seconds
        self.min = min(self.min, seconds)
        self.max = max(self.max, seconds)
        self.recent.append(seconds)

    def row(self) -> dict:
        ordered = sorted(self.recent)
        p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))] if ordered else 0.0
        return {
            "count": self.count,
            "last_ms": self.last * 1e3,
            "avg_ms": self.total / self.count * 1e3 if self.count else 0.0,
            "min_ms": self.min * 1e3 if self.count else 0.0,
            "max_ms": self.max * 1e3,
            "p95_ms": p95 * 1e3,
            "total_s": self.total,
        }


class Switch:
    """一種切換（從哪個步驟到哪個步驟）的損失。"""

    __slots__ = ("loss", "first", "wait", "parts")

    def __init__(self) -> None:
        self.loss = _Stage()
        self.first = 0.0
        self.wait = 0.0
        self.parts: dict[str, float] = {}

    def add(self, seconds: float, wait: float, parts: list[tuple[str, float]]) -> None:
        if not self.loss.count:
            self.first = seconds
        self.loss.add(seconds)
        self.wait += wait
        for stage, value in parts:
            self.parts[stage] = self.parts.get(stage, 0.0) + value

    def row(self) -> dict:
        count = self.loss.count
        rest = self.loss.total - self.first
        return {**self.loss.row(), "first_ms": self.first * 1e3,
                "repeat_ms": rest / (count - 1) * 1e3 if count > 1 else None,
                "wait_ms": self.wait / count * 1e3,
                "parts": {stage: value / count * 1e3 for stage, value in self.parts.items()}}


class Cycle:
    """循環內的時間分配（一個循環，或多個循環的合計）。"""

    __slots__ = ("count", "wall", "receive", "wait", "parts")

    def __init__(self) -> None:
        self.count = 0
        self.wall = self.receive = self.wait = 0.0
        self.parts: dict[tuple[int, str], float] = {}

    def spend(self, step: float, stage: str, seconds: float) -> None:
        self.parts[(step, stage)] = self.parts.get((step, stage), 0.0) + seconds

    def add(self, other: Cycle) -> None:
        self.count += other.count
        for name in ("wall", "receive", "wait"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        for (step, stage), value in other.parts.items():
            self.spend(step, stage, value)

    def row(self) -> dict:
        n = max(self.count, 1)
        return {
            "wall_ms": self.wall / n * 1e3,
            "receive_ms": self.receive / n * 1e3,
            "wait_ms": self.wait / n * 1e3,
            "loss_ms": (self.wall - self.receive - self.wait) / n * 1e3,
            # 不在任何階段內的時間
            "other_ms": max(0.0, self.wall - sum(self.parts.values())) / n * 1e3,
            "parts": [{"step": step, "stage": stage, "ms": value / n * 1e3}
                      for (step, stage), value in sorted(self.parts.items(), key=lambda item: item[0][0])],
        }


class Stats:
    """以 ``(step, stage)`` 為鍵的耗時統計，加上每個任務步驟的速度累計。

    ``step`` 是任務鏈的步驟編號（0 起算）；-1 代表不屬於任何步驟。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 逐次紀錄是時間序列，「重置統計」不清除；seq 一直遞增，瀏覽器據此只取新的
        self._runs: deque[dict] = deque(maxlen=RUN_LOG_LIMIT)
        self._run_seq = 0
        self._run_id = 0      # 每次 reset（啟動任務、重置統計）加一，圖表據此斷開不同次任務
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._run_id += 1
            self._stages: dict[tuple[int, str], _Stage] = {}
            self._steps: dict[int, dict] = {}
            self._kinds: dict[str, dict] = {}
            self._timeline: list[dict] = []
            self._last_timeline: list[dict] = []
            self._cycle_started = time.perf_counter()
            self._switches: dict[tuple[int, int, bool], Switch] = {}
            self._cycle = Cycle()
            self._last_cycle: Cycle | None = None
            self._cycles = Cycle()
            self._air: float | None = None
            self._forget_receive()

    def _forget_receive(self) -> None:
        self._received: tuple[int, float] | None = None    # 最近一次收訊的 (步驟, 結束時間)
        self._between: list[tuple[str, float]] = []        # 之後到現在的階段
        self._same_run = False

    def begin_step(self, step: int, air_s: float | None = None) -> None:
        """開始執行一個步驟。air_s 是每次收訊涵蓋的訊號長度；階段比它長的部分是換頻與對時，不知道就省略。"""
        with self._lock:
            self._air = air_s
            self._same_run = False

    def interrupt(self) -> None:
        """步驟失敗：下一次收訊前的時間是在處理錯誤，不算切換損失。"""
        with self._lock:
            self._forget_receive()

    def _track(self, step: int, stage: str, seconds: float, started: float) -> None:
        if stage not in RECEIVING:
            self._cycle.spend(step, stage, seconds)
            if stage == WAITING:
                self._cycle.wait += seconds
            self._between.append((stage, seconds))
            return
        embedded = max(0.0, seconds - self._air) if self._air else 0.0
        self._cycle.receive += seconds - embedded
        self._cycle.spend(step, stage, seconds - embedded)
        if embedded:
            self._cycle.spend(step, EMBEDDED, embedded)
        if self._received is not None:
            source, ended = self._received
            gap = max(0.0, started - ended)
            wait = sum(value for name, value in self._between if name == WAITING)
            parts = [item for item in self._between if item[0] != WAITING]
            rest = gap - wait - sum(value for _, value in parts)
            if embedded:
                parts.append((EMBEDDED, embedded))
            if rest > 0:
                parts.append(("其他", rest))
            self._switches.setdefault((source, step, self._same_run), Switch()).add(
                max(0.0, gap - wait) + embedded, wait, parts)
        self._received = (step, started + seconds)
        self._between = []
        self._same_run = True

    def record(self, step: int, stage: str, seconds: float, started: float | None = None) -> None:
        """記錄一筆耗時；``started`` (perf_counter) 有給才放進循環時間軸。"""
        with self._lock:
            self._stages.setdefault((step, stage), _Stage()).add(seconds)
            if started is None:
                return
            self._track(step, stage, seconds, started)
            if len(self._timeline) < TIMELINE_LIMIT:
                self._timeline.append({
                    "step": step,
                    "stage": stage,
                    "start_ms": (started - self._cycle_started) * 1e3,
                    "ms": seconds * 1e3,
                })

    @contextmanager
    def timed(self, step: int, stage: str, timeline: bool = True):
        """只記錄成功完成的區段；丟例外的呼叫不列入統計。"""
        started = time.perf_counter()
        yield
        self.record(step, stage, time.perf_counter() - started,
                    started if timeline else None)

    def add_step_run(self, step: int, wall_s: float, kind: str | None = None, cycle: int = 0,
                     partial: bool = False, **amounts: float) -> None:
        """累加一次步驟執行，並記一筆逐次紀錄。

        kind 是步驟類型（iq / stft / sweep / decode / record / transmit / wait），同類型另外合計。amounts 可含 ``samples``、
        ``air_s``（樣本涵蓋的時間）、``bytes``、``sweeps``、``sweep_run_s``、
        ``span_hz``（已掃過的頻寬總和）、``bad``、``stream_errors``（sweep 串流統計的錯誤計數）、
        ``overruns``（iWaveRx IQ 掉樣本的筆數）、``underruns``（發射時推估的斷料次數），STFT 的 ``captures``（含遺失的）、``lost``、``stft_frames``，以及解碼的 ``dwells``、``dwell_s``、``cpu_s`` 與
        ``DecodeCollector.finish()`` 的 counts（沒收 DJI 時不含 ``dji_*``）。
        partial 表示這次被停止打斷（只做了一部分）：照樣累加，逐次紀錄標記 partial，
        趨勢圖不畫這點，免得最後一次的速度看起來掉下去。
        """
        with self._lock:
            totals = [self._steps.setdefault(step, {"runs": 0, "wall_s": 0.0})]
            if kind:
                totals.append(self._kinds.setdefault(kind, {"runs": 0, "wall_s": 0.0}))
            for total in totals:
                total["runs"] += 1
                total["wall_s"] += wall_s
                total["last_wall_s"] = wall_s
                for key, value in amounts.items():
                    total[key] = total.get(key, 0.0) + value
            single = _speeds({"runs": 1, "wall_s": wall_s, "last_wall_s": wall_s, **amounts})
            single.pop("runs")
            single.pop("avg_wall_ms")
            single["wall_ms"] = single.pop("last_wall_ms")
            for key in ("samples", "sweeps"):
                if key in amounts:
                    single[key] = int(amounts[key])
            if partial:
                single["partial"] = True
            self._log_run(step=step, kind=kind or "", cycle=cycle, **single)

    def add_cycle(self, cycle: int, wall_s: float) -> None:
        """記錄一個完整循環（統計列「整個循環」、逐次紀錄與時間分配）。"""
        self.record(-1, "整個循環", wall_s)
        with self._lock:
            done, self._cycle = self._cycle, Cycle()
            done.count, done.wall = 1, wall_s
            self._last_cycle = done
            self._cycles.add(done)
            row = done.row()
            self._log_run(step=-1, kind="cycle", cycle=cycle, wall_ms=wall_s * 1e3,
                          **{key: row[key] for key in ("receive_ms", "wait_ms", "loss_ms")})

    def _log_run(self, **fields) -> None:
        self._run_seq += 1
        self._runs.append({"seq": self._run_seq, "run": self._run_id, "t": time.time(), **fields})

    def runs_since(self, seq: int) -> list[dict]:
        with self._lock:
            return [r for r in self._runs if r["seq"] > seq]

    def start_cycle(self) -> None:
        with self._lock:
            self._timeline = []
            self._cycle = Cycle()
            self._cycle_started = time.perf_counter()

    def end_cycle(self) -> None:
        with self._lock:
            self._last_timeline = list(self._timeline)

    def snapshot(self) -> dict:
        with self._lock:
            stages = [
                {"step": step, "stage": stage, **data.row()}
                for (step, stage), data in self._stages.items()
            ]
            stages.sort(key=lambda row: row["step"])  # 穩定排序，保留步驟內的發生順序
            return {
                "stages": stages,
                "steps": {str(k): _speeds(v) for k, v in self._steps.items()},
                "kinds": {k: _speeds(v) for k, v in self._kinds.items()},
                "timeline": list(self._last_timeline),
                # same_run：同一次步驟執行之內的換頻或重複，不是換任務
                "switches": [{"from": source, "to": target, "same_run": same, **data.row()}
                             for (source, target, same), data in self._switches.items()],
                "cycle": {"count": self._cycles.count, "average": self._cycles.row(), "last": self._last_cycle.row()}
                if self._last_cycle else None,
            }


def _speeds(total: dict) -> dict:
    wall = total["wall_s"]
    runs = total["runs"]
    out = {
        "runs": runs,
        "avg_wall_ms": wall / runs * 1e3 if runs else 0.0,
        "last_wall_ms": total.get("last_wall_s", 0.0) * 1e3,
    }
    if wall <= 0:
        return out
    if total.get("samples"):
        out["samples"] = int(total["samples"])
        out["mb"] = total.get("bytes", 0.0) / 1e6
        out["effective_msps"] = total["samples"] / wall / 1e6
        out["usb_mb_s"] = total.get("bytes", 0.0) / wall / 1e6
        out["duty_pct"] = total.get("air_s", 0.0) / wall * 100.0
        if "overruns" in total:
            out["overruns"] = int(total["overruns"])
        if "underruns" in total:
            out["underruns"] = int(total["underruns"])
    if total.get("captures"):
        out["captures"] = int(total["captures"])
        out["lost"] = int(total["lost"])
        out["stft_frames"] = int(total["stft_frames"])
        out["frames_per_s"] = total["stft_frames"] / wall
        out["captures_per_s"] = total["captures"] / wall
        out["mb"] = total["bytes"] / 1e6
        out["stft_mb_s"] = total["bytes"] / wall / 1e6
        out["duty_pct"] = total["air_s"] / wall * 100.0
    if total.get("sweeps"):
        out["sweeps"] = int(total["sweeps"])
        out["sweeps_per_s"] = total["sweeps"] / wall
        if total.get("sweep_run_s"):
            out["run_sweeps_per_s"] = total["sweeps"] / total["sweep_run_s"]
        out["ghz_per_s"] = total.get("span_hz", 0.0) / wall / 1e9
        out["bad_sweeps"] = int(total.get("bad", 0))
        if "stream_errors" in total:
            out["stream_errors"] = int(total["stream_errors"])
    if total.get("dwells"):
        dwell, windows = total["dwell_s"], total["ofdm_windows"]
        out["dwells"] = int(total["dwells"])
        out["listen_pct"] = dwell / wall * 100.0
        out["extra_ms"] = (wall - dwell) / total["dwells"] * 1e3
        out["cpu_pct"] = total["cpu_s"] / wall * 100.0
        out["stream_mb_s"] = total["stream_bytes"] / dwell / 1e6
        out["windows_per_s"] = windows / dwell
        out["decoded_per_s"] = total["ofdm_decoded"] / dwell
        out["dropped_pct"] = total["ofdm_dropped"] / windows * 100.0 if windows else 0.0
        out["sfd_per_s"] = total["dsss_sfd"] / dwell
        out["fcs_ok_per_s"] = total["dsss_fcs_ok"] / dwell
        for key in ("ofdm_windows", "ofdm_ok", "ofdm_dropped", "ofdm_incomplete", "ofdm_overflow",
                    "dsss_fcs_ok", "dsss_frames", "odid", "resync_words"):
            out[key] = int(total[key])
        for key in ("dji_packets", "dji_decoded", "dji_dropped"):
            if key in total:  # 有收 DJI 才有；沒收不能寫成 0 個
                out[key] = int(total[key])
    return out
