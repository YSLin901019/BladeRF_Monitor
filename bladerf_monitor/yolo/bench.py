"""不開網頁，跑 N 張後印出 YOLO 流程的統計：``./run.sh yolo-bench -n 200``。"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from .options import add_arguments


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bladerf_monitor yolo-bench", description="量測 YOLO 辨識流程，不開網頁")
    parser.add_argument("-v", "--verbose", action="store_true")
    add_arguments(parser)
    parser.add_argument("-n", "--frames", type=int, default=200)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--file", help="iq_file／spectrogram_file 來源的檔名")
    parser.add_argument("--pipelined", type=lambda s: s.lower() == "true", default=None)
    parser.add_argument("--set", action="append", metavar="SECTION.KEY=VALUE",
                        help="覆寫設定，例如 --set spectrogram.fft_size=512 --set source.realtime=false")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _apply_overrides(engine, args) -> None:
    if args.pipelined is not None:
        engine.apply_settings({"source": {"pipelined": args.pipelined}})
    for item in args.set or []:
        path, _, value = item.partition("=")
        section, _, key = path.partition(".")
        try:
            value = json.loads(value)
        except ValueError:
            pass   # 不是 JSON 就當成字串
        engine.apply_settings({section: {key: value}})


def _measure(engine, frames: int, timeout: float) -> dict:
    engine.start()
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = engine.status()
        if status["state"] == "error":
            sys.exit(f"錯誤：{status['error']}")
        if status["throughput"]["processed"] >= frames:
            break
        time.sleep(0.2)
    return engine.status()


def _report(status: dict) -> dict:
    return {
        "settings": status["settings"],
        "geometry": status["geometry"],
        "model": status["model"],
        "throughput": status["throughput"],
        "stages_ms": {k: {f: round(v[f], 3) for f in ("mean_ms", "p50_ms", "p95_ms", "max_ms")}
                      for k, v in status["stats"]["stages"].items()},
        "system": {k: status["system"].get(k) for k in ("cpu_total", "cpu_per_core", "proc_cpu", "threads",
                                                        "cpu_temp_c", "proc_rss_mb")},
    }


def _print(report: dict, stages: dict) -> None:
    speed, geometry, system = report["throughput"], report["geometry"], report["system"]
    print(f"處理 {speed['processed']} 張，處理 FPS {speed['process_fps']:.1f}，擷取 FPS {speed['capture_fps']:.1f}，"
          f"丟棄 {speed['dropped']}，偵測框 {speed['detections']}")
    print(f"時頻圖 {geometry['frames']}×{geometry['freq_bins']}（N={geometry['fft_size']} hop={geometry['hop']}）→ 模型輸入 "
          f"{geometry['model_input_hw'][0]}×{geometry['model_input_hw'][1]}")
    print(f"{'階段':<40}{'mean':>9}{'p50':>9}{'p95':>9}{'max':>9}  (ms)")
    for key, v in report["stages_ms"].items():
        print(f"{stages[key]['label']:<34}{v['mean_ms']:>9.3f}{v['p50_ms']:>9.3f}{v['p95_ms']:>9.3f}{v['max_ms']:>9.3f}")
    print(f"CPU 總 {system['cpu_total']}%／本行程 {system['proc_cpu']}%，溫度 {system['cpu_temp_c']}°C，"
          f"RSS {system['proc_rss_mb']} MB")


def run(args: argparse.Namespace, data_dir: Path) -> None:
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from .service import create_engine
    except ImportError as exc:
        sys.exit(f"缺少套件：{exc}。安裝方式見 requirements.txt")
    engine = None
    try:
        engine = create_engine(data_dir, args, persist=False, source_file=args.file)
        _apply_overrides(engine, args)
        status = _measure(engine, args.frames, args.timeout)
    except ValueError as exc:
        sys.exit(f"錯誤：{exc}")
    finally:
        if engine is not None:
            engine.shutdown()
    report = _report(status)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print(report, status["stats"]["stages"])
