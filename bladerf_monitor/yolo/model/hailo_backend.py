"""Hailo（HailoRT 5.x）推論後端，推論方式與 ismartwave HailoModel 相同：
VDevice → create_infer_model(HEF) → 輸出設 FLOAT32 → configure → 每次 create_bindings + run。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import numpy as np

from ..hw_holders import HAILO_DEVICE, busy_hint, holders_of
from . import yolo_decode
from .base import Detector, ModelError
from .crypto import decrypt_to_shm

logger = logging.getLogger("bladerf_monitor.yolo.hailo")

RUN_TIMEOUT_MS = 10000


class HailoDetector(Detector):
    backend = "hailo"

    def __init__(self, path: str, settings: dict, ismartwave_dir: Path | None = None):
        super().__init__(path, settings)
        self._ismartwave_dir = ismartwave_dir
        self._plain_path: str | None = None
        self._tmp_path: str | None = None
        self._vdevice = None
        self._infer_model = None
        self._configured = None
        self._input_shape = None
        self._outputs: dict[str, np.ndarray] = {}
        self._pairs = []
        self._lock = threading.Lock()   # close 與溫度探針（系統取樣執行緒）互斥

    @property
    def fixed_input_hw(self):
        return tuple(self._input_shape[:2]) if self._input_shape is not None else None

    def load(self) -> None:
        os.environ.setdefault("HAILO_MONITOR", "0")
        try:
            from hailo_platform import FormatType, VDevice
        except Exception as exc:
            raise ModelError(f"無法載入 hailo_platform：{exc}") from exc
        path = Path(self.path)
        if path.name.endswith(".enc"):
            self._tmp_path = decrypt_to_shm(path, self._ismartwave_dir)
            self._plain_path = self._tmp_path
        else:
            self._plain_path = str(path)
        try:
            self._vdevice = VDevice()
        except Exception as exc:
            self.close()
            hint = busy_hint(holders_of(HAILO_DEVICE))
            raise ModelError(f"無法開啟 Hailo 裝置：{exc}。{hint}".strip()) from exc
        try:
            im = self._infer_model = self._vdevice.create_infer_model(self._plain_path)
            for name in im.output_names:
                im.output(name).set_format_type(FormatType.FLOAT32)
            self._configured = im.configure()
            self._input_name = im.input_names[0]
            self._input_shape = tuple(int(x) for x in im.input(self._input_name).shape)
            shapes = {n: tuple(im.output(n).shape) for n in im.output_names}
            self._outputs = {n: np.empty(s, dtype=np.float32) for n, s in shapes.items()}
            self._pairs = yolo_decode.pair_heads(shapes, self._input_shape[0])
            ncls = {shapes[c][-1] for _, c, _ in self._pairs}
            if ncls and max(ncls) != len(self.class_names):
                logger.warning("模型有 %s 個類別，設定的類別名稱有 %d 個", ncls, len(self.class_names))
        except ModelError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise ModelError(f"載入 HEF 失敗：{exc}") from exc
        self._output_shapes = shapes

    def infer(self, image_hwc: np.ndarray):
        bindings = self._configured.create_bindings()
        bindings.input(self._input_name).set_buffer(image_hwc)
        for name, buf in self._outputs.items():
            bindings.output(name).set_buffer(buf)
        self._configured.run([bindings], RUN_TIMEOUT_MS)
        return self._outputs

    def postprocess(self, raw, conf, iou, unknown_suppress_iou):
        return yolo_decode.postprocess(raw, self._pairs, self.class_names, conf, iou, unknown_suppress_iou)

    def close(self) -> None:
        # HailoRT 5 實測：先以 __exit__ 丟掉底層 configured infer model，再 release VDevice。
        # 呼叫 shutdown() 或只 del 包裝物件會讓 release 逾時（HAILO_TIMEOUT），
        # 之後同一行程再開 VDevice 會 HAILO_CONNECTION_REFUSED。
        with self._lock:
            configured, vdevice = self._configured, self._vdevice
            self._configured = self._infer_model = self._vdevice = None
            if configured is not None:
                try:
                    configured.__exit__(None, None, None)
                except Exception:
                    logger.debug("釋放 configured infer model 失敗", exc_info=True)
            if vdevice is not None:
                try:
                    vdevice.release()
                except Exception:
                    logger.debug("釋放 VDevice 失敗", exc_info=True)
        if self._tmp_path:
            try:
                os.unlink(self._tmp_path)
            except OSError:
                pass
            self._tmp_path = None

    def info(self) -> dict:
        info = super().info()
        info.update({
            "model_file": Path(self.path).name,
            "encrypted": Path(self.path).name.endswith(".enc"),
            "input_shape": list(self._input_shape) if self._input_shape else None,
            "outputs": {n: list(s) for n, s in getattr(self, "_output_shapes", {}).items()},
            "heads": [{"bbox": b, "cls": c, "stride": s} for b, c, s in self._pairs],
        })
        try:
            ids = self._vdevice.get_physical_devices_ids() if self._vdevice else []
            info["device_ids"] = list(ids)
        except Exception:
            pass
        return info

    def sample_telemetry(self) -> dict:
        with self._lock:
            if self._vdevice is None:
                return {}
            try:
                dev = self._vdevice.get_physical_devices()[0]
                temp = dev.control.get_chip_temperature()
                return {"hailo_temp_c": round(float(max(temp.ts0_temperature, temp.ts1_temperature)), 1)}
            except Exception:
                return {}
