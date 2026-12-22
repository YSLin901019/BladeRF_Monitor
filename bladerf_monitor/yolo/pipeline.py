"""監控引擎：來源 → STFT → 前處理 → 推論 → 後處理，逐段計時。

執行緒：
- 擷取執行緒：source.read() 放進佇列（滿了丟最舊的）
- 處理執行緒：取出 → 轉時頻圖（來源已給時頻圖則跳過）→ uint8 → 模型輸入 → 推論 → 後處理
``source.pipelined=false`` 時只有處理執行緒，依序擷取再處理（各段耗時不互相干擾）。
設定變更：STFT、前處理、門檻、頻點／增益在下一張即時生效；來源、模型等改了會自動重啟。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import queue
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

import numpy as np

from . import config as cfg
from . import render as rd
from . import rf_profile as rp
from .dsp import stft
from .frames import KIND_IQ, Frame
from .metrics.patrol import PatrolStats
from .metrics.stats import RollingStats
from .metrics.system import SystemSampler
from .model import ModelError, create_detector, installed_backends, list_models, warmup
from .model.preprocess import ModelInputBuilder, to_uint8
from .sources import SOURCE_LABELS, SourceError, create_source
from .sources.bladerf_stft_source import frame_count, stft_geometry, window_info
from .sources.file_source import IQ_EXTS, SPEC_EXTS, list_files

logger = logging.getLogger("bladerf_monitor.yolo.pipeline")

DEFAULT_INPUT_HW = (1280, 128)
MAX_CONSECUTIVE_SOURCE_ERRORS = 3
MAX_CONSECUTIVE_PROCESS_ERRORS = 20
JOIN_TIMEOUT_S = 8.0
STARTUP_JOIN_TIMEOUT_S = 60.0   # 載入模型與預載 quick tune 途中無法中斷，要等它做完才能收回裝置
RECENT_FRAMES = 16        # 保留最近幾張（含影像），讓網頁依 seq 取到與表格同一張的圖
MAX_FC_SLOTS = 16         # 多頻點頁面：最多記住幾個中心頻率的最新結果
IMAGE_CACHE_SIZE = 64


class Engine:
    def __init__(self, settings: dict, *, data_dir: Path, model_dirs: list[Path],
                 settings_path: Path | None, broker=None):
        """broker：向 Monitor 借用 bladeRF（``service.DeviceBroker``）；None 表示直接開啟裝置（bench、測試）。"""
        self.data_dir = data_dir
        self.model_dirs = model_dirs
        self.settings_path = settings_path
        self._broker = broker
        self._borrowed: str | None = None     # 向 Monitor 借來的 bladeRF 序號
        self._settings = settings
        self.stats = RollingStats(window=300)
        self.patrol = PatrolStats()
        self.system = SystemSampler()
        self.system.add_probe(self._probe_devices)
        self.system.start()

        self._ctl = threading.Lock()          # start/stop 互斥
        self._lock = threading.RLock()        # 狀態與最新結果
        self._state = "idle"
        self._error: str | None = None
        self._messages: deque = deque(maxlen=100)
        self._started_at: float | None = None
        self._stop_evt = threading.Event()
        self._threads: list[threading.Thread] = []
        self._source = None
        self._detector = None
        self._queue: queue.Queue | None = None
        self._live_version = 0
        self._latest: dict | None = None
        self._last_frame: Frame | None = None
        self._last_spec_db: np.ndarray | None = None
        self._history: deque = deque(maxlen=600)
        self._recent: deque = deque(maxlen=RECENT_FRAMES)
        self._by_fc: OrderedDict = OrderedDict()   # fc(MHz) → {"latest", "last_hit", "count", "hits"}
        self._image_cache: OrderedDict = OrderedDict()
        self._input_hw = DEFAULT_INPUT_HW
        self._model_info: dict = {}
        self._source_info: dict = {}
        self._window_info: dict = {}
        self._stft_engine = ""
        self._last_num_samples: int | None = None

    @property
    def active(self) -> bool:
        return self._state in ("starting", "running", "stopping")

    @property
    def borrowed(self) -> str | None:
        """正在使用的 bladeRF 序號（向 Monitor 借來的）。"""
        return self._borrowed

    # ── 設定 ────────────────────────────────────────────────────────────
    @property
    def settings(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._settings)

    def allowed_models(self) -> set[str]:
        return {m["path"] for m in list_models(self.model_dirs)}

    def allowed_files(self) -> set[str]:
        names = {f["name"] for f in list_files(self.data_dir / "iq", IQ_EXTS)}
        names |= {f["name"] for f in list_files(self.data_dir / "spectrogram", SPEC_EXTS)}
        return names

    def apply_settings(self, patch: dict) -> dict:
        """驗證並套用設定；回傳 {"settings", "restarted"}。不合法時拋 SettingsError。"""
        with self._lock:
            new, changed = cfg.merge_settings(self._settings, patch,
                                              allowed_models=self.allowed_models(),
                                              allowed_files=self.allowed_files())
            if not changed:
                return {"settings": copy.deepcopy(self._settings), "restarted": False}
            restart = cfg.needs_restart(changed) and self._state in ("running", "starting")
            if not restart and self._detector is not None and any(s == "model" for s, _ in changed):
                hw = self._resolve_input_hw(new, self._detector)
                self._detector.validate_input_hw(hw)
            self._settings = new
            self._live_version += 1
            if any(s == "rf" for s, _ in changed) and self._source is not None:
                self._source.update_rf(new["rf"])
        if self.settings_path is not None:
            cfg.save_settings(self.settings_path, new)
        if restart:
            self._note("設定變更需要重新啟動來源／模型，正在重啟")
            threading.Thread(target=self._restart, name="restart", daemon=True).start()
        return {"settings": copy.deepcopy(new), "restarted": restart}

    def _resolve_input_hw(self, settings: dict, detector) -> tuple[int, int]:
        m = settings["model"]
        fixed = detector.fixed_input_hw if detector is not None else None
        if m["input_auto"]:
            return tuple(fixed) if fixed else DEFAULT_INPUT_HW
        return (int(m["input_height"]), int(m["input_width"]))

    # ── 啟停 ────────────────────────────────────────────────────────────
    def start(self) -> None:
        with self._ctl:
            with self._lock:
                if self._state in ("running", "starting"):
                    return
                self._state = "starting"
                self._error = None
            self._stop_evt = threading.Event()
            t = threading.Thread(target=self._startup, name="startup", daemon=True)
            self._threads = [t]
            t.start()

    def stop(self, error: str | None = None) -> None:
        with self._ctl:
            with self._lock:
                if self._state == "idle" and error is None:
                    return
                self._state = "stopping"
            self._stop_evt.set()
            me = threading.current_thread()
            for t in self._threads:
                if t is not me and t.is_alive():
                    t.join(STARTUP_JOIN_TIMEOUT_S if t.name == "startup" else JOIN_TIMEOUT_S)
                    if t.is_alive():
                        logger.warning("執行緒 %s 未在時限內結束", t.name)
            self._threads = []
            self._close_resources()
            with self._lock:
                self._state = "error" if error else "idle"
                self._error = error
                self._started_at = None

    def _restart(self) -> None:
        self.stop()
        self.start()

    def _fail(self, message: str) -> None:
        self._note(message, level="error")
        threading.Thread(target=self.stop, kwargs={"error": message}, name="fail-stop",
                         daemon=True).start()

    def _close_resources(self) -> None:
        src, self._source = self._source, None
        det, self._detector = self._detector, None
        for obj in (src, det):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    logger.exception("關閉資源失敗")
        serial, self._borrowed = self._borrowed, None
        if serial is not None:
            try:
                self._broker.give_back(serial)
            except SourceError as exc:
                self._note(str(exc), level="error")

    def _startup(self) -> None:
        settings = self.settings
        try:
            self._note("載入模型…")
            detector = create_detector(settings["model"]["path"], settings)
            detector.load()
            self._detector = detector
            hw = self._resolve_input_hw(settings, detector)
            detector.validate_input_hw(hw)
            if detector.backend != "none":
                secs = warmup(detector, hw)
                self._note(f"模型暖機完成（{secs * 1000:.0f} ms）")
            with self._lock:
                self._input_hw = hw
                self._model_info = detector.info()
            if self._stop_evt.is_set():
                return
            self._note("開啟資料來源…")
            if self._broker is not None and settings["source"]["type"] in cfg.HARDWARE_SOURCES:
                self._borrowed = settings["source"]["serial"] = self._broker.borrow(settings["source"]["serial"])
            source = create_source(settings, self.data_dir, self._broker and self._broker.open_guard)
            self._source = source
            t0 = time.perf_counter()
            source.open()
            self._note(f"資料來源就緒（{time.perf_counter() - t0:.2f} s）")
            with self._lock:
                self._source_info = source.describe()
        except (ModelError, SourceError, cfg.SettingsError) as exc:
            self._fail(str(exc))
            return
        except Exception as exc:
            logger.exception("啟動失敗")
            self._fail(f"啟動失敗：{type(exc).__name__}: {exc}")
            return
        if self._stop_evt.is_set():
            return

        pipelined = settings["source"]["pipelined"]
        self._queue = queue.Queue(maxsize=settings["source"]["queue_depth"]) if pipelined else None
        workers = [threading.Thread(target=self._process_loop, name="process", daemon=True)]
        if pipelined:
            workers.append(threading.Thread(target=self._acquire_loop, name="acquire", daemon=True))
        with self._lock:
            self._state = "running"
            self._started_at = time.time()
            self._image_cache.clear()
            self._recent.clear()
            self._by_fc.clear()
            self._history.clear()
            self._last_num_samples = None
        self.stats.reset()
        self.patrol.reset()
        self._threads.extend(workers)
        for t in workers:
            t.start()
        self._note("開始監控")

    # ── 執行緒 ──────────────────────────────────────────────────────────
    def _setup_thread(self, label: str, cpus_text: str) -> None:
        self.system.register_thread(threading.get_native_id(), label)
        cpus = cfg.parse_cpu_list(cpus_text)
        if cpus:
            try:
                os.sched_setaffinity(threading.get_native_id(), cpus)
            except OSError as exc:
                self._note(f"{label} 設定 CPU affinity 失敗：{exc}", level="warn")

    def _read_one(self) -> Frame | None:
        """讀一筆；連續失敗時重開來源，再失敗則停止。"""
        errors = 0
        while not self._stop_evt.is_set():
            try:
                frame = self._source.read()
                now = time.perf_counter()
                frame.timings["acquire.total"] = now - frame.capture_started
                self.stats.event("captured")
                samples = frame.iq.size if frame.iq is not None else (frame.spectrogram_params or {}).get("num_samples")
                if samples:
                    self.patrol.observe(frame.seq, round(frame.center_freq_hz / 1e6, 4), now,
                                        samples / frame.sample_rate_hz, frame.timings)
                return frame
            except SourceError as exc:
                errors += 1
                self.stats.count("source_errors")
                self.patrol.interrupt()
                self._note(str(exc), level="warn")
                if errors >= MAX_CONSECUTIVE_SOURCE_ERRORS:
                    try:
                        self._note("重新開啟資料來源…", level="warn")
                        self._source.close()
                        self._source.open()
                        errors = 0
                    except Exception as exc2:
                        self._fail(f"資料來源無法恢復：{exc2}")
                        return None
            except Exception as exc:
                logger.exception("來源讀取例外")
                self._fail(f"資料來源錯誤：{type(exc).__name__}: {exc}")
                return None
        return None

    def _acquire_loop(self) -> None:
        self._setup_thread("擷取執行緒", self.settings["runtime"]["acq_cpus"])
        try:
            while not self._stop_evt.is_set():
                frame = self._read_one()
                if frame is None:
                    break
                frame.info["_enqueued"] = time.perf_counter()
                while True:
                    try:
                        self._queue.put_nowait(frame)
                        break
                    except queue.Full:
                        try:
                            self._queue.get_nowait()
                            self.stats.count("dropped")
                        except queue.Empty:
                            pass
        finally:
            self.system.unregister_thread(threading.get_native_id())

    def _process_loop(self) -> None:
        settings = self.settings
        self._setup_thread("處理執行緒", settings["runtime"]["proc_cpus"])
        converter = stft.SpectrogramConverter(stft.StftParams.from_settings(settings["spectrogram"]))
        builder = None
        version = -1
        consecutive = 0
        next_due = time.perf_counter()
        try:
            while not self._stop_evt.is_set():
                if self._queue is not None:
                    try:
                        frame = self._queue.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    qwait = time.perf_counter() - frame.info.pop("_enqueued", time.perf_counter())
                else:
                    frame = self._read_one()
                    if frame is None:
                        break
                    qwait = 0.0
                with self._lock:
                    if version != self._live_version:
                        version = self._live_version
                        settings = copy.deepcopy(self._settings)
                        converter.set_params(stft.StftParams.from_settings(settings["spectrogram"]))
                        hw = self._resolve_input_hw(settings, self._detector)
                        self._input_hw = hw
                        m = settings["model"]
                        if builder is None or (builder.height, builder.width, builder.blur) != (*hw, m["blur"]):
                            builder = ModelInputBuilder(hw[0], hw[1], m["blur"])
                        if hasattr(self._detector, "set_thresholds"):
                            self._detector.set_thresholds(m["conf"], m["iou"])
                        self._window_info = converter.window_info
                        self._stft_engine = converter.engine
                try:
                    self._process(frame, qwait, converter, builder, settings)
                    consecutive = 0
                except Exception as exc:
                    consecutive += 1
                    self.stats.count("process_errors")
                    logger.exception("處理失敗")
                    self._note(f"處理失敗：{type(exc).__name__}: {exc}", level="warn")
                    if consecutive >= MAX_CONSECUTIVE_PROCESS_ERRORS:
                        self._fail(f"連續 {consecutive} 張處理失敗：{exc}")
                        break
                max_fps = settings["runtime"]["max_fps"]
                if max_fps > 0:
                    next_due = max(next_due + 1.0 / max_fps, time.perf_counter() - 1.0)
                    delay = next_due - time.perf_counter()
                    if delay > 0:
                        self._stop_evt.wait(delay)
        finally:
            self.system.unregister_thread(threading.get_native_id())

    def _process(self, frame: Frame, qwait: float, converter, builder, settings) -> None:
        perf = time.perf_counter
        timings = dict(frame.timings)
        timings["queue.wait"] = qwait
        m = settings["model"]
        t0 = perf()
        if frame.kind == KIND_IQ:
            spec_db, st = converter.convert(frame.iq, frame.sample_rate_hz, frame.bandwidth_hz)
            for k, v in st.items():
                timings[f"stft.{k}"] = v
            timings["stft.total"] = perf() - t0
            num_samples = int(frame.iq.size)
        else:
            spec_db = frame.spectrogram_db
            num_samples = (frame.spectrogram_params or {}).get("num_samples")
        t1 = perf()
        u8 = to_uint8(spec_db)
        t2 = perf()
        model_input, pt = builder.build(u8)
        t3 = perf()
        timings["pre.uint8"] = t2 - t1
        for k, v in pt.items():
            timings[f"pre.{k}"] = v
        timings["pre.total"] = t3 - t1
        raw = self._detector.infer(model_input)
        t4 = perf()
        dets = self._detector.postprocess(raw, m["conf"], m["iou"], m["unknown_suppress_iou"])
        t5 = perf()
        timings["model.infer"] = t4 - t3
        timings["model.post"] = t5 - t4
        timings["model.total"] = t5 - t3
        timings.update(self._detector.extra_timings())
        timings["process.total"] = t5 - t0
        timings["e2e"] = t5 - frame.capture_started
        self.stats.observe(timings)
        self.stats.event("processed")
        self.stats.count("detections", len(dets))

        det_out = self._describe_detections(dets, frame, num_samples)
        model_gray = model_input[:, :, 0].copy()
        fc_mhz = round(frame.center_freq_hz / 1e6, 4)
        entry = {
            "seq": frame.seq,
            "captured_at": frame.captured_at,
            "center_freq_mhz": fc_mhz,
            "gain_db": frame.gain_db,
            "kind": frame.kind,
            "spectrogram_shape": list(spec_db.shape),
            "spectrogram_db_range": [float(spec_db.min()), float(spec_db.max())],
            "input_hw": list(builder.height_width),
            "info": {k: v for k, v in frame.info.items() if not k.startswith("_")},
            "detections": det_out,
            "u8": u8,
            "model_gray": model_gray,
        }
        with self._lock:
            if num_samples:
                self._last_num_samples = num_samples
            self._last_frame = frame
            self._last_spec_db = spec_db if frame.kind != KIND_IQ else None
            self._latest = entry
            self._recent.append(entry)
            slot = self._by_fc.pop(fc_mhz, None) or {"latest": None, "last_hit": None, "count": 0, "hits": 0}
            slot["latest"] = entry
            slot["count"] += 1
            if det_out:
                slot["last_hit"] = entry
                slot["hits"] += 1
            self._by_fc[fc_mhz] = slot            # 移到最後＝最近更新
            while len(self._by_fc) > MAX_FC_SLOTS:
                self._by_fc.popitem(last=False)
            self._history.append({
                "seq": frame.seq, "t": frame.captured_at, "fc": round(frame.center_freq_hz / 1e6, 3),
                "acq": timings.get("acquire.total", 0) * 1e3,
                "queue": qwait * 1e3,
                "stft": timings.get("stft.total", 0) * 1e3,
                "pre": timings["pre.total"] * 1e3,
                "infer": timings["model.infer"] * 1e3,
                "post": timings["model.post"] * 1e3,
                "proc": timings["process.total"] * 1e3,
                "e2e": timings["e2e"] * 1e3,
                "n": len(dets),
            })
            if frame.source in ("bladerf", "bladerf_stft"):
                self._source_info = self._source.describe() if self._source else self._source_info

    def _describe_detections(self, dets, frame: Frame, num_samples: int | None) -> list[dict]:
        mh, mw = self._input_hw
        duration = (num_samples / frame.sample_rate_hz) if num_samples else self.settings["rf"]["capture_ms"] / 1e3
        out = []
        for d in dets:
            x1, y1, x2, y2 = d.bbox
            nx1, nx2 = max(0.0, x1 / mw), min(1.0, x2 / mw)
            ny1, ny2 = max(0.0, y1 / mh), min(1.0, y2 / mh)
            cx = (nx1 + nx2) / 2
            bw = frame.bandwidth_hz
            out.append({
                "class_id": d.class_id,
                "class_name": d.class_name,
                "score": round(d.score, 4),
                "box_n": [nx1, ny1, nx2, ny2],
                # signal_fc = fc − bw/2 + xn·bw
                "signal_fc_mhz": round((frame.center_freq_hz - bw / 2 + cx * bw) / 1e6, 3),
                "bandwidth_mhz": round((nx2 - nx1) * bw / 1e6, 3),
                "t_start_ms": round(ny1 * duration * 1e3, 3),
                "t_end_ms": round(ny2 * duration * 1e3, 3),
            })
        return out

    # ── 查詢 ────────────────────────────────────────────────────────────
    def _note(self, text: str, level: str = "info") -> None:
        with self._lock:
            self._messages.append({"t": time.time(), "level": level, "text": text})
        getattr(logger, "warning" if level == "warn" else level if level == "error" else "info")(text)

    def _probe_devices(self) -> dict:
        det = self._detector
        out = det.sample_telemetry() if det is not None else {}
        info = (self._source_info or {}) if self._source is not None else {}
        if info.get("rfic_temp_c") is not None:
            out["bladerf_temp_c"] = info["rfic_temp_c"]
        return out

    def geometry(self, settings: dict | None = None) -> dict:
        settings = settings or self.settings
        params = stft.StftParams.from_settings(settings["spectrogram"])
        profile = rp.RxProfile.from_settings(settings["rf"])
        with self._lock:
            n = self._last_num_samples if self.active and self._last_num_samples else profile.num_samples
        if settings["source"]["type"] == "bladerf_stft":
            geo = stft_geometry(settings["rf"]["stft_bins"], frame_count(profile.capture_s))
        else:
            geo = stft.geometry(params, n, profile.sample_rate_hz, profile.bandwidth_hz)
        geo["model_input_hw"] = list(self._input_hw)
        if geo["frames"] and geo["freq_bins"]:
            geo["resize_ratio"] = [self._input_hw[0] / geo["frames"], self._input_hw[1] / geo["freq_bins"]]
        return geo

    def status(self) -> dict:
        settings = self.settings
        with self._lock:
            latest = _summary(self._latest)
            state = {
                "state": self._state,
                "error": self._error,
                "messages": list(self._messages)[-40:],
                "started_at": self._started_at,
                "source": dict(self._source_info),
                "model": dict(self._model_info),
                "input_hw": list(self._input_hw),
                "window": dict(self._window_info),
                "stft_engine": self._stft_engine or settings["spectrogram"]["engine"],
            }
        if settings["source"]["type"] == "bladerf_stft":
            state["window"] = window_info(settings["rf"]["stft_bins"])
            state["stft_engine"] = "FPGA"
        summary = self.stats.summary()
        counters = summary["counters"]
        state.update({
            "settings": settings,
            "geometry": self.geometry(settings),
            "latest": latest,
            "stats": summary,
            "patrol": self.patrol.snapshot(),
            "throughput": {
                "capture_fps": self.stats.rate("captured"),
                "process_fps": self.stats.rate("processed"),
                "captured": counters.get("captured", 0),
                "processed": counters.get("processed", 0),
                "dropped": counters.get("dropped", 0),
                "detections": counters.get("detections", 0),
                "source_errors": counters.get("source_errors", 0),
                "process_errors": counters.get("process_errors", 0),
            },
            "system": self.system.latest(),
            "time": time.time(),
        })
        return state

    def history(self, since: int = 0) -> dict:
        with self._lock:
            frames = [h for h in self._history if h["seq"] > since]
        return {"frames": frames, "rounds": self.patrol.rounds_since(since), "system": self.system.history()[-300:]}

    def options(self) -> dict:
        from .dsp.windows import WINDOW_LABELS
        return {
            "models": list_models(self.model_dirs),
            "model_dirs": [str(d) for d in self.model_dirs],
            "backends": installed_backends(),
            "iq_files": list_files(self.data_dir / "iq", IQ_EXTS),
            "spectrogram_files": list_files(self.data_dir / "spectrogram", SPEC_EXTS),
            "sources": SOURCE_LABELS,
            "windows": WINDOW_LABELS,
            "engines": {"torch": stft.torch is not None, "numpy": True},
            "profile": rp.profile_summary(),
            "defaults": cfg.defaults(),
            "colormaps": list(rd.COLORMAPS),
        }

    def detections_view(self) -> dict:
        """多頻點偵測頁：每個中心頻率最新一張與最近一次有偵測的一張（不含影像）。"""
        settings = self.settings
        with self._lock:
            slots = [{"fc_mhz": fc, "count": s["count"], "hits": s["hits"],
                      "latest": _summary(s["latest"]), "last_hit": _summary(s["last_hit"])}
                     for fc, s in self._by_fc.items()]
            state = self._state
        return {"state": state, "time": time.time(), "slots": slots,
                "frequencies_mhz": settings["rf"]["frequencies_mhz"], "hop": settings["rf"]["hop"],
                "source_type": settings["source"]["type"]}

    def _find_entry(self, seq: int | None) -> dict | None:
        with self._lock:
            if seq is None:
                return self._latest
            if self._latest is not None and self._latest["seq"] == seq:
                return self._latest
            for e in self._recent:
                if e["seq"] == seq:
                    return e
            for slot in self._by_fc.values():
                for e in (slot["latest"], slot["last_hit"]):
                    if e is not None and e["seq"] == seq:
                        return e
        return None

    def render_image(self, which: str, *, seq: int | None = None, rotate: bool, boxes: bool,
                     colormap: str, long_side: int = rd.DISPLAY_LONG_SIDE,
                     min_narrow: int = rd.MIN_NARROW_SIDE) -> tuple[bytes, int] | None:
        """畫出指定 seq（省略＝最新）的時頻圖或模型輸入；回傳 (JPEG, seq)。
        指定的 seq 已不在記憶體時回傳 None（避免把別張的圖配上這張的偵測表）。"""
        entry = self._find_entry(seq)
        if entry is None:
            return (rd.placeholder(), -1) if seq is None else None
        key = (which, entry["seq"], rotate, boxes, colormap, long_side, min_narrow)
        with self._lock:
            data = self._image_cache.get(key)
            if data is not None:
                self._image_cache.move_to_end(key)
                return data, entry["seq"]
        src = entry["u8"] if which == "spectrogram" else entry["model_gray"]
        data = rd.render(src, entry["detections"], colormap=colormap, rotate=rotate, boxes=boxes,
                         long_side=long_side, min_narrow=min_narrow)
        with self._lock:
            self._image_cache[key] = data
            while len(self._image_cache) > IMAGE_CACHE_SIZE:
                self._image_cache.popitem(last=False)
        return data, entry["seq"]

    def image(self, which: str, *, rotate: bool, boxes: bool, colormap: str) -> bytes:
        return self.render_image(which, rotate=rotate, boxes=boxes, colormap=colormap)[0]

    def reset_stats(self) -> None:
        self.stats.reset()
        self.patrol.reset()
        with self._lock:
            self._history.clear()
            for slot in self._by_fc.values():
                slot["count"] = slot["hits"] = 0

    def save_snapshot(self) -> dict:
        """把最新一筆 IQ（或時頻圖）存進 data/，之後可用檔案來源重播。"""
        with self._lock:
            frame, spec = self._last_frame, self._last_spec_db
        if frame is None:
            raise SourceError("還沒有資料可存")
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(frame.captured_at))
        fc = frame.center_freq_hz / 1e6
        meta = {"sample_rate_hz": frame.sample_rate_hz, "bandwidth_hz": frame.bandwidth_hz,
                "center_freq_mhz": fc, "gain_db": frame.gain_db, "source": frame.source,
                "captured_at": frame.captured_at}
        if frame.iq is not None:
            root = self.data_dir / "iq"
            name = f"cap_{stamp}_{fc:.1f}MHz_{frame.seq}"
            root.mkdir(parents=True, exist_ok=True)
            frame.iq.astype(np.complex64).tofile(root / f"{name}.cf32")
            (root / f"{name}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
            return {"file": f"{name}.cf32", "dir": "data/yolo/iq"}
        root = self.data_dir / "spectrogram"
        name = f"spec_{stamp}_{fc:.1f}MHz_{frame.seq}"
        root.mkdir(parents=True, exist_ok=True)
        np.save(root / f"{name}.npy", spec)
        meta.update(frame.spectrogram_params or {})
        (root / f"{name}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {"file": f"{name}.npy", "dir": "data/yolo/spectrogram"}

    def export(self) -> dict:
        status = self.status()
        return {k: status[k] for k in ("settings", "geometry", "stats", "throughput", "system",
                                       "model", "source", "window", "stft_engine", "time")}

    def shutdown(self) -> None:
        self.stop()
        self.system.stop()


def _summary(entry: dict | None) -> dict | None:
    """結果去掉影像陣列，給 JSON。"""
    if entry is None:
        return None
    return {k: v for k, v in entry.items() if k not in ("u8", "model_gray")}
