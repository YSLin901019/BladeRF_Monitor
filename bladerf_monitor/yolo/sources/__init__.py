"""資料來源註冊表。新增來源時在 _factories 與 SOURCE_LABELS 各加一行即可。"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .base import FrameSource, SourceError
from .bladerf_iwave_source import BladeRFIwaveSource, BladeRFIwaveStftSource
from .bladerf_source import BladeRFSource
from .bladerf_stft_source import BladeRFStftSource
from .file_source import IqFileSource, SpectrogramFileSource
from .synthetic import SyntheticSource

__all__ = ["FrameSource", "SourceError", "create_source", "SOURCE_LABELS"]


def _factories(data_dir: Path, open_guard=None) -> dict[str, Callable[[dict], FrameSource]]:
    def bladerf(plain: type, iwave: type):
        return lambda s: (iwave if s["rf"]["receive_mode"] == "iwave" else plain)(s, open_guard)

    return {
        "bladerf": bladerf(BladeRFSource, BladeRFIwaveSource),
        "bladerf_stft": bladerf(BladeRFStftSource, BladeRFIwaveStftSource),
        "synthetic": SyntheticSource,
        "iq_file": lambda s: IqFileSource(s, data_dir / "iq"),
        "spectrogram_file": lambda s: SpectrogramFileSource(s, data_dir / "spectrogram"),
    }


SOURCE_LABELS = {
    "bladerf": BladeRFSource.label,
    "bladerf_stft": BladeRFStftSource.label,
    "synthetic": SyntheticSource.label,
    "iq_file": IqFileSource.label,
    "spectrogram_file": SpectrogramFileSource.label,
}


def create_source(settings: dict, data_dir: Path, open_guard=None) -> FrameSource:
    kind = settings["source"]["type"]
    factory = _factories(data_dir, open_guard).get(kind)
    if factory is None:
        raise SourceError(f"未知的資料來源：{kind}")
    return factory(settings)
