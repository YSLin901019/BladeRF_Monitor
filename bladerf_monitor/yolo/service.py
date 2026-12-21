"""建立 YOLO 引擎，並讓它向 Monitor 借用 bladeRF。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from ..device import DeviceError
from . import config as cfg
from .pipeline import Engine
from .sources import SourceError

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = Path("/share/best_0427.hef")   # 主系統使用的模型


class DeviceBroker:
    """Monitor 已連接的裝置要先關閉，YOLO 的來源才開得起來；停止後再由 Monitor 接回。"""

    def __init__(self, monitor):
        self._monitor = monitor
        self.open_guard = monitor.device_lock

    def borrow(self, serial: str) -> str:
        try:
            return self._monitor.lend_device(serial)
        except (ValueError, DeviceError) as exc:
            raise SourceError(str(exc)) from exc

    def give_back(self, serial: str) -> None:
        try:
            self._monitor.take_back_device(serial)
        except DeviceError as exc:
            raise SourceError(str(exc)) from exc


def _ismartwave_dir(given: Path | None) -> Path | None:
    path = given or Path(os.getenv("BLADERF_MONITOR_ISMARTWAVE_DIR") or ROOT.parent / "ismartwave")
    return path.expanduser().resolve() if path.is_dir() else None


def _model_dirs(ismartwave_dir: Path | None, extra: list[Path]) -> list[Path]:
    dirs = [ROOT / "model", ROOT / "models", Path("/share"), Path("/usr/share/hailo-models")]
    if ismartwave_dir is not None:
        dirs += [ismartwave_dir / "assets" / "models", ismartwave_dir / "deploy" / "encrypted" / "assets"]
    dirs += [p.expanduser().resolve() for p in extra]
    return list(dict.fromkeys(dirs))


def create_engine(data_dir: Path, args: argparse.Namespace | None = None, *, broker: DeviceBroker | None = None,
                  persist: bool = True, source_file: str | None = None) -> Engine:
    """persist 為真時使用並更新 ``data_dir/settings.json``；否則從預設值開始（bench）。"""
    args = args or argparse.Namespace(yolo_model=None, yolo_source=None, model_dir=None, ismartwave_dir=None)
    for sub in ("iq", "spectrogram"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)
    ismartwave_dir = _ismartwave_dir(args.ismartwave_dir)
    model = args.yolo_model
    if model and model != cfg.NO_MODEL:
        model = str(Path(model).expanduser().resolve())
    extra = list(args.model_dir or []) + ([Path(model).parent] if model and model != cfg.NO_MODEL else [])
    settings_path = data_dir / "settings.json"
    settings = cfg.load_settings(settings_path) if persist else cfg.defaults()
    if settings["model"]["path"] == cfg.NO_MODEL and DEFAULT_MODEL.is_file():
        settings["model"]["path"] = str(DEFAULT_MODEL)
    engine = Engine(settings, data_dir=data_dir, model_dirs=_model_dirs(ismartwave_dir, extra),
                    ismartwave_dir=ismartwave_dir, settings_path=settings_path if persist else None, broker=broker)
    source = {k: v for k, v in (("type", args.yolo_source), ("file", source_file)) if v}
    patch = {k: v for k, v in (("model", {"path": model} if model else None), ("source", source)) if v}
    if patch:
        try:
            engine.apply_settings(patch)
        except ValueError:
            engine.shutdown()
            raise
    return engine
