# BladeRF Monitor

用瀏覽器觀察與測試 bladeRF 2.0 micro：排任務鏈（IQ / Sweep / 交替），看即時時頻圖、
掃頻結果，以及每個階段花了多少時間。只做接收，不寫 flash、不載入 FPGA。

## 啟動

```bash
./run.sh
```

瀏覽器開 `http://localhost:8090/`，區網其他電腦用啟動時印出的網址。
參數：`--port`、`--host 127.0.0.1`（只給本機用）、`-v`。

用自編、未安裝的 libbladeRF（例如比較修改前後）：

```bash
./run.sh --lib ~/git_repo/BladeRF2_sweep_FPGA/bladeRF2_sweep_ext-0.16.0-S.2/bladeRF/host/build-host/output
```

`--lib` 必須是第一個參數。實際載入的檔案會印在啟動訊息，也列在「裝置資訊」分頁；
自編版與安裝版的版本字串相同，要看檔案路徑才分得出來。

> 網頁**沒有登入保護**。預設監聽所有網路介面，同網段的人都能操作裝置。

需求（本機皆已具備）：Python 3.13、numpy、libbladeRF 與 `bladerf` Python binding。
sweep 需要 sweep revision 的 FPGA 影像；quick tune sweep 另需含 `bladerf_sweep_plan_profiles` 的版本。

## 和主系統的關係

一片 bladeRF 同一時間只能給一個程式使用。本軟體**不是旁聽主系統**，而是自己控制裝置，
照您排的任務鏈執行。使用前先停掉主系統：

```bash
sudo systemctl stop ismartwave.target
```

用完按畫面上的「釋放裝置」（或關掉本軟體），再啟動主系統：

```bash
sudo systemctl start ismartwave.target
```

## 操作

1. 左上「裝置」選單或首頁卡片：選一片 bladeRF 並連接。
2. 左側排任務鏈：IQ、Sweep、等待，可調順序、停用、複製；循環次數 0 表示一直跑。
3. 按「開始」。停止會等目前這一筆擷取或掃描做完。
4. 「任務」選單可儲存任務鏈（存在 `data/presets.json`）、匯出與匯入 JSON。
5. 「設定」選單調整更新間隔、色階與頻譜縱軸範圍。
6. 「裝置資訊」分頁看韌體、FPGA、USB 速度、溫度、RX 設定與 spur 校正狀態。

### 兩種 Sweep

| 方式 | 做法 | 範圍 | 特性 |
|---|---|---|---|
| 一般 `sweep_plan` | libbladeRF 自行規劃 LO | 70–6000 MHz | 第一次規劃全頻段約 3 秒，之後沿用 |
| quick tune | 比照主系統：75、125…5975 MHz 格點 + `sweep_plan_profiles` | 50–6000 MHz | 第一次要預載 119 個 quick tune，約 2.5 秒 |

### 交替執行時要注意的耗時

一般 `sweep_plan` 和 quick tune 共用裝置上的 fastlock profile。任務鏈同時用到兩者時
（一般 sweep + quick tune 的 IQ 或 sweep），每個循環都得重做預載與規劃，耗時表看得到
「quick tune 預載」每次約 2.5 秒。這是避免掃到錯誤 LO 的必要代價；要量穩態速度，
整條任務鏈請只用其中一種。

一般 `sweep_plan` 和 IQ 交替時，只要寫入一次取樣率或頻寬（即使數值相同），plan 就會過期，
下一次 sweep 得重新規劃約 3 秒，耗時表會出現「sweep 重新規劃 (plan 過期)」。避免方式擇一：

- IQ 改用 **61.44 MS/s、頻寬 = sweep 可用頻寬 × 1.25**（可用 40 MHz → 50 MHz），plan 就能沿用。
- sweep 改用 **quick tune**：規劃只是複製已預載的 profile，每次幾乎不花時間；
  IQ 也選 quick tune 換頻，可省掉一般換頻約 110 ms。

## 耗時表怎麼讀

| 階段 | 內容 |
|---|---|
| 設定 RF 參數 | 取樣率、頻寬、增益（只寫入有變動的值） |
| 換頻 | 一般調頻或 quick tune |
| 建立串流 | `sync_config` + 啟用 RX |
| 丟棄舊樣本 | 參數變更後清掉 ring buffer 再等穩定。只有 quick tune 換頻時等 3 ms（實測 2 ms 內穩定），改取樣率／頻寬／增益、一般換頻或新建串流仍等 10 ms（比照主系統） |
| IQ 擷取 | 正式的 `sync_rx` |
| sweep 規劃 / 首次接收 / 接收 / 結束 | 「首次接收」含串流啟動 |
| 啟動準備：… | 按「開始」後、第一個循環前的一次性工作：套用第一個步驟的取樣率與頻寬、預載 quick tune、規劃 sweep。列在「整體」，不算進任何循環，所以第一個循環就接近穩態 |
| 時頻圖運算 (背景) | 另一執行緒，不計入步驟時間；忙不過來會略過畫面，不會拖慢擷取 |

速度卡片：IQ 的「MS/s」「MB/s」「有效接收比例」以步驟實際耗時計算（含換頻等所有開銷）；
sweep 的「穩態掃描速率」不含首次接收、規劃與結束。
「串流錯誤」是 libbladeRF sweep 串流統計中 `frames_corrupt`、`resyncs`、`steps_missing`、
`steps_duplicate`、`fft_overflows`、`sync_timeouts` 在每個步驟內的增量總和，正常應為 0；
不為 0 時「訊息」區會列出是哪一項。IQ 擷取開頭連續 16 個以上樣本全為 0 時，也會在「訊息」區警告（雜訊很弱時零星的 0 是正常的）。

量到的數字是本軟體單獨執行時的結果。主系統同時還在做辨識、傳輸等工作，
不能直接當成主系統內的耗時。

## 限制

- 不支援 TX、超取樣（> 61.44 MS/s）、雙 RX 同時擷取。
- IQ 資料不存檔。
- 時頻圖固定 1024 點 FFT，每格取最大值；Pi 5 上運算約 80–90 ms，畫面更新比擷取慢。
- 頻譜縮圖每點取區內最大值，放大後可看到原始解析度（約 60 kHz）。

## 開發

```bash
python3 -m unittest
```

測試不需要硬體。程式在 `bladerf_monitor/`：`device.py`（硬體操作）、`session.py`
（任務鏈執行）、`chain.py`（任務格式）、`stats.py`、`dsp.py`、`server.py`、`static/`（網頁）。
