"""時頻圖版影像的 STFT 字流格式：不經 iWaveRx、自己開著串流接收時用（STFT 時頻圖頁與 YOLO 共用）。

格式定義在 iWave_bladeRF2_rx_FPGA 的 bladeRF/fpga_common/include/stft_frame.h。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .fpga import CAP_ZC

# 一個 frame 是 5 個檔頭字、208 個資料字、（格式 2 才有）2 個 DJI 偵測的字、1 個 XOR
FRAME_WORDS = {1: 214, 2: 216}   # 格式 1 是 v1.0.3 的影像，格式 2 是 v1.0.4 起
HEADER_WORDS, DATA_WORDS = 5, 208
MAGIC = 0x5354               # 檔頭第一個字的低 16 位元，接著是 8 位元的格式版本
HEAD_MASK = 0xE1FFFFFF       # 含必須為 0 的保留旗標
CHUNK_FRAMES = 256           # 一次處理約 1.1 ms

RX_MUX_BASEBAND, RX_MUX_STFT = 0, 3
META_FLAG_RX_NOW = 1 << 31
# frame 只有在帶 metadata 的串流才有時戳；緩衝可容納約 42 ms
STREAM_CONFIG = {"num_buffers": 128, "buffer_size": 16384, "num_transfers": 32}


@dataclass(frozen=True)
class StftFrames:
    """欄位與 ``iwave_rx.StftCapture`` 相同。"""

    bins: np.ndarray            # uint16 (frames, 416)，對數功率
    clip_count: np.ndarray      # uint16，每個 frame 削波的 I、Q 個數
    db_offset: float


def frame_format(caps: int) -> int:
    """影像的能力位元 → frame 的格式版本。"""
    return 2 if caps & CAP_ZC else 1


def timestamps(frames: np.ndarray) -> np.ndarray:
    return frames[:, 2] | frames[:, 3].astype(np.uint64) << np.uint64(32)


def codes(frames: np.ndarray) -> np.ndarray:
    """每個 frame 的 416 個 uint16 對數功率（view）。"""
    return frames.view(np.uint16)[:, 2 * HEADER_WORDS:2 * (HEADER_WORDS + DATA_WORDS)]


def clip_counts(frames: np.ndarray) -> np.ndarray:
    return (frames[:, 4] & 0xFFFF).astype(np.uint16)


class FrameReader:
    """把連續的字流切成 STFT frame。``read_words(buffer)`` 填入 uint32 並回傳實際字數；version 是 frame 的格式版本。"""

    def __init__(self, read_words, version: int = 1):
        self._read_words = read_words
        self.frame_words = FRAME_WORDS[version]
        self._head = MAGIC | version << 16
        self._words = np.empty(CHUNK_FRAMES * self.frame_words, dtype=np.uint32)
        self._have = 0

    def read(self, count: int) -> np.ndarray:
        """回傳序號連續的 frame (k, frame_words)，下次呼叫前有效。遇到遺失或損壞時 k 小於 count，可能是 0。"""
        words, need = self._words, count * self.frame_words
        while self._have < need:
            self._have += self._read_words(words[self._have:need])
        frames = words[:need].reshape(count, self.frame_words)
        intact = ((frames[:, 0] & HEAD_MASK) == self._head) & (np.bitwise_xor.reduce(frames, axis=1) == 0)
        usable = intact.copy()
        usable[1:] &= np.diff(frames[:, 1]) == 1
        good = count if usable.all() else int(usable.argmin())
        start = good * self.frame_words
        if good < count and not intact[good]:      # 對齊跑掉：找下一個 frame 開頭
            start += 1
            heads = np.flatnonzero((words[start:self._have] & HEAD_MASK) == self._head)
            start = start + int(heads[0]) if heads.size else self._have
        frames = frames[:good]
        if start < self._have:
            frames = frames.copy()
            words[:self._have - start] = words[start:self._have].copy()
        self._have -= start
        return frames
