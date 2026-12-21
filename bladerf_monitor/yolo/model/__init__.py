"""模型後端選擇與模型檔清單。"""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path

from .base import Detection, Detector, ModelError
from .hailo_backend import HailoDetector
from .other_backends import NullDetector, UltralyticsDetector, warmup

__all__ = ["Detection", "Detector", "ModelError", "create_detector", "installed_backends", "list_models", "warmup"]

NO_MODEL = "none"
BACKEND_PACKAGES = {"hailo": "hailo_platform", "ultralytics": "ultralytics"}


def backend_for(name: str) -> str | None:
    low = name.lower()
    if low.endswith(".hef") or low.endswith(".hef.enc"):
        return "hailo"
    if low.endswith(".pt"):
        return "ultralytics"
    return None


def installed_backends() -> dict[str, bool]:
    """本機裝了哪些推論套件；只查有沒有，不匯入。"""
    return {backend: find_spec(package) is not None for backend, package in BACKEND_PACKAGES.items()}


def list_models(dirs: list[Path]) -> list[dict]:
    """列出允許目錄下（不遞迴）的模型檔；API 只接受清單內的路徑。"""
    seen: set[str] = set()
    out = []
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for p in entries:
            backend = backend_for(p.name)
            if backend is None or not p.is_file():
                continue
            real = str(p.resolve())
            if real in seen:
                continue
            seen.add(real)
            out.append({"path": str(p), "name": p.name, "dir": str(d), "backend": backend,
                        "size": p.stat().st_size})
    return out


def create_detector(path: str, settings: dict, ismartwave_dir: Path | None) -> Detector:
    if not path or path == NO_MODEL:
        return NullDetector(NO_MODEL, settings)
    backend = backend_for(path)
    if backend == "hailo":
        return HailoDetector(path, settings, ismartwave_dir)
    if backend == "ultralytics":
        return UltralyticsDetector(path, settings)
    raise ModelError(f"不支援的模型格式：{Path(path).name}")
