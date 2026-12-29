"""FPGA 影像的 ALM / M10K / DSP 用量（Quartus 報告的固定配置，裝置無法即時回報）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

CAP_ZC = 1 << 5                 # 時頻圖版 v1.0.4 起：影像另有 DJI 偵測，STFT 的 frame 格式也不同
CAPS_IWAVE_ONLY = 0xF0018       # 第 2、3 個 Wi-Fi 頻道與 FFT 點數；只有 iWaveRx v1.1.0 以後的影像會設
TABLE_PATH = Path(__file__).with_name("fpga_images.json")


def load_table() -> dict:
    return json.loads(TABLE_PATH.read_text(encoding="utf-8"))


def product_version(fpga: str | None) -> str | None:
    """板子回報的若是 iWaveRx 的產品版本（例如 1.6.1）就回傳；0.16.0-S.2、0.16.102 這類平台版本是 None。"""
    text = fpga or ""
    return text if re.fullmatch(r"[1-9]\d*\.\d+\.\d+", text) else None


def _always_reports_product(image: dict) -> bool:
    """v1.5.0 起的 sweep／解碼影像一定回報產品版本，所以回報平台版本的板子不會是它們。"""
    return not image.get("stft") and tuple(int(n) for n in re.findall(r"\d+", image["id"])[:3]) >= (1, 5, 0)


def candidates(table: dict, size_kle: int | None, iwave: dict | None, fpga: str | None = None) -> list[str]:
    """可能是目前載入的影像（新到舊）。

    影像會回報產品版本時直接對版本；較舊的影像都回報 0.16.0-S.2，只能靠能力位元。
    回傳超過一個代表分不出來，空的代表不在表內。
    """
    size = next((k for k, d in table["devices"].items() if d["kle"] == size_kle), None)
    listed = [i for i in table["images"] if i["size"] == size]
    version = product_version(fpga)
    if version:
        return [i["id"] for i in listed if i["id"] == f"v{version}-x{size}"]
    if not iwave:
        return []
    listed = [i for i in listed if not _always_reports_product(i)]
    if iwave.get("image_stft"):
        zc = bool(iwave.get("caps", 0) & CAP_ZC)
        return [i["id"] for i in listed if i.get("stft") and bool(i.get("zc")) == zc]
    if iwave.get("fft_points") is None:
        return []
    if size == "A9":  # xA9 影像的頻道數不寫在能力位元裡
        return [i["id"] for i in listed]
    return [i["id"] for i in listed if i["wifi"] == iwave["image_wifi"] and i["fft_points"] == iwave["fft_points"]]


def kinds(iwave: dict | None, fpga: str | None, sweep: bool | None) -> list[str]:
    """板子上可能是哪幾種影像：iwave（sweep 與解碼）、stft（時頻圖版）、hosted（原廠功能）、sweep（只有 sweep）。

    sweep 是有沒有 sweep 電路，不知道時是 None。只有 sweep 的 0.16.0-S.2 影像和 iWaveRx v1.0.x 的能力位元與版本字串完全相同，
    分不出來，兩種都回傳。
    """
    if iwave is not None and iwave["image_stft"]:
        return ["stft"]
    if sweep is None:
        return []
    if not sweep:
        return ["hosted"]
    if product_version(fpga):
        return ["iwave"]
    if "S.1" in (fpga or "") or fpga == "0.16.101":        # iWaveRx 沒有用過這個版本字串
        return ["sweep"]
    if iwave is not None and iwave["caps"] & CAPS_IWAVE_ONLY:
        return ["iwave"]
    return ["iwave", "sweep"]
