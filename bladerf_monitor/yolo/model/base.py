"""推論後端介面。新增後端：繼承 Detector，在 model/__init__.py 依副檔名註冊。"""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np

from .yolo_decode import Detection


class ModelError(RuntimeError):
    """模型無法載入或推論失敗；訊息直接顯示給使用者。"""


class Detector(ABC):
    backend = "base"

    def __init__(self, path: str, settings: dict):
        self.path = path
        self.class_names = list(settings["model"]["class_names"])

    @property
    def fixed_input_hw(self) -> tuple[int, int] | None:
        """模型固定的輸入尺寸 (H, W)；None 表示可調。"""
        return None

    def validate_input_hw(self, hw: tuple[int, int]) -> None:
        """不支援此輸入尺寸時拋 ModelError。"""
        fixed = self.fixed_input_hw
        if fixed is not None and tuple(hw) != tuple(fixed):
            raise ModelError(f"此模型輸入固定為 {fixed[0]}×{fixed[1]}（H×W），無法改成 {hw[0]}×{hw[1]}")

    @abstractmethod
    def load(self) -> None: ...

    @abstractmethod
    def infer(self, image_hwc: np.ndarray):
        """執行推論，回傳原始輸出（交給 postprocess）。"""

    @abstractmethod
    def postprocess(self, raw, conf: float, iou: float, unknown_suppress_iou: float) -> list[Detection]: ...

    def close(self) -> None:
        pass

    def info(self) -> dict:
        return {"backend": self.backend, "path": self.path, "class_names": self.class_names}

    def sample_telemetry(self) -> dict:
        """低頻率讀取的裝置狀態（溫度等），不可放在熱路徑。"""
        return {}

    def extra_timings(self) -> dict:
        """後端自己量到的細項（秒），例如 ultralytics 的 speed。"""
        return {}
