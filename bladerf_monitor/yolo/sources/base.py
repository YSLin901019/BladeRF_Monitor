"""資料來源介面。

新增來源只要：
1. 繼承 ``FrameSource``，設定 ``provides``（``KIND_IQ`` 或 ``KIND_SPECTROGRAM``）；
2. 實作 ``open`` / ``read`` / ``close``，``read`` 回傳 ``Frame``；
3. 在 ``sources/__init__.py`` 的 ``_factories`` 與 ``SOURCE_LABELS`` 註冊。
管線、計時、前端都不必改。``bladerf_stft`` 與 ``spectrogram_file`` 是「來源直接給時頻圖」的例子。
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod

from ..frames import KIND_IQ, Frame


class SourceError(RuntimeError):
    """來源無法開啟或讀取；訊息直接顯示給使用者。"""


class FrameSource(ABC):
    name = "base"
    label = "base"
    provides = KIND_IQ

    def __init__(self, settings: dict):
        self._settings = settings
        self._lock = threading.Lock()
        self._pending_rf: dict | None = None
        self._seq = 0

    @abstractmethod
    def open(self) -> None:
        """開啟裝置或檔案。可能耗時（例如 quick tune 預載）。"""

    @abstractmethod
    def read(self) -> Frame:
        """取得下一筆資料（阻塞）。"""

    def close(self) -> None:
        """釋放資源；可重複呼叫。"""

    def describe(self) -> dict:
        """裝置／檔案資訊，給前端顯示。"""
        return {"name": self.name, "label": self.label, "provides": self.provides}

    def update_rf(self, rf: dict) -> None:
        """執行中更新 RF 設定（頻點、增益、輪巡）；在下一次 read 前套用。"""
        with self._lock:
            self._pending_rf = dict(rf)

    def _take_pending_rf(self) -> dict | None:
        with self._lock:
            rf, self._pending_rf = self._pending_rf, None
            return rf

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq
