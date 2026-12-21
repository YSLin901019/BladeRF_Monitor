"""資料來源與處理管線之間傳遞的單筆資料。"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

KIND_IQ = "iq"
KIND_SPECTROGRAM = "spectrogram"


@dataclass
class Frame:
    """一次擷取。

    來源可以提供原始 IQ（``iq``），也可以直接提供 dB 時頻圖（``spectrogram_db``，
    例如 bladeRF FPGA 算好的）。管線依 ``kind`` 決定要不要做 STFT。
    """

    seq: int
    source: str
    center_freq_hz: float
    sample_rate_hz: float
    bandwidth_hz: float
    captured_at: float                      # time.time()，擷取完成時間
    capture_started: float                  # time.perf_counter()，擷取開始（端到端延遲起點）
    iq: np.ndarray | None = None            # complex64，±1.0 滿刻度
    spectrogram_db: np.ndarray | None = None  # float32 (時間, 頻率)
    spectrogram_params: dict | None = None  # 來源提供時頻圖時，描述其 FFT 參數
    gain_db: float | None = None
    timings: dict[str, float] = field(default_factory=dict)  # 來源端各段耗時（秒）
    info: dict = field(default_factory=dict)  # 削波比例、換頻方式等

    @property
    def kind(self) -> str:
        return KIND_SPECTROGRAM if self.spectrogram_db is not None else KIND_IQ
