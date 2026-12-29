"""HTTP 伺服器：靜態網頁與 JSON API（只用標準函式庫）。"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, device, fpga, frontend, playback, system
from .bench import Bench
from .chain import DEFAULT_CHAIN, DEFAULT_IWAVE_CHAIN, DEFAULT_STFT_CHAIN, validate_chain, validate_transmit
from .decode import DECODE_BANDS
from .lab import Lab, usable, validate_recipe
from .library import Libraries
from .receive import BUFFER_SIZES, DEFAULT_ENVIRONMENT
from .recording import RecordingStore
from .session import Session
from .versions import Versions

logger = logging.getLogger("bladerf_monitor.server")

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/detections": ("index.html", "text/html; charset=utf-8"),  # 多頻點偵測的全螢幕版面
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/help.js": ("help.js", "text/javascript; charset=utf-8"),
    "/fpga.js": ("fpga.js", "text/javascript; charset=utf-8"),
    "/wifi.js": ("wifi.js", "text/javascript; charset=utf-8"),
    "/lab.js": ("lab.js", "text/javascript; charset=utf-8"),
    "/frontend.js": ("frontend.js", "text/javascript; charset=utf-8"),
    "/iqrec.js": ("iqrec.js", "text/javascript; charset=utf-8"),
    "/tx.js": ("tx.js", "text/javascript; charset=utf-8"),
    "/versions.js": ("versions.js", "text/javascript; charset=utf-8"),
    "/perf.js": ("perf.js", "text/javascript; charset=utf-8"),
    "/dash.js": ("dash.js", "text/javascript; charset=utf-8"),
    "/charts.js": ("charts.js", "text/javascript; charset=utf-8"),
    "/yolo.js": ("yolo.js", "text/javascript; charset=utf-8"),
    "/yolo-help.js": ("yolo-help.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
MAX_BODY = 256 * 1024
HISTORY_LIMIT = 100  # 保留最近幾次執行的摘要
YOLO_PREFIX = "/api/yolo/"
LAB_PREFIX = "/api/lab/"
IQ_PREFIX = "/api/iq/"
FRONTEND_PREFIX = "/api/frontend/"
VERSIONS_PREFIX = "/api/versions/"
YOLO_NAME = "YOLO 辨識"
DEVICE_PATH = re.compile(r"^/api/devices/([0-9A-Za-z]{1,64})/([a-z_]+)$")


class NotFound(Exception):
    pass


class YoloUnavailable(ValueError):
    """缺少 YOLO 需要的套件；其他功能不受影響。"""


class Monitor:
    """所有裝置的工作階段、已儲存的任務鏈，以及 YOLO 辨識。"""

    def __init__(self, presets_path: Path, session_factory=Session, list_devices=device.list_devices,
                 history_path: Path | None = None, yolo_args=None):
        self._presets_path = presets_path
        self._history_path = history_path or presets_path.with_name("history.json")
        self._session_factory = session_factory
        self._list_devices = list_devices
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()  # 開關裝置與列舉不可同時進行
        self.device_lock = self._lock  # YOLO 自己開啟裝置時也要持有
        self._lent: str | None = None  # 正由 YOLO 或版本管理使用的裝置
        self._lent_to = YOLO_NAME
        self._yolo_args = yolo_args
        self._yolo = None  # 第一次用到才建立
        self._yolo_lock = threading.Lock()
        self._history_lock = threading.Lock()
        self._load = system.LoadRecorder(self._probe_board)
        self._host = system.host_info()
        self.fpga_table = fpga.load_table()
        self.bench = Bench(presets_path.with_name("bench.json"))
        self.libraries = Libraries(presets_path.with_name("library.json"))
        self.recordings = RecordingStore(presets_path.with_name("recordings"))
        self.lab = Lab(presets_path.with_name("lab"), self.recordings, self.libraries)
        self.versions = Versions(presets_path.parent, self.fpga_table, self.libraries, self)
        self.front_end = frontend.FrontEnd(presets_path.with_name("front_end.json"))
        self.next_library: str | None = None  # 關閉後要改用的 libbladeRF
        self.request_restart = None           # 由 __main__ 設定：關閉伺服器並重新啟動

    def devices(self) -> list[dict]:
        with self._lock:
            found = {d["serial"]: {**d, "present": True} for d in self._list_devices()}
            for serial, session in self._sessions.items():
                entry = found.setdefault(serial, {"serial": serial, "present": False})
                entry["connected"] = True
                entry["running"] = session.running
                entry["info"] = session.info
            if self._lent in found:
                found[self._lent]["lent_to"] = self._lent_to
        return sorted(found.values(), key=lambda d: d["serial"])

    def session(self, serial: str) -> Session:
        with self._lock:
            session = self._sessions.get(serial)
        if session is None:
            raise NotFound("裝置尚未連接")
        return session

    def connect(self, serial: str) -> Session:
        with self._lock:
            if serial not in self._sessions:
                if serial == self._lent:
                    raise ValueError(f"bladeRF 正由 {self._lent_to}使用，" + (f"請先停止 {YOLO_NAME}" if self._lent_to == YOLO_NAME else "請等它結束"))
                session = self._session_factory(serial)
                session.on_finish = self.add_history
                session.recordings = self.recordings
                session.host_usage = self._load.usage
                session.front_end = self.front_end
                self._sessions[serial] = session
            return self._sessions[serial]

    def disconnect(self, serial: str) -> None:
        session = self.session(serial)
        if session.lent_to:
            raise ValueError(f"bladeRF 正由 {session.lent_to}使用，請先停止 {session.lent_to}")
        session.close()
        with self._lock:
            self._sessions.pop(serial, None)

    # YOLO 辨識
    def yolo(self):
        """YOLO 引擎；第一次呼叫時才載入 opencv、torch 等套件。"""
        with self._yolo_lock:
            if self._yolo is None:
                try:
                    from .yolo import service
                except ImportError as exc:
                    raise YoloUnavailable(f"{YOLO_NAME}需要的套件沒有裝好（{exc}）。目前的 Python 是 {sys.executable}，"
                                          "安裝方式見 README 的「YOLO 辨識」") from exc
                self._yolo = service.create_engine(self._presets_path.with_name("yolo"), self._yolo_args,
                                                   broker=service.DeviceBroker(self))
            return self._yolo

    def yolo_state(self) -> dict | None:
        """給其他頁面看的簡短狀態；還沒用過 YOLO 時是 None。"""
        engine = self._yolo
        return engine and {"active": engine.active, "serial": engine.borrowed}

    def lend_device(self, serial: str, borrower: str = YOLO_NAME) -> str:
        """把裝置讓給 borrower，回傳實際的序號。serial 空白時用已連接的裝置，都沒連接就用找到的第一片。"""
        with self._lock:
            if self._lent:
                raise ValueError(f"bladeRF 正由 {self._lent_to}使用")
            if not serial:
                serial = next(iter(self._sessions), None) or next((d["serial"] for d in self._list_devices()), None)
                if serial is None:
                    raise device.DeviceError("找不到 bladeRF，請檢查 USB 連線")
            session = self._sessions.get(serial)
            if session is not None:
                session.lend(borrower)
            self._lent, self._lent_to = serial, borrower
        return serial

    def take_back_device(self, serial: str) -> None:
        with self._lock:
            self._lent = None
            session = self._sessions.get(serial)
            if session is None:
                return
            try:
                session.take_back()
            except Exception as exc:
                logger.warning("cannot reopen %s: %s", serial, exc)
                self._sessions.pop(serial)
                session.close()
                raise device.DeviceError(f"{self._lent_to}結束後無法接回 bladeRF，已改為未連接：{exc}") from exc

    def _yolo_active(self) -> bool:
        return self._yolo is not None and self._yolo.active

    def start_bench(self) -> dict:
        with self._lock:
            if self.versions.running:
                raise ValueError("正在載入影像或建置 libbladeRF，請等它結束")
            busy = any(session.running for session in self._sessions.values()) or self._yolo_active()
        self.bench.start(busy)
        return self.bench.status()

    def start_lab(self, kind: str, body: dict) -> dict:
        """回放與測試會用掉大部分的 CPU，不和裝置任務同時跑，免得主機來不及收資料。"""
        with self._lock:
            if any(session.running for session in self._sessions.values()) or self._yolo_active():
                raise ValueError("裝置任務執行中，請先停止再開始回放或測試")
            if self.versions.running:
                raise ValueError("正在載入影像或建置 libbladeRF，請等它結束")
        return self.lab.start(kind, body)

    def check_idle(self) -> None:
        """
        Raises:
            ValueError: 有裝置任務、YOLO 辨識或回放在執行。
        """
        with self._lock:
            if any(session.running for session in self._sessions.values()) or self._yolo_active() or self.lab.running:
                raise ValueError("裝置任務、YOLO 辨識或回放執行中，請先停止")
            if self.bench.status()["running"]:
                raise ValueError("速度測試執行中，請等它結束")

    def restart_with(self, prefix: str) -> None:
        """切換 libbladeRF 並重新啟動；給背景工作用，不經過網頁請求。"""
        self.switch_library(prefix, own_job=True)
        self.request_restart()

    def switch_library(self, prefix, own_job: bool = False) -> dict:
        """改用另一份 libbladeRF：記下選擇後重新啟動，已連接的裝置會先釋放。"""
        if self.request_restart is None:
            raise ValueError("這個執行方式不支援切換 libbladeRF")
        with self._lock:
            if self.next_library is not None:
                raise ValueError("正在重新啟動")
            if any(session.running for session in self._sessions.values()):
                raise ValueError("任務執行中，請先停止再切換")
            if self._yolo_active():
                raise ValueError(f"{YOLO_NAME}執行中，請先停止再切換")
            if self.bench.status()["running"]:
                raise ValueError("速度測試執行中，請等它結束再切換")
            if self.lab.running:
                raise ValueError("回放或 SNR 測試執行中，請先停止再切換")
            if self.versions.running and not own_job:
                raise ValueError("正在載入影像或建置 libbladeRF，請等它結束再切換")
            self.libraries.select(prefix)
            self.next_library = prefix
        return {"instance": self.libraries.instance}

    def _probe_board(self) -> dict:
        """只看已經讀到的裝置狀態，不碰硬體。"""
        for session in list(self._sessions.values()):
            temperature = (session.telemetry or {}).get("rfic_temp_c")
            if temperature is not None and not session.lent_to:
                return {"rfic": round(temperature, 1)}
        return {}

    def close(self) -> None:
        for session in list(self._sessions.values()):
            session.stop()      # 正在發射時要馬上關掉 TX，不等下面的工作結束
        self._load.close()
        self.versions.close()
        self.lab.stop(wait=15)
        if self._yolo is not None:
            self._yolo.shutdown()
        for serial in list(self._sessions):
            try:
                self.disconnect(serial)
            except Exception:
                logger.exception("failed to close %s", serial)

    def system(self, since: float = 0.0) -> dict:
        return {
            "host": self._host,
            "load": self._load.latest(),
            "loads": self._load.since(since),
            "yolo": self.yolo_state(),
            "front_end": self.front_end.latest(),
            "versions_running": self.versions.running,
            "software": {**system.software_versions(), "monitor": __version__,
                         "libbladerf": device.library_version(),
                         "libbladerf_path": device.library_path()},
            "time": time.time(),
        }

    # 執行歷史
    def history(self) -> list[dict]:
        try:
            data = json.loads(self._history_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _write_history(self, runs: list[dict]) -> None:
        self._history_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._history_path.with_suffix(".tmp")
        temp.write_text(json.dumps(runs, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temp.replace(self._history_path)

    def add_history(self, summary: dict) -> None:
        with self._history_lock:
            runs = self.history()
            runs.append({"id": uuid.uuid4().hex[:12], **summary})
            self._write_history(runs[-HISTORY_LIMIT:])

    def delete_history(self, ids: list | None) -> list[dict]:
        """ids 為 None 代表全部刪除。"""
        if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
            raise ValueError("ids 格式錯誤")
        with self._history_lock:
            runs = [] if ids is None else [r for r in self.history() if r.get("id") not in ids]
            self._write_history(runs)
        return runs

    # 任務鏈範本
    def presets(self) -> dict:
        try:
            return json.loads(self._presets_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def save_preset(self, name: str, chain: dict | None) -> dict:
        """chain 為 None 代表刪除。"""
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise ValueError("名稱需為 1 到 60 個字")
        with self._lock:
            presets = self.presets()
            if chain is None:
                presets.pop(name.strip(), None)
            else:
                presets[name.strip()] = validate_chain(chain)
            self._presets_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._presets_path.with_suffix(".tmp")
            temp.write_text(json.dumps(presets, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self._presets_path)
        return presets


def _first(query: dict, key: str, cast, default=None):
    try:
        return cast(query[key][0])
    except (KeyError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"BladeRFMonitor/{__version__}"
    monitor: Monitor  # 由 make_server 設定

    def log_message(self, fmt, *args):
        logger.debug("%s %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = HTTPStatus.OK, headers: dict | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers)

    def _dispatch(self, route) -> None:
        """route() 自己送出回應時回傳 None。"""
        try:
            data = route()
            if data is not None:
                self._json(data)
        except NotFound as exc:
            self._json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except (ValueError, device.DeviceError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.exception("request failed: %s", self.path)
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in STATIC_FILES:
            name, content_type = STATIC_FILES[url.path]
            self._send(HTTPStatus.OK, (STATIC_DIR / name).read_bytes(), content_type)
            return
        if url.path.startswith(YOLO_PREFIX):
            self._dispatch(lambda: self._get_yolo(url.path.removeprefix(YOLO_PREFIX), parse_qs(url.query)))
            return
        self._dispatch(lambda: self._get(url.path, parse_qs(url.query)))

    def _get_yolo(self, name: str, query: dict):
        engine = self.monitor.yolo()
        from .yolo import api
        result = api.get(engine, name, query)
        if result is None:
            raise NotFound("沒有這個 API，或這張影像已不在記憶體中")
        if isinstance(result[0], bytes):
            self._send(HTTPStatus.OK, *result)
        else:
            self._json(result[0], headers=result[1])

    def _get(self, path: str, query: dict):
        monitor = self.monitor
        if path == "/api/devices":
            return {"devices": monitor.devices(), "libbladerf": device.library_version(),
                    "libbladerf_path": device.library_path(), "version": __version__}
        if path == "/api/presets":
            return {"presets": monitor.presets(), "default": DEFAULT_CHAIN,
                    "default_iwave": DEFAULT_IWAVE_CHAIN, "default_stft": DEFAULT_STFT_CHAIN,
                    "bands": DECODE_BANDS, "environment": DEFAULT_ENVIRONMENT, "buffer_sizes": BUFFER_SIZES}
        if path == "/api/system":
            return monitor.system(_first(query, "since", float, 0.0))
        if path == "/api/history":
            return {"runs": monitor.history()}
        if path == "/api/fpga":
            return monitor.fpga_table
        if path == "/api/libraries":
            return monitor.libraries.status()
        if path == "/api/bench":
            return monitor.bench.status()
        if path.startswith(LAB_PREFIX):
            return self._get_lab(path.removeprefix(LAB_PREFIX), query)
        if path.startswith(IQ_PREFIX):
            return self._get_iq(path.removeprefix(IQ_PREFIX), query)
        if path == FRONTEND_PREFIX + "status":
            return {**monitor.front_end.status(refresh=_first(query, "refresh", int, 0) == 1), **frontend.describe()}
        if path == VERSIONS_PREFIX + "list":
            return monitor.versions.status(refresh=_first(query, "refresh", int, 0) == 1)
        if path == VERSIONS_PREFIX + "job":
            return {"job": monitor.versions.job(), "instance": monitor.libraries.instance}
        match = DEVICE_PATH.match(path)
        if match and match.group(2) == "live":
            session = monitor.session(match.group(1))
            if not session.running:
                session.refresh_telemetry()
            return session.live(
                _first(query, "iq_since", int, 0), _first(query, "sweep_since", int, 0),
                _first(query, "step", int), _first(query, "lo", float), _first(query, "hi", float),
                min(max(_first(query, "points", int, 1200), 100), 4000),
                _first(query, "runs_since", int), _first(query, "frames_since", int, 0))
        if match and match.group(2) == "info":
            return monitor.session(match.group(1)).info
        raise NotFound("沒有這個 API")

    def _get_lab(self, name: str, query: dict):
        monitor = self.monitor
        if name == "status":
            return monitor.lab.status()
        if name == "list":
            return {"recordings": monitor.lab.recordings(), "results": monitor.lab.results(), "disk": monitor.recordings.usage(),
                    **monitor.lab.status()}
        if name == "decoders":
            return {"decoders": monitor.lab.decoders()}
        if name == "result":
            return monitor.lab.result(_first(query, "id", str))
        if name == "preview":
            recipe = {"mode": _first(query, "mode", str, "distance"), "background": _first(query, "background", str),
                      "drop_db": _first(query, "drop_db", float, 0.0)}
            return monitor.lab.preview(_first(query, "id", str), _first(query, "t", float, 0.0),
                                       _first(query, "ms", float, 5.0), validate_recipe(recipe))
        raise NotFound("沒有這個 API")

    def _get_iq(self, name: str, query: dict):
        """IQ 錄製頁：磁碟空間、錄製檔與回放。"""
        store = self.monitor.recordings
        if name == "list":
            return {"recordings": [{**r, "decodable": usable(r)} for r in store.list()], "disk": store.usage()}
        if name == "disk":
            return store.usage()
        key = _first(query, "id", str)
        if name == "meta":
            return {"meta": store.get(key), "path": str(store.path(key).resolve())}
        if name == "overview":
            return playback.overview(store, key, _first(query, "from", float, 0.0), _first(query, "to", float))
        if name == "frame":
            return playback.frame(store, key, _first(query, "t", float, 0.0), _first(query, "ms", float, 5.0))
        raise NotFound("沒有這個 API")

    def _post_iq(self, name: str, body: dict):
        if name == "update":
            return self.monitor.lab.update_recording(body.get("id"), body)
        if name == "delete":
            self.monitor.lab.delete_recording(body.get("id"))     # 解碼實驗室正在用的不能刪
            return self.monitor.recordings.usage()
        raise NotFound("沒有這個 API")

    def _post_frontend(self, name: str, body: dict):
        """前端放大模組：切換濾波與級數、選擇模組、接線診斷。"""
        front_end = self.monitor.front_end
        if name == "set":
            return front_end.set(body.get("filter"), body.get("stage"))
        if name == "select":
            return front_end.select(body.get("board"))
        if name == "diagnose":
            return front_end.diagnose()
        raise NotFound("沒有這個 API")

    def _post_lab(self, name: str, body: dict):
        monitor = self.monitor
        if name in ("play", "test", "export"):
            return monitor.start_lab(name, body)
        if name == "stop":
            monitor.lab.stop()
        elif name == "recording/update":
            return monitor.lab.update_recording(body.get("id"), body)
        elif name == "recording/delete":
            monitor.lab.delete_recording(body.get("id"))
        elif name == "result/rename":
            monitor.lab.rename(body.get("id"), body.get("name"))
        elif name == "result/delete":
            monitor.lab.delete(body.get("ids"))
        else:
            raise NotFound("沒有這個 API")
        return monitor.lab.status()

    def do_POST(self):
        self._dispatch(self._post)
        if self.monitor.next_library is not None:  # 回應送出後才關閉
            self.monitor.request_restart()

    def _post(self):
        # 只收 application/json：其他網站的表單無法在不經 CORS 預檢下送出
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.close_connection = True
            raise ValueError("Content-Type 必須是 application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise ValueError("請求內容過大")
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("請求內容格式錯誤")
        path = urlparse(self.path).path
        monitor = self.monitor
        if path.startswith(YOLO_PREFIX):
            engine = monitor.yolo()
            from .yolo import api
            result = api.post(engine, path.removeprefix(YOLO_PREFIX), body)
            if result is None:
                raise NotFound("沒有這個 API")
            return result
        if path == "/api/presets":
            return {"presets": monitor.save_preset(body.get("name"), body.get("chain"))}
        if path == "/api/history/delete":
            return {"runs": monitor.delete_history(None if body.get("all") else body.get("ids"))}
        if path == "/api/libraries/select":
            return monitor.switch_library(body.get("id"))
        if path == "/api/bench/start":
            return monitor.start_bench()
        if path.startswith(LAB_PREFIX):
            return self._post_lab(path.removeprefix(LAB_PREFIX), body)
        if path.startswith(IQ_PREFIX):
            return self._post_iq(path.removeprefix(IQ_PREFIX), body)
        if path.startswith(FRONTEND_PREFIX):
            return self._post_frontend(path.removeprefix(FRONTEND_PREFIX), body)
        if path == VERSIONS_PREFIX + "load":
            return {"job": monitor.versions.load(body)}
        if path == VERSIONS_PREFIX + "build":
            return {"job": monitor.versions.build(body.get("version"))}
        match = DEVICE_PATH.match(path)
        if not match:
            raise NotFound("沒有這個 API")
        serial, action = match.groups()
        if action == "connect":
            return monitor.connect(serial).status()
        if action == "disconnect":
            monitor.disconnect(serial)
            return {"ok": True}
        session = monitor.session(serial)
        if action == "start":
            if monitor.lab.running:
                raise ValueError("回放或 SNR 測試執行中，會佔用大部分的 CPU，請先停止再開始裝置任務")
            source = body.get("source", "chain")
            if source == "tx" and body.get("confirm") is not True:
                raise ValueError("開始發射前要先確認發射的環境")
            session.start((validate_transmit if source == "tx" else validate_chain)(body.get("chain")), source, body.get("label", ""))
        elif action == "stop":
            session.stop()
        elif action == "reset_stats":
            session.reset_stats()
        elif action == "reset_hold":
            session.reset_hold()
        else:
            raise NotFound("沒有這個 API")
        return session.status()


def make_server(host: str, port: int, monitor: Monitor) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"monitor": monitor})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
