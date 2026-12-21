"""YOLO 頁面的 JSON API，由 ``server`` 掛在 ``/api/yolo/`` 底下。

GET  status                 目前狀態、設定、各段統計、系統資源
GET  history?since=N        每張圖的耗時紀錄（畫趨勢圖）
GET  options                可選的模型、檔案、窗函數、主系統 RF 參數
GET  detections             多頻點偵測：每個中心頻率最新／最近一次有偵測的結果
GET  image/<spectrogram|model_input>.jpg?seq=N&rotate=0|1&boxes=0|1&cmap=viridis&size=900&narrow=220
                            seq 省略＝最新；指定的 seq 已不在記憶體時沒有這張。回應標頭 X-Frame-Seq
GET  export                 匯出目前統計（JSON 下載）
POST start | stop | stats/reset | snapshot
POST settings               JSON patch，例如 {"spectrogram": {"fft_size": 512}}
"""

from __future__ import annotations

import math
import time

import numpy as np

from .model import ModelError
from .pipeline import Engine
from .render import COLORMAPS
from .sources import SourceError

IMAGES = {"image/spectrogram.jpg": "spectrogram", "image/model_input.jpg": "model_input"}
IMAGE_SIZE_RANGE = (240, 1800)


def plain(obj):
    """轉成 JSON 能表示的型別；NaN / inf → None。"""
    if isinstance(obj, dict):
        return {k: plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [plain(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return plain(obj.tolist())
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj if obj is None or isinstance(obj, (str, int)) else str(obj)


def _int(query: dict, key: str, default: int) -> int:
    try:
        return int(query[key][0])
    except (KeyError, ValueError):
        return default


def _image(engine: Engine, which: str, query: dict):
    cmap = (query.get("cmap") or ["viridis"])[0]
    if cmap not in COLORMAPS:
        raise ValueError("未知的色階")
    seq = _int(query, "seq", -1)
    size = min(max(_int(query, "size", 900), IMAGE_SIZE_RANGE[0]), IMAGE_SIZE_RANGE[1])
    out = engine.render_image(which, seq=seq if seq >= 0 else None, rotate=_int(query, "rotate", 0) == 1,
                              boxes=_int(query, "boxes", 1) == 1, colormap=cmap, long_side=size,
                              min_narrow=min(max(_int(query, "narrow", 220), 32), size))
    return out and (out[0], "image/jpeg", {"X-Frame-Seq": str(out[1])})


def get(engine: Engine, name: str, query: dict):
    """回傳 (資料, 額外標頭)；影像是 (bytes, 型別, 標頭)；沒有這個 API 或這張影像時是 None。"""
    if name in IMAGES:
        return _image(engine, IMAGES[name], query)
    if name == "status":
        return plain(engine.status()), {}
    if name == "history":
        return plain(engine.history(_int(query, "since", 0))), {}
    if name == "options":
        return plain(engine.options()), {}
    if name == "detections":
        return plain(engine.detections_view()), {}
    if name == "export":
        filename = time.strftime("yolo_monitor_%Y%m%d_%H%M%S.json")
        return plain(engine.export()), {"Content-Disposition": f'attachment; filename="{filename}"'}
    return None


def post(engine: Engine, name: str, body: dict):
    """回傳要送出的資料；沒有這個 API 時是 None。設定或操作不合法時拋 ValueError。"""
    try:
        if name == "start":
            engine.start()
        elif name == "stop":
            engine.stop()
        elif name == "stats/reset":
            engine.reset_stats()
        elif name == "settings":
            return plain(engine.apply_settings(body))
        elif name == "snapshot":
            return engine.save_snapshot()
        else:
            return None
    except (ModelError, SourceError) as exc:
        raise ValueError(str(exc)) from exc
    return {"ok": True}
