#!/usr/bin/env python3
"""從 Quartus 的 .fit.rpt 整理出一個影像的 ALM / M10K / DSP 分區（JSON，印到 stdout）。

用法：tools/fpga_resources.py <xxx.fit.rpt>
結果貼進 bladerf_monitor/fpga_images.json 對應影像的 "used" 與 "blocks"。
"""

import json
import re
import sys

# (階層路徑的規則, 群組, 顯示名稱, 何時運作)。由上往下比對，符合就不再往內層拆。
RULES = [
    (r"nios_system", "base", "Nios、AD9361 介面與時戳", "always"),
    (r"fx3_gpif", "base", "FX3 USB 介面", "always"),
    # 時頻圖版（STFT 影像）；main() 在 stft_top 底下的名稱前加 "stft_top/"，它的 FFT 才不會算成 sweep 的
    (r"stft_top/(?:fft_r2sdf|stft_fft:)", "stft", "STFT 的 FFT（512 點）", "stft"),
    (r"stft_top/stft_(?:input|framer)", "stft", "STFT 輸入、緩衝與乘窗", "stft"),
    (r"stft_top/stft_(?:power|log2|reorder|packer)", "stft", "STFT 功率、對數、重排與封裝", "stft"),
    (r"zc_top", "dji", "DJI 偵測（隨 STFT 搜尋）", "zc"),     # v1.0.4 起的時頻圖版；Monitor 沒有開啟這個功能
    (r"fft_r2sdf", "sweep", "FFT", "sweep"),
    (r"fft_detector", "sweep", "FFT 累積與峰值", "sweep"),
    (r"rx_fifo|rx_meta_fifo|fifo_writer", "stream", "RX FIFO 與 writer", "stream"),
    (r"droneid_dji_chan:\\gen_dji:(\d)", "dji", "DJI {0} 偵測與歷史 RAM", "dji"),
    (r"droneid_ddc:\\gen_dji:(\d)", "dji", "DJI {0} 降頻", "dji"),
    (r"droneid_zc_engine", "dji", "DJI ZC 相關器", "dji"),
    (r"droneid_dsss:U_dsss\b", "wifi", "Wi-Fi 1 DSSS 解碼", "dsss1"),
    (r"droneid_dsss:\\gen_wifi2", "wifi", "Wi-Fi 2 DSSS 解碼", "dsss2"),
    (r"droneid_dsss:\\gen_wifix:(\d)", "wifi", "Wi-Fi {0} DSSS 解碼", "dsss{0}"),
    (r"droneid_ofdm:\\gen_ofdm", "wifi", "Wi-Fi 1 OFDM 偵測與視窗", "ofdm1"),
    (r"droneid_ofdm:\\gen_wifi2", "wifi", "Wi-Fi 2 OFDM 偵測與視窗", "ofdm2"),
    (r"droneid_ofdm:\\gen_wifix:(\d)", "wifi", "Wi-Fi {0} OFDM 偵測與視窗", "ofdm{0}"),
    # v1.1 / v1.2：DSSS 與 OFDM 各有自己的 DDC；v1.3 起每個頻道共用一個
    (r"droneid_ddc:\\gen_ofdm:U_ofdm_ddc", "wifi", "Wi-Fi 1 OFDM 降頻", "ofdm1"),
    (r"droneid_ddc:\\gen_wifi2:U_ofdm2_ddc", "wifi", "Wi-Fi 2 OFDM 降頻", "ofdm2"),
    (r"droneid_ddc:\\gen_wifi2:U_wifi2_ddc", "wifi", "Wi-Fi 2 DSSS 降頻", "dsss2"),
    (r"droneid_ddc:U_wifi_ddc", "wifi", "Wi-Fi 1 降頻", "wifi1"),
    (r"droneid_ddc:\\gen_wifix:(\d)", "wifi", "Wi-Fi {0} 降頻", "wifi{0}"),
]


def entities(path):
    """(深度, 名稱, ALM, M10K, DSP)，依報告順序。"""
    inside = False
    with open(path, encoding="utf-8", errors="replace") as report:
        for line in report:
            if "Fitter Resource Utilization by Entity" in line:
                inside = True
            elif inside and line.startswith(";"):
                cell = line.rstrip("\n").split(";")
                if len(cell) < 14 or not cell[1].strip().startswith("|"):
                    continue
                name = cell[1]
                yield (len(name) - len(name.lstrip()), name.strip(" |"),
                       float(cell[2].split()[0]), int(cell[11]), int(cell[12]))


def main(path):
    rows = list(entities(path))
    total, rows = rows[0], rows[1:]
    blocks, skip_below, decode, separate = [], None, None, False  # separate：DSSS 與 OFDM 各有 DDC
    stft = None  # stft_top 的深度
    for depth, name, *use in rows:
        if skip_below is not None and depth > skip_below:
            continue
        skip_below = None
        if name.startswith("droneid_top"):
            decode = use
            continue
        if stft is not None and depth <= stft:
            stft = None
        if name.startswith("stft_top"):
            stft = depth
            continue
        if stft is not None:
            name = f"stft_top/{name}"
        for pattern, group, label, when in RULES:
            match = re.match(pattern, name)
            if match:
                number = [int(n) + (group == "dji") for n in match.groups()]
                separate |= "U_ofdm_ddc" in name
                key = [group, label.format(*number), when.format(*number)]
                same = next((b for b in blocks if b[:3] == key), None)
                if same is None:
                    blocks.append([*key, *use])
                else:  # FIFO 有三個實體，合成一列
                    same[3:] = [a + b for a, b in zip(same[3:], use)]
                skip_below = depth
                break
    if separate:
        for block in blocks:
            if block[2] == "wifi1":
                block[1], block[2] = "Wi-Fi 1 DSSS 降頻", "dsss1"

    def left(whole, groups):
        """整體扣掉已列出的區塊，讓各列加起來等於總量。"""
        return [whole[i] - sum(b[3 + i] for b in blocks if b[0] in groups) for i in range(3)]

    if decode:
        blocks.append(["decode", "解碼共用（頻率換算、仲裁、輸出）", "decode", *left(decode, ("dji", "wifi"))])
    blocks.append(["base", "其餘（重置、同步與膠合邏輯）", "always",
                   *left(total[2:], ("base", "sweep", "stft", "stream", "dji", "wifi", "decode"))])
    keys = ("group", "name", "when", "alm", "m10k", "dsp")
    print(json.dumps({"used": dict(zip(("alm", "m10k", "dsp"), (int(total[2] + 0.5), *total[3:]))),
                      "blocks": [dict(zip(keys, (*b[:3], round(b[3], 1), *b[4:]))) for b in blocks]},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
