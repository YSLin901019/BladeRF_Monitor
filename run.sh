#!/usr/bin/env bash
# 啟動 BladeRF 監測軟體；參數原樣傳給程式（例如 --port 8000 --host 127.0.0.1、yolo-bench -n 200）
# 用自編的 libbladeRF：./run.sh --lib <目錄> [其他參數]
#   <目錄> 是 libbladeRF.so 所在處，或 iWaveRx 的安裝前綴（有 lib/ 與 python/，例如 .build/host-install）
# Python 直譯器依序使用：$BLADERF_MONITOR_PYTHON、本專案 .venv、../ismartwave/.venv（有 opencv、torch、hailo）、python3
[[ "${1:-}" != "--lib" ]] || lib="$(readlink -f "${2:-}")"
cd "$(dirname "$(readlink -f "$0")")" || exit 1
if [[ "${1:-}" == "--lib" ]]; then
    prefix="$lib"
    # Python binding 要與 libbladeRF 同一版：安裝前綴內有就一起用，否則用系統安裝的
    [[ ! -d "$lib/python/bladerf" ]] || export PYTHONPATH="$lib/python${PYTHONPATH:+:$PYTHONPATH}"
    [[ ! -f "$lib/lib/libbladeRF.so" ]] || lib="$lib/lib"
    [[ -n "$lib" && -f "$lib/libbladeRF.so" ]] || { echo "找不到 ${2:-}/libbladeRF.so" >&2; exit 1; }
    export BLADERF_MONITOR_LIB="$prefix"   # 在網頁切換時要知道目前套用的是哪一份
    export LD_LIBRARY_PATH="$lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    shift 2
fi
python="${BLADERF_MONITOR_PYTHON:-}"
for candidate in .venv/bin/python ../ismartwave/.venv/bin/python; do
    [[ -n "$python" || ! -x "$candidate" ]] || python="$candidate"
done
exec "${python:-python3}" -m bladerf_monitor "$@"
