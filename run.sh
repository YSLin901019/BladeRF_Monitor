#!/usr/bin/env bash
# 啟動 BladeRF 監測軟體；參數原樣傳給程式（例如 --port 8000 --host 127.0.0.1）
# 用自編的 libbladeRF：./run.sh --lib /path/to/build/output [其他參數]
cd "$(dirname "$(readlink -f "$0")")" || exit 1
if [[ "${1:-}" == "--lib" ]]; then
    [[ -f "${2:-}/libbladeRF.so" ]] || { echo "找不到 ${2:-}/libbladeRF.so" >&2; exit 1; }
    export LD_LIBRARY_PATH="$(readlink -f "$2")${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    shift 2
fi
exec python3 -m bladerf_monitor "$@"
