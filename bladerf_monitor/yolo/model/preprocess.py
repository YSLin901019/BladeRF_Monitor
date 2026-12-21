"""dB 時頻圖 → 模型輸入，與 ismartwave 相同：

1. YoloRecognizer.__spec_dbm_to_uint8：cv2.normalize(NORM_MINMAX) → uint8（每張獨立正規化）
2. HailoModel.transform_cv2：GaussianBlur(3×3, σ=1.0) → resize(INTER_LINEAR) → 灰階複製 3 通道
"""

from __future__ import annotations

import time

import cv2
import numpy as np


def to_uint8(spec_db: np.ndarray) -> np.ndarray:
    spec_db = np.ascontiguousarray(spec_db)
    return cv2.normalize(spec_db, None, alpha=0, beta=255,
                         norm_type=cv2.NORM_MINMAX, dtype=cv2.CV_8U)


class ModelInputBuilder:
    """建立 (H, W, 3) uint8 輸入；buffer 重用。"""

    def __init__(self, height: int, width: int, blur: bool = True):
        self.height, self.width, self.blur = int(height), int(width), bool(blur)
        self._buffer = np.empty((self.height, self.width, 3), dtype=np.uint8)

    @property
    def height_width(self) -> tuple[int, int]:
        return self.height, self.width

    def build(self, image_u8: np.ndarray) -> tuple[np.ndarray, dict]:
        perf = time.perf_counter
        t0 = perf()
        if self.blur:
            image_u8 = cv2.GaussianBlur(image_u8, (3, 3), 1.0)
        t1 = perf()
        if image_u8.shape[:2] != (self.height, self.width):
            image_u8 = cv2.resize(image_u8, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        t2 = perf()
        buf = self._buffer
        buf[:, :, 0] = image_u8
        buf[:, :, 1] = image_u8
        buf[:, :, 2] = image_u8
        t3 = perf()
        return buf, {"blur": t1 - t0, "resize": t2 - t1, "channels": t3 - t2}
