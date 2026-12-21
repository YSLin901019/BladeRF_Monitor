"""YOLO 的命令列選項。只匯入設定，讓主程式解析參數時不必載入 opencv 與 torch。"""

from __future__ import annotations

import argparse
from pathlib import Path

from .config import SOURCE_TYPES


def add_arguments(parser: argparse.ArgumentParser, prefix: str = "") -> None:
    """網頁與 bench 共用；網頁的模型與來源選項加上 ``yolo-``。"""
    parser.add_argument(f"--{prefix}model", dest="yolo_model",
                        help="YOLO 模型檔（.hef / .hef.enc / .pt，或 none），其目錄會加入允許清單")
    parser.add_argument(f"--{prefix}source", dest="yolo_source", choices=SOURCE_TYPES, help="YOLO 的資料來源")
    parser.add_argument("--model-dir", action="append", type=Path, help="額外的 YOLO 模型目錄（可重複）")
    parser.add_argument("--ismartwave-dir", type=Path, help="ismartwave repo 位置（解密金鑰、模型目錄）")
