"""巡頻的切換損失：每次換頻有多久沒在收訊號，以及整輪頻點花的時間。

在擷取執行緒記錄，所以佇列滿而丟掉的那些張也算在內。
"""

from __future__ import annotations

import threading
import time
from collections import deque

from ...stats import EMBEDDED, Cycle, Switch

RECEIVING = frozenset({"rf.capture", "rf.iwave", "rf.stft", "src.wait"})   # 含訊號本身長度的階段
ROUND_LIMIT = 600


class PatrolStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._switches: dict[tuple[float, float], Switch] = {}
            self._rounds: deque[dict] = deque(maxlen=ROUND_LIMIT)
            self._total = Cycle()
            self._last: Cycle | None = None
            self._forget()

    def _forget(self) -> None:
        self._previous: tuple[float, float] | None = None    # 上一張的 (頻點, 收完的時間)
        self._seen: set[float] = set()
        self._round = Cycle()

    def interrupt(self) -> None:
        """來源出錯：重試或重開的時間不算切換損失，這一輪也不算數。"""
        with self._lock:
            self._forget()

    def observe(self, seq: int, fc_mhz: float, ended: float, air_s: float, timings: dict[str, float]) -> None:
        """收完一張。ended 是收完的時間 (perf_counter)，air_s 是這張涵蓋的訊號長度。"""
        with self._lock:
            previous, self._previous = self._previous, (fc_mhz, ended)
            if previous is None:        # 第一張不知道之前從何時開始
                return
            if fc_mhz in self._seen:
                self._finish_round(seq)
            source, last = previous
            interval = ended - last
            loss = max(0.0, interval - air_s)
            parts = [(key, value) for key, value in timings.items() if key not in RECEIVING and key != "acquire.total"]
            embedded = sum(value for key, value in timings.items() if key in RECEIVING) - air_s
            if embedded > 0:
                parts.append((EMBEDDED, embedded))
            total = sum(value for _, value in parts)
            if total > loss > 0:        # 串流不停的時候，轉換與接收同時進行，各段加起來會超過真正沒收的時間
                parts = [(key, value * loss / total) for key, value in parts]
            elif loss == 0:
                parts = []
            else:
                parts.append(("其他", loss - total))
            self._switches.setdefault((source, fc_mhz), Switch()).add(loss, 0.0, parts)
            self._seen.add(fc_mhz)
            current = self._round
            current.count = 1
            current.wall += interval
            current.receive += interval - loss
            for key, value in parts:
                current.spend(fc_mhz, key, value)
            current.spend(fc_mhz, "收訊", interval - loss)

    def _finish_round(self, seq: int) -> None:
        done, self._round, self._seen = self._round, Cycle(), set()
        self._last = done
        self._total.add(done)
        row = done.row()
        self._rounds.append({"seq": seq, "t": time.time(), "count": self._total.count,
                             **{key: row[key] for key in ("wall_ms", "receive_ms", "loss_ms")}})

    def rounds_since(self, seq: int) -> list[dict]:
        with self._lock:
            return [r for r in self._rounds if r["seq"] > seq]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "switches": [{"from": source, "to": target, **data.row()}
                             for (source, target), data in self._switches.items()],
                "cycle": {"count": self._total.count, "average": self._total.row(), "last": self._last.row()}
                if self._last else None,
            }
