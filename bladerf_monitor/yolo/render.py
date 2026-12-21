"""把最新一張時頻圖／模型輸入畫成 JPEG（含偵測框），只在前端要圖時才做，不佔處理執行緒。"""

from __future__ import annotations

import cv2
import numpy as np

COLORMAPS = {
    "viridis": cv2.COLORMAP_VIRIDIS,
    "gray": None,
    "turbo": cv2.COLORMAP_TURBO,
    "inferno": cv2.COLORMAP_INFERNO,
}
DISPLAY_LONG_SIDE = 900
MIN_NARROW_SIDE = 220
BOX_COLORS = [(80, 220, 255), (90, 255, 120), (255, 170, 60), (255, 90, 200),
              (120, 140, 255), (40, 200, 200), (200, 200, 60), (255, 255, 255)]


def render(image_u8: np.ndarray, detections: list[dict], *, colormap: str = "viridis",
           rotate: bool = False, boxes: bool = True, long_side: int = DISPLAY_LONG_SIDE,
           min_narrow: int = MIN_NARROW_SIDE, quality: int = 85) -> bytes:
    """image_u8：(時間, 頻率) 灰階。detections 的座標為 0–1 正規化（x=頻率、y=時間）。
    min_narrow：窄邊（頻率軸）至少幾個像素，太窄時拉寬，框和字才看得清楚。"""
    h, w = image_u8.shape[:2]
    scale = long_side / max(h, w)
    out_w, out_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    # 窄邊太窄時放大，框和字才看得清楚
    if min(out_w, out_h) < min_narrow:
        if out_w < out_h:
            out_w = min_narrow
        else:
            out_h = min_narrow
    img = cv2.resize(image_u8, (out_w, out_h), interpolation=cv2.INTER_AREA)
    cmap = COLORMAPS.get(colormap)
    img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) if cmap is None else cv2.applyColorMap(img, cmap)
    if boxes:
        for i, det in enumerate(detections):
            x1, y1, x2, y2 = det["box_n"]
            p1 = (int(x1 * out_w), int(y1 * out_h))
            p2 = (int(x2 * out_w), int(y2 * out_h))
            color = BOX_COLORS[det.get("class_id", i) % len(BOX_COLORS)]
            cv2.rectangle(img, p1, p2, color, 2)
    if rotate:
        # 時間改成由左到右、頻率由下到上（高頻在上）
        img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    if boxes:
        _labels(img, detections, out_w, out_h, rotate)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise RuntimeError("JPEG 編碼失敗")
    return buf.tobytes()


def _labels(img, detections, out_w, out_h, rotate):
    for i, det in enumerate(detections):
        x1, y1, x2, _y2 = det["box_n"]
        if rotate:
            px, py = int(y1 * out_h), int((1 - x2) * out_w)
        else:
            px, py = int(x1 * out_w), int(y1 * out_h)
        text = f"{det['class_name']} {det['score']:.2f}"
        color = BOX_COLORS[det.get("class_id", i) % len(BOX_COLORS)]
        py = max(py - 4, 12)
        cv2.putText(img, text, (px + 2, py), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(img, text, (px + 2, py), cv2.FONT_HERSHEY_SIMPLEX, 0.42, color, 1, cv2.LINE_AA)


def placeholder(text: str = "尚無影像") -> bytes:
    img = np.full((120, 360, 3), 30, dtype=np.uint8)
    cv2.putText(img, "no image yet", (20, 66), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (160, 160, 160), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img)
    return buf.tobytes()
