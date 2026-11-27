#!/usr/bin/env bash
# 啟動 BladeRF 監測軟體；參數原樣傳給程式（例如 --port 8000 --host 127.0.0.1）
cd "$(dirname "$(readlink -f "$0")")" && exec python3 -m bladerf_monitor "$@"
