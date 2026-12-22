"""非 Hailo 的後端：不推論（只量時頻圖與前處理），以及 Ultralytics（.pt，CPU）。"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from .base import Detector, ModelError
from .yolo_decode import Detection


class NullDetector(Detector):
    """不跑模型：用來單獨量測擷取、時頻圖與前處理，或 Hailo 被佔用時先看其他段。"""

    backend = "none"

    def load(self) -> None:
        pass

    def infer(self, image_hwc):
        return None

    def postprocess(self, raw, conf, iou, unknown_suppress_iou):
        return []

    def info(self) -> dict:
        return {"backend": self.backend, "path": "none", "note": "不推論，只量測前段"}


class UltralyticsDetector(Detector):
    """Ultralytics YOLO 權重（.pt），在 CPU 上跑。NMS 用 ultralytics 自己的（依類別），與 Hailo 後端的不同。"""

    backend = "ultralytics"

    def __init__(self, path: str, settings: dict):
        super().__init__(path, settings)
        self._model = None
        self._hw = (settings["model"]["input_height"], settings["model"]["input_width"])
        self._speed: dict = {}
        self._conf = settings["model"]["conf"]
        self._iou = settings["model"]["iou"]

    def validate_input_hw(self, hw):
        if hw[0] % 32 or hw[1] % 32:
            raise ModelError("Ultralytics 模型輸入的高、寬須為 32 的倍數")
        self._hw = tuple(hw)

    def load(self) -> None:
        try:
            from ultralytics import YOLO
        except Exception as exc:
            raise ModelError(f"無法載入 ultralytics：{exc}") from exc
        try:
            self._model = YOLO(self.path, task="detect")
        except Exception as exc:
            raise ModelError(f"載入模型失敗：{exc}") from exc
        names = getattr(self._model, "names", None)
        if isinstance(names, dict) and names:
            self.class_names = [names[i] for i in sorted(names)]

    def set_thresholds(self, conf: float, iou: float) -> None:
        self._conf, self._iou = conf, iou

    def infer(self, image_hwc: np.ndarray):
        results = self._model.predict(image_hwc, imgsz=list(self._hw), conf=self._conf, iou=self._iou,
                                      device="cpu", verbose=False)
        self._speed = dict(getattr(results[0], "speed", {}) or {})
        return results[0]

    def postprocess(self, raw, conf, iou, unknown_suppress_iou):
        out = []
        boxes = getattr(raw, "boxes", None)
        if boxes is None:
            return out
        for xyxy, score, cid in zip(boxes.xyxy.cpu().numpy(), boxes.conf.cpu().numpy(),
                                    boxes.cls.cpu().numpy().astype(int)):
            name = self.class_names[cid] if cid < len(self.class_names) else f"class_{cid}"
            out.append(Detection(xyxy.tolist(), float(score), int(cid), name))
        return out

    def extra_timings(self) -> dict:
        mapping = {"preprocess": "model.ul_pre", "inference": "model.ul_infer",
                   "postprocess": "model.ul_post"}
        return {mapping[k]: v / 1000.0 for k, v in self._speed.items() if k in mapping}

    def close(self) -> None:
        self._model = None

    def info(self) -> dict:
        info = super().info()
        info.update({"model_file": Path(self.path).name, "input_shape": [*self._hw, 3],
                     "note": "CPU 推論；NMS 為 ultralytics 依類別 NMS"})
        return info


def warmup(detector: Detector, hw: tuple[int, int], runs: int = 2) -> float:
    """暖機推論（第一次推論常含初始化成本），回傳秒數。"""
    dummy = np.zeros((hw[0], hw[1], 3), dtype=np.uint8)
    t0 = time.perf_counter()
    for _ in range(runs):
        detector.infer(dummy)
    return time.perf_counter() - t0
