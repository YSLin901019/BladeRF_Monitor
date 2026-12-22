"""解密加密的 HEF（*.hef.enc，Fernet）。

金鑰來源：環境變數 BLADERF_MONITOR_MODEL_KEY → BLADERF_MONITOR_MODEL_KEY_FILE 指向的檔案
（內容是金鑰本身，或 ``名稱=金鑰``）。不記錄金鑰內容。
明文寫到 /dev/shm（權限 600），close 時刪除。
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

from .base import ModelError

logger = logging.getLogger("bladerf_monitor.yolo.crypto")

ENV_KEY = "BLADERF_MONITOR_MODEL_KEY"
ENV_KEY_FILE = "BLADERF_MONITOR_MODEL_KEY_FILE"


def _parse_key(text: str) -> bytes:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        named = re.match(r"(?:export\s+)?[A-Za-z_]\w*=(.+)", line)     # 金鑰結尾也有 =，後面要還有內容才是名稱
        return (named[1].strip().strip("'\"") if named else line).encode()
    raise ModelError("金鑰檔沒有有效內容")


def load_key() -> tuple[bytes, str]:
    env = os.getenv(ENV_KEY, "").strip()
    if env:
        return env.encode(), f"環境變數 {ENV_KEY}"
    key_file = os.getenv(ENV_KEY_FILE)
    path = Path(key_file).expanduser() if key_file else None
    if path is not None and path.is_file():
        return _parse_key(path.read_text(encoding="utf-8")), f"檔案 {path}"
    raise ModelError(f"找不到解密金鑰：請設定 {ENV_KEY} 或 {ENV_KEY_FILE}")


def decrypt_to_shm(enc_path: Path) -> str:
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except Exception as exc:
        raise ModelError(f"需要 cryptography 套件才能解密：{exc}") from exc
    key, source = load_key()
    try:
        plain = Fernet(key).decrypt(enc_path.read_bytes())
    except InvalidToken as exc:
        raise ModelError(f"解密失敗：金鑰無效或檔案損毀（金鑰來源：{source}）") from exc
    try:
        fd, path = tempfile.mkstemp(prefix="yolo-monitor-", suffix=".hef", dir="/dev/shm")
    except OSError:
        fd, path = tempfile.mkstemp(prefix="yolo-monitor-", suffix=".hef")
    with os.fdopen(fd, "wb") as fh:
        fh.write(plain)
    os.chmod(path, 0o600)
    logger.info("已解密模型 %s（金鑰來源：%s）", enc_path.name, source)
    return path
