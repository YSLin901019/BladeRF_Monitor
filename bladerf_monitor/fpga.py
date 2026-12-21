"""FPGA 影像的 ALM / M10K / DSP 用量（Quartus 報告的固定配置，裝置無法即時回報）。"""

from __future__ import annotations

import json
from pathlib import Path

TABLE_PATH = Path(__file__).with_name("fpga_images.json")


def load_table() -> dict:
    return json.loads(TABLE_PATH.read_text(encoding="utf-8"))


def candidates(table: dict, size_kle: int | None, iwave: dict | None) -> list[str]:
    """可能是目前載入的影像（新到舊）；裝置只回報能力位元，不回報 iWaveRx 的版本號。

    回傳超過一個代表只靠能力位元分不出來，空的代表不在表內。
    """
    if not iwave:
        return []
    size = next((k for k, d in table["devices"].items() if d["kle"] == size_kle), None)
    if iwave.get("image_stft"):
        return [i["id"] for i in table["images"] if i["size"] == size and i.get("stft")]
    if iwave.get("fft_points") is None:
        return []
    if size == "A9":  # xA9 影像的頻道數不寫在能力位元裡
        return [i["id"] for i in table["images"] if i["size"] == size]
    return [i["id"] for i in table["images"]
            if i["size"] == size and i["wifi"] == iwave["image_wifi"]
            and i["fft_points"] == iwave["fft_points"]]
