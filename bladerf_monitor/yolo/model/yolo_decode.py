"""YOLOv8 風格（DFL）多 head 輸出解碼與 NMS，邏輯與 ismartwave HailoModel 相同。

差異：bbox／cls head 以 shape 配對（bbox 通道 = 4×reg_max、stride = 輸入高 / 輸出高），
不依賴輸出名稱排序，換別的 HEF 也能用。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

REG_MAX = 16


@dataclass
class Detection:
    bbox: list[float]   # x1, y1, x2, y2（模型輸入座標）
    score: float
    class_id: int
    class_name: str


def pair_heads(output_shapes: dict[str, tuple], input_h: int) -> list[tuple[str, str, int]]:
    """回傳 [(bbox_name, cls_name, stride), ...]，依 stride 由小到大。"""
    by_hw: dict[tuple[int, int], dict[str, str]] = {}
    for name, shape in output_shapes.items():
        shape = tuple(int(x) for x in shape)
        if len(shape) == 4:
            shape = shape[1:]
        h, w, c = shape
        slot = by_hw.setdefault((h, w), {})
        slot["bbox" if c == 4 * REG_MAX else "cls"] = name
    pairs = []
    for (h, _w), slot in by_hw.items():
        if "bbox" not in slot or "cls" not in slot:
            raise ValueError(f"無法配對輸出 head（{h}×{_w}）：需要 bbox(64 通道) 與 cls 各一")
        pairs.append((slot["bbox"], slot["cls"], int(round(input_h / h))))
    return sorted(pairs, key=lambda p: p[2])


def _dfl(bbox_raw: np.ndarray) -> np.ndarray:
    exp = np.exp(bbox_raw - bbox_raw.max(axis=-1, keepdims=True))
    soft = exp / exp.sum(axis=-1, keepdims=True)
    return (soft * np.arange(REG_MAX, dtype=np.float32)).sum(axis=-1)


def decode_heads(outputs: dict[str, np.ndarray], pairs, conf: float):
    logit_thr = np.log(conf / (1.0 - conf))
    boxes_all, scores_all, classes_all = [], [], []
    for bbox_key, cls_key, stride in pairs:
        bbox_out, cls_out = outputs[bbox_key], outputs[cls_key]
        if bbox_out.ndim == 4:
            bbox_out = bbox_out[0]
        if cls_out.ndim == 4:
            cls_out = cls_out[0]
        h, w = bbox_out.shape[:2]
        max_logits = cls_out.max(axis=-1)
        ys, xs = np.where(max_logits >= logit_thr)
        if len(ys) == 0:
            continue
        class_ids = cls_out[ys, xs].argmax(axis=-1)
        scores = 1.0 / (1.0 + np.exp(-max_logits[ys, xs]))
        dist = _dfl(bbox_out.reshape(h, w, 4, REG_MAX)[ys, xs])
        x1 = (xs + 0.5 - dist[:, 0]) * stride
        y1 = (ys + 0.5 - dist[:, 1]) * stride
        x2 = (xs + 0.5 + dist[:, 2]) * stride
        y2 = (ys + 0.5 + dist[:, 3]) * stride
        boxes_all.append(np.stack([x1, y1, x2, y2], axis=-1))
        scores_all.append(scores)
        classes_all.append(class_ids)
    if not boxes_all:
        return None
    return np.concatenate(boxes_all), np.concatenate(scores_all), np.concatenate(classes_all)


def nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1) * (y2 - y1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(int(i))
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
        order = order[np.where(iou <= iou_thr)[0] + 1]
    return keep


def _max_iou(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    if len(a) == 0:
        return np.empty((0,), dtype=np.float32)
    if len(b) == 0:
        return np.zeros((len(a),), dtype=np.float32)
    ix1 = np.maximum(a[:, 0:1], b[:, 0])
    iy1 = np.maximum(a[:, 1:2], b[:, 1])
    ix2 = np.minimum(a[:, 2:3], b[:, 2])
    iy2 = np.minimum(a[:, 3:4], b[:, 3])
    inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
    area_a = np.maximum(0.0, a[:, 2:3] - a[:, 0:1]) * np.maximum(0.0, a[:, 3:4] - a[:, 1:2])
    area_b = np.maximum(0.0, b[:, 2] - b[:, 0]) * np.maximum(0.0, b[:, 3] - b[:, 1])
    return (inter / (area_a + area_b - inter + 1e-6)).max(axis=1).astype(np.float32)


def select(boxes, scores, classes, iou_thr: float, unknown_id: int, unknown_suppress_iou: float):
    """Known 優先的 class-agnostic NMS：Unknown 自己 NMS 後，再被 Known 依 IoU 壓掉。"""
    if unknown_id < 0:
        return np.array(nms(boxes, scores, iou_thr), dtype=np.int64)
    known = np.where(classes != unknown_id)[0]
    unknown = np.where(classes == unknown_id)[0]
    kept: list[int] = []
    kept_known = np.empty((0,), dtype=np.int64)
    if known.size:
        kept_known = known[np.array(nms(boxes[known], scores[known], iou_thr), dtype=np.int64)]
        kept.extend(kept_known.tolist())
    if unknown.size:
        kept_unknown = unknown[np.array(nms(boxes[unknown], scores[unknown], iou_thr), dtype=np.int64)]
        if kept_known.size and kept_unknown.size:
            mx = _max_iou(boxes[kept_unknown], boxes[kept_known])
            kept_unknown = kept_unknown[mx < unknown_suppress_iou]
        kept.extend(kept_unknown.tolist())
    keep = np.array(kept, dtype=np.int64)
    if keep.size:
        keep = keep[np.argsort(scores[keep])[::-1]]
    return keep


def postprocess(outputs, pairs, class_names: list[str], conf: float, iou: float,
                unknown_suppress_iou: float, unknown_name: str = "Unknown") -> list[Detection]:
    decoded = decode_heads(outputs, pairs, conf)
    if decoded is None:
        return []
    boxes, scores, classes = decoded
    unknown_id = class_names.index(unknown_name) if unknown_name in class_names else -1
    keep = select(boxes, scores, classes, iou, unknown_id, unknown_suppress_iou)
    out = []
    for idx in keep:
        cid = int(classes[idx])
        out.append(Detection(boxes[idx].tolist(), float(scores[idx]), cid,
                             class_names[cid] if cid < len(class_names) else f"class_{cid}"))
    return out
