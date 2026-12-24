"""前端放大模組：經 Arduino R4（r4_lna_fw 韌體）切換載板的濾波器與 LNA 級數。

載板上是一顆 MCP23017，16 個輸出決定走哪一路濾波器、經過幾級放大。韌體以 USB 序列埠收一行指令、回一行結果：
``ID``、``RAW``（讀暫存器）、``SET <hex16>``（寫入並回讀核對）、``VOLT`` 與 ``SCAN``（接線診斷）。

只在需要時讀取（開頁面、切換、手動、任務開始），不定時輪詢：收訊時 I2C 的動作可能成為干擾。
每次用完就關閉序列埠，原本的 ``lna.py`` 仍可使用。只用標準函式庫。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import select
import termios
import threading
import time
from pathlib import Path

logger = logging.getLogger("bladerf_monitor.frontend")

ARDUINO_VID = "2341"
R4_PIDS = {"0074", "0069", "1002", "006d"}   # Nano R4、UNO R4 Minima、UNO R4 WiFi（兩種 USB 韌體）
TTY_CLASS = Path("/sys/class/tty")
TIMEOUT_S = 2.0
SCAN_TIMEOUT_S = 5.0
MIN_PULLUP_PCT = 50       # 閒置電位低於這個比例代表沒有外部上拉，SCAN 會逐一等到逾時（最久數分鐘），所以不做

# MCP23017_GPIO_對應表_正式版.xlsx：高位元組是 GPA、低位元組是 GPB；依序是直通、1 級、2 級
FILTERS = {
    "840": ("840 MHz", (0xA426, 0x5C36, 0x5BD6)),
    "1440": ("1440 MHz", (0xA42A, 0x5C3A, 0x5BDA)),
    "2400": ("2400 MHz", (0xA424, 0x5C34, 0x5BD4)),
    "5200": ("5200/5800 MHz", (0xA428, 0x5C38, 0x5BD8)),
    "T1": ("T1", (0xA425, 0x5C35, 0x5BD5)),
    "T2": ("T2", (0xA429, 0x5C39, 0x5BD9)),
}
STAGES = ("直通", "1 級", "2 級")
STATES = {value: (key, stage) for key, (_, values) in FILTERS.items() for stage, value in enumerate(values)}

ERRORS = {
    "NO_BOARD": "Arduino 找不到前端載板（I2C 0x20–0x27 沒有回應），請檢查 A4、A5、5V、GND 接線",
    "MULTIPLE_BOARDS": "I2C 上有超過一片載板，一次只支援一片",
    "IO": "I2C 傳輸失敗",
    "VERIFY": "寫入後讀回的值不一致",
    "WRITE_DISABLED": "韌體是唯讀版本，不能切換",
    "BAD_VALUE": "韌體不接受這個數值",
}


class FrontEndError(ValueError):
    """訊息會直接顯示在網頁上。"""


def list_boards() -> list[dict]:
    """接在這台主機上的 Arduino R4；只看 sysfs，不開啟序列埠。"""
    boards = []
    for tty in sorted(TTY_CLASS.glob("ttyACM*")):
        usb = (tty / "device").resolve().parent

        def read(name: str) -> str:
            try:
                return (usb / name).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return ""
        if read("idVendor") == ARDUINO_VID and read("idProduct").lower() in R4_PIDS:
            boards.append({"id": read("serial") or tty.name, "name": read("product") or "Arduino R4", "port": f"/dev/{tty.name}",
                           "instance": f"{read('busnum')}-{read('devnum')}"})   # 重新插拔後會變
    return boards


class Link:
    """一次連線：開啟序列埠並確認韌體。"""

    def __init__(self, port: str):
        self._port = port
        self._buffer = b""
        try:
            self._fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError as exc:
            raise FrontEndError(f"沒有權限開啟 {port}，請把執行 Monitor 的使用者加入 dialout 群組後重新登入") from exc
        except OSError as exc:
            raise FrontEndError(f"無法開啟 {port}：{exc.strerror}") from exc
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            attrs = termios.tcgetattr(self._fd)
            attrs[0] = attrs[1] = attrs[3] = 0                                   # 不轉換任何字元、不回應
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[4] = attrs[5] = termios.B115200
            termios.tcsetattr(self._fd, termios.TCSANOW, attrs)
            termios.tcflush(self._fd, termios.TCIFLUSH)
            self.identity = self._identify()
        except BlockingIOError as exc:
            self.close()
            raise FrontEndError(f"{port} 正由其他程式使用") from exc
        except termios.error as exc:
            self.close()
            raise FrontEndError(f"無法設定 {port}：{exc}") from exc
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Link:
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        os.close(self._fd)

    def _send(self, text: str) -> None:
        try:
            os.write(self._fd, text.encode("ascii"))
        except OSError as exc:
            raise FrontEndError(f"{self._port} 已中斷：{exc.strerror}") from exc

    def _line(self, deadline: float) -> str | None:
        """下一行；逾時是 None。"""
        while b"\n" not in self._buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self._fd], [], [], left)[0]:
                return None
            try:
                data = os.read(self._fd, 256)
            except BlockingIOError:
                continue
            except OSError as exc:
                raise FrontEndError(f"{self._port} 已中斷：{exc.strerror}") from exc
            if not data:
                raise FrontEndError(f"{self._port} 已中斷")
            self._buffer += data
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line.decode("ascii", "replace").strip()

    def _identify(self) -> dict:
        """先送空行清掉韌體裡沒收完的指令；上次逾時後才到的回應在這裡略過。"""
        self._send("\nID\n")
        deadline = time.monotonic() + TIMEOUT_S
        while (line := self._line(deadline)) is not None:
            if line.startswith("OK ID R4_LNA"):
                return _fields(line)
        raise FrontEndError(f"{self._port} 沒有回應，或不是 r4_lna_fw 韌體")

    def ask(self, command: str, timeout: float = TIMEOUT_S) -> dict:
        """送一個指令，回傳 ``OK`` 那行的 key=value。"""
        self._send(command + "\n")
        line = self._line(time.monotonic() + timeout)
        if line is None:
            raise FrontEndError(f"{self._port} 回應逾時；I2C 可能沒有上拉電壓，請檢查載板的供電與接線")
        parts = line.split()
        if parts[:1] == ["ERR"]:
            code = parts[1] if len(parts) > 1 else ""
            raise FrontEndError(f"{ERRORS.get(code, '前端放大模組回報錯誤')}（{line}）")
        if parts[:2] != ["OK", command.split()[0]]:
            raise FrontEndError(f"無法解析的回應：{line!r}")
        return _fields(line)


def _fields(line: str) -> dict:
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


def _read_state(link: Link) -> dict:
    raw = link.ask("RAW")
    try:
        iodir, gpio, olat = (int(raw[key], 16) for key in ("iodir", "gpio", "olat"))
        address = raw["addr"]
    except (KeyError, ValueError) as exc:
        raise FrontEndError(f"無法解析的回應：{raw}") from exc
    key, stage = STATES.get(gpio, (None, None)) if iodir == 0 else (None, None)
    return {"filter": key, "stage": stage, "unset": iodir == 0xFFFF, "address": address,
            "iodir": f"{iodir:04X}", "gpio": f"{gpio:04X}", "olat": f"{olat:04X}", "mismatch": iodir == 0 and gpio != olat,
            "firmware": link.identity.get("fw"), "writable": link.identity.get("write") == "1"}


class FrontEnd:
    """目前選用的模組與最近一次讀到的狀態。選用哪一片存在 path。"""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()      # 一次一個連線
        self._board: tuple | None = None   # 狀態是從哪一片（以及哪一次插上）讀到的
        self._state: dict | None = None
        self._error: str | None = None
        self._read_at: float | None = None
        self.changes = 0                   # 濾波或級數變過幾次；任務用來判斷途中有沒有切換

    # ── 選擇 ──────────────────────────────────────────────
    def _saved(self) -> str | None:
        try:
            return json.loads(self._path.read_text(encoding="utf-8")).get("board")
        except (OSError, ValueError, AttributeError):
            return None

    def _pick(self, boards: list[dict]) -> dict | None:
        if len(boards) == 1:
            return boards[0]
        saved = self._saved() if boards else None
        return next((b for b in boards if b["id"] == saved), None)

    def select(self, board_id) -> dict:
        """接了多片時選要用的那一片。"""
        if board_id not in [b["id"] for b in list_boards()]:
            raise FrontEndError("找不到這片 Arduino")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps({"board": board_id}), encoding="utf-8")
        temp.replace(self._path)
        return self.status(refresh=True)

    # ── 狀態 ──────────────────────────────────────────────
    def latest(self) -> dict:
        """最近一次讀到的狀態，不碰硬體。unread 表示換了一片或重新插上，還沒讀過。"""
        boards = list_boards()
        board = self._pick(boards)
        fresh = _identity(board) == self._board
        return {"boards": boards, "selected": board and board["id"], "port": board and board["port"], "unread": board is not None and not fresh,
                "state": self._state if board and fresh else None, "error": self._error if board and fresh else None,
                "read_at": self._read_at if board and fresh else None}

    def status(self, refresh: bool = False) -> dict:
        """refresh 為 False 時只在沒讀過的時候讀取。"""
        with self._lock:
            board = self._pick(list_boards())
            if board and (refresh or _identity(board) != self._board):
                try:
                    with Link(board["port"]) as link:
                        self._store(board, _read_state(link))
                except FrontEndError as exc:
                    self._store(board, None, str(exc))
        return self.latest()

    def _store(self, board: dict, state: dict | None, error: str | None = None) -> None:
        def setting(value):
            return value and (value["filter"], value["stage"], value["gpio"])
        if self._state is not None and setting(state) != setting(self._state):
            self.changes += 1
        self._board, self._state, self._error, self._read_at = _identity(board), state, error, time.time()

    def brief(self) -> dict | None:
        """寫進歷史紀錄與錄製檔的簡短內容；沒有接模組或讀不到時是 None。"""
        state = self.latest()["state"]
        if state is None:
            return None
        label = FILTERS[state["filter"]][0] if state["filter"] else None
        return {"filter": state["filter"], "label": label, "stage": state["stage"], "gpio": state["gpio"]}

    def before_task(self) -> None:
        """任務開始前重讀一次（約 5 ms）。上次讀取就失敗的不再試，免得每次開始都要等逾時。"""
        if self.latest()["error"] is None:
            self.status(refresh=True)

    # ── 控制 ──────────────────────────────────────────────
    def set(self, key, stage) -> dict:
        """同時設定濾波與級數；只接受對應表內的組合。"""
        if not isinstance(key, str) or key not in FILTERS:
            raise FrontEndError(f"濾波需為 {'、'.join(FILTERS)}")
        if not isinstance(stage, int) or isinstance(stage, bool) or not 0 <= stage < len(STAGES):
            raise FrontEndError("放大級數需為 0（直通）、1 或 2")
        state = error = None
        with self._lock:
            board = self._need_board()
            try:
                with Link(board["port"]) as link:
                    try:
                        link.ask(f"SET {FILTERS[key][1][stage]:04X}")
                    except FrontEndError as exc:
                        error = exc
                    state = _read_state(link)      # 寫入失敗也要知道實際停在哪個狀態
            except FrontEndError as exc:
                error = error or exc
            self._store(board, state, None if state else str(error))
        if error is not None:
            logger.warning("front end: %s", error)
            raise error
        logger.info("front end: %s, %s", FILTERS[key][0], STAGES[stage])
        return self.latest()

    def diagnose(self) -> dict:
        """接線診斷：開機時量到的 I2C 閒置電位，以及掃描到的位址。不改變輸出。"""
        with self._lock, Link(self._need_board()["port"]) as link:
            volt = {key: int(value) for key, value in link.ask("VOLT").items()}
            pulled_up = min(volt.get("sda_pct", 0), volt.get("scl_pct", 0)) >= MIN_PULLUP_PCT
            found = link.ask("SCAN", SCAN_TIMEOUT_S)["addrs"] if pulled_up else None
        return {"volt": volt, "pulled_up": pulled_up, "addresses": found and ([] if found == "none" else found.split(","))}

    def _need_board(self) -> dict:
        boards = list_boards()
        board = self._pick(boards)
        if board is None:
            raise FrontEndError("接了多片 Arduino R4，請先選擇要用的那一片" if boards else "找不到 Arduino R4，請確認 USB 已接上")
        return board


def _identity(board: dict | None) -> tuple | None:
    return board and (board["id"], board["instance"])


def describe() -> dict:
    """網頁要用的對應表。"""
    return {"filters": [{"key": key, "label": label, "values": [f"{v:04X}" for v in values]} for key, (label, values) in FILTERS.items()],
            "stages": list(STAGES)}
