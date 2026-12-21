# YOLO 辨識

量 iSmartWave YOLO 辨識流程每一段的耗時與資源：bladeRF 擷取 → IQ 轉時頻圖 → 前處理 → 模型推論 → 後處理。
演算法與參數比照 ismartwave（`packages/data_handler/recognize/`、`packages/receiver/sa/bladeRF.py`），
STFT 參數、模型檔、模型輸入尺寸都能在網頁上即時調整。安裝與啟動見 [README](../README.md#yolo-辨識)。

## 內容

| 項目 | 內容 |
|---|---|
| 運行速度 | 處理 FPS、擷取 FPS、丟棄數、端到端延遲；每段（換頻、drain、sync_rx、int16→complex64、分幀、FFT、功率、重排裁切、log10、uint8、blur、resize、3 通道、推論、後處理）的最近／平均／p50／p95／最大；趨勢圖 |
| CPU 資源 | 系統總計與每核使用率、時脈、溫度、降頻旗標（`vcgencmd get_throttled`）、本程式 CPU 與 RSS、**各執行緒 CPU%**（擷取／處理／其他）、Hailo 與 bladeRF RFIC 溫度 |
| 指定模型 | 下拉選單列出允許目錄內的 `.hef`、`.hef.enc`（以 ismartwave 金鑰解密到 /dev/shm）、`.pt`（Ultralytics，CPU）；也可啟動時給 `--yolo-model 路徑`，或選「不推論」 |
| STFT 參數 | FFT size、overlap、窗函數（Kaiser β 可調、Hann、Hamming、Blackman、Blackman-Harris、Nuttall、Flat top、Rectangular）、torch／numpy 引擎、torch 執行緒數；模型輸入 H×W（HEF 固定時鎖定為 HEF 尺寸）。即時顯示 hop、實際 overlap、時頻圖大小、縮放比、頻率／時間解析度、保留頻寬、窗 ENBW／旁瓣 |
| bladeRF 設定 | 固定比照主系統：61.44 MS/s、50 MHz、15.36 ms（942,080 點）、SC16_Q11、16×8192 buffers、8 transfers、手動增益（預設 60 dB）、YOLO 輪巡 7 頻點、接收模式（見下節）、drain＋settle（quick 3 ms／gain 3 ms／其他 10 ms）、削波比例 |
| 模組化 | 來源、STFT、前處理、模型後端各自獨立；來源可直接提供時頻圖（見下節） |

設定存在 `data/yolo/settings.json`。來源、模型、接收模式、quick tune 預載、CPU affinity 改了會自動重啟；其餘（STFT、門檻、頻點、增益…）下一張就生效。

## 接收模式

兩種 bladeRF 來源（IQ 與 FPGA 時頻圖）都能選接收模式。取樣率、擷取長度與時頻圖範圍都相同，換模式只比較換頻與接收的做法：

| 接收模式 | IQ 來源 | FPGA 時頻圖來源 | 計時 |
|---|---|---|---|
| iWaveRx | `Receiver.capture_iq()`，RX1、61.44 MS/s，串流持續開啟 | `Receiver.capture_stft()`，串流持續開啟（沒有 `begin_stft()` 的 libbladeRF 每張重開） | 換頻到收完合計為「iWaveRx 擷取（含換頻）」 |
| quick tune 換頻（預設，主系統的方式） | `sync_rx`，套用預載的設定，settle 3 ms；可選只預載頻點或比照主系統 119 格點 | 相同，串流持續開啟 | 換頻、drain、擷取分開 |
| 一般換頻 | 每次完整調諧，settle 10 ms | 相同，串流持續開啟 | 同上 |

- iWaveRx 的增益是 0–60 dB。IQ 來源需要 `capture_iq()` 有 `antenna` 與 `sample_rate_hz` 參數的 libbladeRF；沒有 `set_bandwidth()` 的版本類比頻寬固定 56 MHz，時頻圖仍取中間 50 MHz。
- iWaveRx 途中掉資料時整張重收，次數顯示在「資料來源資訊」的 `lost`，連續 3 次才算錯誤。
- FPGA 時頻圖每張的取得時間（含換算 dB，xA4 實測中位數）：iWaveRx 17 ms，quick tune 19 ms，兩種都邊收邊換算。沒有 `capture_stft_chunks()` 的 libbladeRF 用 iWaveRx 時要收完才換算，312 bin 約 24 ms。
- 舊設定的「Quick tune 預載：關閉」會自動改成一般換頻。

## 裝置怎麼共用

YOLO 有自己的擷取流程，和 Monitor 的任務不能同時使用同一片 bladeRF：

- 按「開始辨識」時，若「總覽」已連接那片裝置，Monitor 會先釋放、交給 YOLO；停止後（或啟動失敗時）自動接回。
- 用 bladeRF 辨識期間，那片裝置不能執行其他任務；任務執行中也不能用它開始辨識。不論哪種來源，辨識期間都不能切換 libbladeRF。
- 來源是模擬 IQ 或檔案時不碰裝置，可以和其他任務同時執行，但會互搶 CPU，兩邊的耗時都會偏高。
- 「bladeRF」選「目前連接的裝置」時，都沒連接就用找到的第一片。

Hailo 同一時間也只能給一個程式使用。主系統執行中時會顯示裝置被哪個程式佔用；
此時仍可用「模擬 IQ」或「IQ 檔案」加上「不推論」量時頻圖與前處理。

## 直接用 FPGA 時頻圖

來源選「bladeRF FPGA 時頻圖（v1.0.3 影像）」時，STFT 在 FPGA 內算好，主機直接收時頻圖。需要成對的時頻圖版：

1. 板子載入 `iwave_rx_stft-v1.0.3-xA4.rbf`（在 `iWave_bladeRF2_rx_FPGA` 執行 `BLADERF_SERIAL=<序號> ./iwave.sh load-fpga`，斷電後還原）。
2. libbladeRF 用同版：在「總覽」的「改用其他 libbladeRF」選時頻圖版，或以 `--lib` 指定。

| 項目 | FPGA 時頻圖 | 與主系統的差別 |
|---|---|---|
| 窗、hop、幀數 | 384 點 Kaiser β5、268、3,514 幀 | 相同；網頁的 STFT 設定不適用，會停用 |
| 頻率 bin | 預設 312（160 kHz）；可選 416（120 kHz） | FPGA 補零到 512 點、輸出 416 個 bin。直接用 416 會改變 YOLO 的偵測結果（已知類別的框約多 13.5%），所以預設內插回 312。依據見 `iWave_bladeRF2_rx_FPGA/doc/memo/memo_stft_offload.md` 第 11 節 |
| 頻寬、增益、接收模式、settle | 與「比照主系統」的來源相同 | 相同 |

接收模式是 quick tune 或一般換頻時，串流從開始到停止都開著，換頻後用 frame 的時戳丟掉換頻前與 settle 期間的資料。

途中遺失 frame 時接著重新收一張，次數顯示在「資料來源資訊」的 `lost`。同一張影像也能用原本的「bladeRF（比照 iSmartWave YOLO 擷取）」來源收 IQ。

## 不開網頁量測

```bash
./run.sh yolo-bench --source synthetic --model none -n 200
```

```bash
./run.sh yolo-bench --source bladerf --model /share/best_0427.hef -n 500 --json
```

`--set SECTION.KEY=VALUE` 可覆寫任何設定，例如 `--set spectrogram.fft_size=512 --set rf.receive_mode=iwave`（`iwave`、`quick` 或 `normal`）。
`--model none` 表示不推論。用時頻圖版的 libbladeRF 時，`--lib <目錄>` 要放在 `yolo-bench` 前面；沒給就沿用網頁上選的那份。

## 量測口徑

- **擷取合計**：從 `read()` 開始到拿到 IQ（含換頻、drain、`sync_rx`、轉 complex64）。
- **佇列等待**：IQ 在擷取與處理之間等了多久。處理比擷取慢時，佇列滿了會丟最舊的一筆（「丟棄」計數），與主系統 `put_latest` 相同。
- **處理合計**：時頻圖轉換 + 前處理 + 推論 + 後處理。
- **端到端延遲**：擷取開始 → 偵測框出來。
- 想看各段「不互相干擾」的純耗時，關掉「擷取與處理分執行緒」，改為擷取完才處理。
- torch 執行緒預設 1，與主系統 recog worker（`torch.set_num_threads(1)`）相同。
- 模型推論包含 `create_bindings` 與等待 Hailo 完成，與主系統 `hailo.infer` 口徑相同；載入後先暖機 2 次，不計入統計。

## 與主系統的差異（刻意或已知）

- 主系統每個 recog worker 是獨立行程，共 3 個共用一顆 Hailo；本軟體只有一條處理執行緒，量的是單張的延遲與單線吞吐。
- 主系統把 IQ 寫進預先配置的 SHM；本軟體每筆新配置一塊 complex64 陣列（避免處理中被覆寫），`int16 → complex64` 可能略慢一點。
- HEF 輸出 head 以 shape 配對（bbox 64 通道、stride = 輸入高／輸出高），不依賴輸出名稱排序，所以換別的 HEF 也能用；對 `best_0427.hef` 結果相同。
- Ultralytics（`.pt`）後端用 ultralytics 自己的依類別 NMS，與主系統的 Known 優先 NMS 不同，只適合比較速度。

## 新增直接提供時頻圖的來源

管線看 `Frame.kind`：來源給 `iq` 就做 STFT，給 `spectrogram_db` 就直接進前處理，統計表自然少掉「時頻圖轉換」那幾段。新增一個來源只要：

1. 在 `bladerf_monitor/yolo/sources/` 新增類別，繼承 `FrameSource`，設 `provides = KIND_SPECTROGRAM`；
2. `open()` 開裝置；`read()` 回傳 `Frame(spectrogram_db=(時間, 頻率) float32 dB, spectrogram_params={"fft_size":…, "overlap":…, "window":…}, timings={"rf.xxx": 秒, …})`；
   來源端想顯示的細項耗時用 `rf.` 或 `src.` 開頭放進 `timings`，表格會自動列出；
3. 在 `sources/__init__.py` 的 `_factories` 與 `SOURCE_LABELS` 各加一行，`config.SOURCE_TYPES` 加上名稱。

`bladerf_stft`（FPGA 時頻圖）與 `spectrogram_file`（讀 `data/yolo/spectrogram/*.npy`）都是這樣接的。
頻率方向需與主系統一致：欄 0 是最低頻（`fc − bw/2`），列是時間。

## 檔案

- `data/yolo/iq/`：IQ 重播檔（`.cf32`/`.cfile`/`.fc32` complex64、`.sc16` bladeRF int16、`.cs8` int8、`.npy` complex），可附同名 `.json`：
  `{"sample_rate_hz": 61440000, "bandwidth_hz": 50000000, "center_freq_mhz": 2425}`
- `data/yolo/spectrogram/`：dB 時頻圖 `.npy`（2D 或 3D 堆疊），同名 `.json` 可帶 FFT 參數。
- 網頁「儲存這筆」會把最新一筆 IQ 存成 `data/yolo/iq/cap_*.cf32` + `.json`：先停主系統用 bladeRF 錄幾筆，之後主系統執行中也能重播比較參數。
- `model/`：放自己的模型檔（不進 git）；另外也會列出 `models/`、`/share`、`/usr/share/hailo-models`、`../ismartwave/assets/models`、`../ismartwave/deploy/encrypted/assets`。

加密模型 `.hef.enc` 的金鑰來源依序為環境變數 `ISMARTWAVE_MODEL_KEY`、`ISMARTWAVE_MODEL_KEY_FILE`、`../ismartwave/config/model.key.env`（可用 `--ismartwave-dir` 指定位置）。

## 偵測框與兩張影像

YOLO **只在模型輸入**（預設 1280×128，uint8 → 模糊 → resize）上辨識一次。框以 0–1 正規化座標記錄，
同一組框再畫回原始解析度時頻圖（3514×312），用來檢查縮小後的框是否確實蓋住原圖中的訊號；原圖本身不送進模型。
影像 API 以 `seq` 指定要畫哪一張，所以圖上的框與旁邊的偵測表一定來自同一張。

## 程式

```
bladerf_monitor/yolo/
  service.py     與 Monitor 的接點：借用裝置、模型目錄、建立引擎；api.py：/api/yolo/…；options.py：命令列參數；bench.py：yolo-bench
  pipeline.py    引擎：擷取執行緒 → 佇列（滿了丟最舊）→ 處理執行緒；即時套用設定
  config.py      設定、範圍檢查與存檔
  rf_profile.py  主系統 bladeRF YOLO 參數
  frames.py      Frame：來源 → 管線的資料（iq 或 spectrogram_db 擇一）
  sources/       資料來源：bladeRF IQ、bladeRF FPGA 時頻圖（各有 iWaveRx 版）、模擬 IQ、檔案
  dsp/           可調參數 STFT 與窗函數
  model/         前處理、解碼與 NMS、Hailo／Ultralytics／不推論
  metrics/       各段滑動統計；CPU／溫度／執行緒取樣
  render.py      時頻圖與模型輸入轉 JPEG，只在網頁要圖時才做
bladerf_monitor/static/
  yolo.js、yolo-help.js、charts.js   頁面、參數說明、以張數為橫軸的圖
```
