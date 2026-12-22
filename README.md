# BladeRF Monitor

用瀏覽器觀察與測試 bladeRF 2.0 micro：即時 Sweep、IQ 擷取、FPGA 算好的 STFT 時頻圖、WiFi（DSSS / OFDM）解碼、YOLO 辨識流程、排任務串，
看掃頻結果、時頻圖、解碼計數、FPGA 的 ALM / M10K / DSP 用量、裝置與軟韌體版本，以及每個任務、每個階段花了多少時間。
介面風格比照 HackRF Monitor。只做接收；「版本管理」頁可以把各版 FPGA 影像載入 RAM 或寫入 flash，其他頁面不會更動板子上的影像。

## 啟動

```bash
./run.sh
```

瀏覽器開 `http://localhost:8090/`，區網其他電腦用啟動時印出的網址。
參數：`--port`、`--host 127.0.0.1`（只給本機用）、`-v`。

用自編、未安裝的 iWaveRx libbladeRF（例如系統裝的是舊版，或要比較兩版）：

```bash
./run.sh --lib ../iWave_bladeRF2_rx_FPGA/.build/host-install
```

也可以在網頁「總覽」的「改用其他 libbladeRF」直接切換：先在另一個程序試載，可用才切換，Monitor 重新啟動幾秒後會接回原本的裝置。
選擇存在 `data/library.json`，下次啟動沿用；有給 `--lib` 時以 `--lib` 為準，選的那份不能用時改用系統安裝的。
要連 FPGA 影像一起換，請用「版本管理」頁（見下方「更換 FPGA 影像」）。
清單包含系統安裝的、`--lib` 指定過的、下面建置的各發行版本，以及旁邊專案的 `.build/host-install` 與 release 套件；不會更動系統安裝的檔案。

要能選所有發行版本，先執行一次（需要 docker，每版約 5 秒，已建置的會跳過）；也可以在「版本管理」頁逐版按「建置」：

```bash
tools/build_libraries.sh
```

它從旁邊 `iWave_bladeRF2_rx_FPGA` 的 git 紀錄找出各版本，建置到 `libbladeRF/v<版本>`；後面加版本號（例如 `1.2.0`）只建置那一版。
出新版本後在該 repo `git fetch`，再執行一次即可。那個 repo 裡沒有的版本（例如 v1.0.3 在另一份 clone），以 `IWAVE_REPO` 指定位置：

```bash
IWAVE_REPO=<有 v1.0.3 的 iWave_bladeRF2_rx_FPGA> tools/build_libraries.sh 1.0.3
```

`--lib` 必須是第一個參數，可以是 iWaveRx 的安裝前綴（`lib/` 與 `python/` 會一起使用），
或 `libbladeRF.so` 所在的目錄（Python binding 用系統安裝的）。實際載入的版本與檔案印在啟動訊息，也列在「總覽」。

> 網頁**沒有登入保護**。預設監聽所有網路介面，同網段的人都能操作裝置，**包括更換 FPGA 影像與寫入 flash**。不需要從其他電腦操作時請加 `--host 127.0.0.1`。

需求：Python 3.10 以上、numpy、libbladeRF 與 `bladerf` Python binding；YOLO 辨識另需 `requirements.txt` 的套件（見「YOLO 辨識」）。各功能另外需要：

| 功能 | FPGA 影像 | libbladeRF |
|---|---|---|
| STFT 時頻圖、YOLO 的 FPGA 時頻圖來源 | 時頻圖版 v1.0.3（`iwave_rx_stft-v1.0.3-xA4.rbf`） | 時頻圖版 v1.0.3 |
| iWaveRx 的 IQ | 任一 iWaveRx 影像 | 與影像同一種（見下） |
| iWaveRx 的 Sweep、解碼（一個 Wi-Fi 頻道） | iWaveRx v1.0.0 以後，v1.0.3 除外 | 含 `bladerf.iwave_rx`，v1.0.3 除外 |
| 同時解 2 個／3 個 Wi-Fi 頻道 | v1.1.0／v1.3.0 以後 | 同左 |
| 2.4all、5.8all（雙天線解碼） | xA9 影像，需 5 V DC 供電 | 同上 |
| iWaveRx 的 IQ 只收一支天線 | 同 iWaveRx 的 IQ | `capture_iq()` 有 `antenna` 參數的版本；舊版只能兩支 |
| iWaveRx 的 IQ 選 61.44 MS/s | 同 iWaveRx 的 IQ | `capture_iq()` 有 `sample_rate_hz` 參數的版本；舊版只有 76.8 MS/s |
| iWaveRx 的 IQ 只收一支時用 16 位元 | 同 iWaveRx 的 IQ | `IqInfo` 有 `sample_bits` 欄位的版本；舊版只收一支時也是 8 位元 |
| 錄製原始訊號 | 同 iWaveRx 的 IQ | 同 iWaveRx 的 IQ，並支援 16 位元 |
| 訊號實驗室（回放與 SNR 測試） | 不需要裝置 | 任一份有解碼功能的（建議 v1.4.0），可以和目前載入的不同 |
| quick tune sweep | 有 sweep 的影像 | 只有含 `bladerf_sweep_plan_profiles` 的舊版；iWaveRx 的版本已移除 |

iWaveRx 有兩種版本，影像與 libbladeRF 要用同一種：v1.0.3 是時頻圖版，只有 IQ 與 STFT；v1.0.2 以前與 v1.1.0 以後有
IQ、Sweep 與解碼。Monitor 兩種都支援，不看版號，由影像的能力位元與 libbladeRF 提供的功能判斷；兩邊不是同一種時會說明要換哪一邊。
時頻圖版的 iWaveRx IQ 頻寬固定 56 MHz；v1.0.3 還固定兩支天線、8 位元、76.8 MS/s，之後的版本可以選天線與取樣率。

目前的影像或 libbladeRF 做不到的功能仍會留在畫面上：頁面、按鈕與選項變暗、不能操作，並寫明原因；
頁面上方的「到版本管理更換」可以直接去換版本。任務串裡做不到的步驟也會標示，要停用或刪除才能執行。

## 和其他程式共用裝置

Monitor 是獨立的測試工具，自己控制 bladeRF，不依賴其他專案的程式。一片 bladeRF 同一時間只能給一個程式使用：
開始前先停掉正在使用這片板子的程式；要讓其他程式接手時，按畫面上的「釋放裝置」（或關掉 Monitor）。

## 頁面

左側選單切換頁面；上方列顯示裝置、目前任務（附「停止任務」）、主機 CPU／溫度／記憶體／負載與 RFIC 溫度。

| 頁面 | 內容 |
|---|---|
| 總覽 | 連接／釋放裝置；裝置資訊（型號、序號、USB、FPGA 容量、Flash、iWaveRx 能力、RFIC 溫度、功耗與供電來源）、軟體／韌體版本（FX3 韌體、FPGA、libbladeRF 版本與實際載入的檔案、Python binding、numpy、Python）、主機；RX 能力範圍、目前 RX 狀態、spur 校正；**FPGA 資源**（ALM／M10K／DSP 用量、各區塊、各版影像比較）；運作速度（數字方塊 + 趨勢圖）、系統負載圖、最近任務 |
| 即時 Sweep | 設定方式（iWaveRx／`sweep_plan`／quick tune）、範圍、增益、dwell、通道、次數；頻譜（AVG／MAX／Max hold，可拖曳放大）、瀑布圖、峰值、速度方塊、階段耗時 |
| IQ 擷取 | 設定方式（iWaveRx 76.8 或 61.44 MS/s，可選 RX1、RX2 或兩支：只收一支時自動 16 位元、兩支 8 位元，時頻圖上方標示位元數／一般／quick tune 換頻）、中心頻率（可多個）、長度、重複、循環；每個中心頻的時頻圖、速度方塊（含換頻與丟棄舊樣本平均）、階段耗時 |
| STFT 時頻圖 | FPGA 做完 FFT，主機只收時頻圖。設定接收模式（iWaveRx／quick tune／一般換頻）、中心頻率（可多個）、天線、增益、長度、頻寬；每個中心頻的時頻圖（416 格 × 120 kHz，中心 ±24.96 MHz）、擷取速度、遺失次數、階段耗時。只有時頻圖版 |
| WiFi 解碼 | 設定頻段、1–3 個頻道、DSSS／OFDM／DJI、天線、頻寬、增益、停留時間。結果分兩個檢視，在標題旁切換：**目標**（收到的無人機一架一列：識別碼、位置、高度、速度、操作者，與解出的 frame）；**運行狀況**（各頻道計數、DJI 封包與解出數、OFDM 視窗的去向、解碼速度與負載趨勢、離線速度測試、Wi-Fi 區塊的 FPGA 用量）。左下的**錄製原始訊號**把 IQ 存檔，可固定頻段或輪詢多個頻段 |
| 訊號實驗室 | **回放與加工**：回放錄製檔、疊加背景雜訊、看解出的封包；**SNR 測試與比較**：同一筆錄製在多個 SNR 下的解碼率曲線，多筆結果並列比較，匯出 CSV／JSON |
| YOLO 辨識 | **流程監控**：YOLO 辨識每一段的耗時、FPS、端到端延遲與 CPU，可即時改來源、接收模式、STFT 參數與模型；**多頻點偵測**：每個中心頻率一格，顯示時頻圖、模型輸入與偵測框 |
| 任務串 | 排 Sweep／IQ／STFT／解碼／等待，每步各選方式，或一鍵套用到全部；儲存、載入、匯出、匯入。執行時看整體運作速度、循環與步驟耗時趨勢、最近一個循環的時間軸、各任務分析（佔循環比例、速度、核心時間比例、每次開銷）、階段耗時、逐次執行明細 |
| 版本管理 | 列出掃描到的所有 iWaveRx 影像、各版的功能與配對的 libbladeRF；載入 RAM 或寫入 flash、建置缺少的 libbladeRF、切換 libbladeRF |
| 歷史紀錄 | 每次任務結束自動記一筆（設定 + 統計，存在 `data/history.json`，保留 100 筆）。可檢視單筆、載入回任務串、匯出 JSON；**勾選多筆比較不同配置**（含 DJI 封包數、解出數、解出比例與主機丟棄），每列標出最佳值 |
| 顯示設定 | 更新間隔、趨勢圖時間範圍、色階與頻譜縱軸範圍（存在瀏覽器） |

加了點狀底線的項目都有說明：滑鼠停留約 0.4 秒（鍵盤 Tab 移到欄位，或觸控長按）會顯示意義、範圍與調整建議，
按 Esc 或移開就關閉。內容都在 `static/help.js`（YOLO 頁在 `static/yolo-help.js`），以畫面上的標籤對應；新增或改名欄位時要一起改。

## 操作

1. 「總覽」按「連接」（或上方裝置選單）選一片 bladeRF。
2. 單純看掃頻或 IQ：到「即時 Sweep」或「IQ 擷取」設定後按開始；次數／循環填 0 表示一直跑。
3. 比較配置：到「任務串」排好步驟執行，換一種配置（例如切換方式或 Wi-Fi 頻道數）再執行一次，
   到「歷史紀錄」勾選這幾筆按「比較勾選的紀錄」。
4. 停止會等目前這一筆擷取或掃描做完。同一片裝置同時只能跑一個任務（各頁面共用）。
5. 任務串存在 `data/presets.json`。

### 更換 FPGA 影像

「版本管理」頁掃描 Monitor 所在的**父層資料夾**，把找到的影像都列出來：

- 各專案工作目錄的 `fpga/images/`，以及解開的 release 套件；
- 各專案 git 紀錄中**所有分支與標籤**的 `fpga/images/`。不必切換分支，也不會更動那個專案。

只列發行檔名 `iwave_rx[_stft]-v<版本>-x<A4|A9>.rbf`，而且旁邊要有 `.sha256`；合成的中間結果不列。出新版本後在該專案 `git fetch`，再按「重新掃描」。

| 動作 | 效果 |
|---|---|
| 載入 RAM | 立即生效，斷電後恢復成 flash 內的影像。適合試用 |
| 寫入 flash | 之後每次上電都載入這一版。要輸入 `FLASH` 確認；寫完會讀回比對。預設接著也載入 RAM，不必重新上電 |

- 載入 RAM 後會重新開啟板子確認 FPGA 有回應，沒有就換一種方式再載入，最多 3 次。
- 載入前核對 SHA-256 與板子的 FPGA 型號（A4／A9），不符就不動作。裝置任務、YOLO 辨識、回放或速度測試執行中不能載入。
- 影像要搭配同一種 libbladeRF。預設載入後自動切換到配對的那一份：同版本優先，沒有就用同一種中最新的，也可以先按「建置」。切換時 Monitor 會重新啟動幾秒並接回裝置。
  libbladeRF 只有 Monitor 自己使用，**不會安裝到系統，也不影響其他程式**；其他程式要用新影像時，請另外更新它們的 libbladeRF。
- 寫入 flash 時不要拔掉板子。FX3 韌體與 spur 校正不會被更動；萬一中斷，板子只是上電後沒有影像，回到這一頁重新寫入即可。寫入中關閉 Monitor，會等寫完才結束。
- 「執行中」由 FPGA 的能力位元判斷。v1.3.0 與 v1.4.0 的能力相同，只有由這一頁載入過（紀錄在 `data/images.json`）才分得出來。

### WiFi 解碼頁的數字

「目標」檢視把帶 OpenDroneID 的 frame 依來源位址合併、DJI DroneID 依識別碼合併（同一架的 `INFP` 與 `CRYP` 算同一個，說明欄分別列出筆數與最後收到時間），從開始任務或重置統計後累計，
涵蓋任務串的所有解碼步驟。沒有識別碼的 DJI 封包（解碼失敗或內容不是已知格式）分不出是哪一架，合併成一列「無法識別」；
其中解不開、同步符號的相關分數又低於 0.27 的當成雜訊誤觸發，不列為目標，只出現在下方的 frame 清單。
「平均 筆/s」是次數除以從第一次收到該目標起的收聽時間（不含 Sweep、IQ 與切換）。
「狀態」標示目標是否還收得到：連續收聽 10 秒（同樣只算解碼停留的時間）沒收到就標為已消失，再收到會恢復；任務停止後無從判斷，標為已停止。frame 預設只列有無人機資料的，勾「含一般 Wi-Fi」才列出 Beacon 等其他 frame。
「運行狀況」按鈕出現 ▲ 表示有資料漏接或丟棄，可能因此漏掉目標。以下是「運行狀況」的數字。

DSSS 在 FPGA 內解到 FCS，主機只收到帶 OpenDroneID 的 frame，其餘只有計數。OFDM 由 FPGA 切出視窗，
主機用**一個**執行緒解碼，所以解碼速度的瓶頸在主機。

| 數字 | 意義 |
|---|---|
| OFDM 視窗／主機解碼 | FPGA 送來的視窗數，與扣掉太短、缺塊、丟棄之後真正解碼的數量 |
| 漏接的視窗 | 主機來不及解而丟棄、FPGA 溢位、缺塊的總和，正常應為 0 |
| DJI 封包數／解出數 | 主機收到的 DJI DroneID 視窗數，與其中兩個 CRC 都正確的數量；解出比例是兩者相除。步驟開了「同時收 DJI」才顯示 |
| DJI 主機丟棄 | 資料完整、但佇列已滿或停留被停止而沒有解碼的 DJI 封包，正常應為 0 |
| 各 DJI 通道計數 | FPGA 內每個通道的 CP 事件、ZC 確認與丟棄（來不及確認的候選位置，不等於漏掉的封包）。一次停留中 ZC 確認與丟棄超過 255、CP 事件超過 65535 會回繞，總數以主機的 DJI 封包數為準 |
| 每次停留額外時間 | 實際耗時減停留時間：調頻、啟動偵測器、等佇列解完 |
| 行程 CPU | 整個 Monitor 行程（含網頁），100% 是一個核心 |
| 解碼執行緒負載（推算） | 各結果的視窗數 × 速度測試量到的平均時間 ÷ 停留時間；接近 100% 就會開始丟棄。做過速度測試才有 |
| 標 ≥ 的頻道視窗數 | FPGA 計數只有 8 位元，一次停留超過 255 個會回繞，只能當下限；總數由主機計數，不受影響 |

歷史紀錄的統計有 `dji_packets`、`dji_decoded`、`dji_dropped`，只加總有收 DJI 的步驟，沒收的不存這三欄（畫面顯示「—」）。
加入這三欄之前的紀錄，有收 DJI 的顯示「未知」，不是 0。

「解碼速度測試」用內附的 53 個實錄 OFDM 視窗與兩段 RTL 模擬串流（各 12 ms 訊號）量主機的解碼能力，
並核對結果與預期相同；不需要裝置，約 1 秒，結果存在 `data/bench.json`。要比較主機或 libbladeRF 版本時請在任務停止時執行。

### 錄製與 SNR 測試

用一次近距離的錄製，推估不同距離（SNR）下 DJI 與 RID 的解碼率：

1. **錄製**：「WiFi 解碼」頁左下選固定頻段或輪詢、設定時間（最長 120 秒，每秒約 0.31 GB），填上實際距離。
   訊號要強但不削波（削波 % 接近 0）；每個目標最好有幾十個封包，DJI 約每秒 1–2 個。
2. **回放**：到「訊號實驗室」選這筆，按「回放並解碼」。設定「SNR 降低」可以先看加工後的樣子，或另存成新檔。
3. **測試**：切到「SNR 測試與比較」，設定 SNR 範圍與間隔後開始。先解一次原始檔當基準，再逐一核對每個封包在各 SNR 下是否還解得出來。
4. **比較**：勾選多筆結果。橫軸可選 SNR、SNR 降低量或等效距離。

| 加工方式 | 做法 | 用途 |
|---|---|---|
| 模擬距離變遠 | 訊號衰減，補雜訊讓雜訊底不變 | 距離測試；FPGA 收到的強度和真的拉遠相同 |
| 提高雜訊底 | 訊號不變，只加雜訊 | 環境干擾變強；加太多會削波 |

雜訊可以依錄製檔自己的雜訊底產生（相同種子結果相同），或用另一筆背景錄製。自由空間每降 6 dB 相當於距離加倍，實際環境通常衰減更快，
所以等效距離只適合相對比較，仍要在幾個實際距離各錄一筆核對。

解讀結果時注意：

- 錄下的是 FPGA 解碼器的輸入，偵測由 `detector.py` 以相同的位元數重現（和 v1.4.0 的 RTL 模擬結果逐位元相同），後段用 libbladeRF 解碼。
  沒有模擬 FPGA 來不及確認、輸出溢位與主機丟棄；要量這些請用即時解碼。
- 基準是原始檔解得出的封包，曲線不含原始檔本身的漏失。DSSS RID 要另外看「偵測與解碼」的「因取樣相位沒解出」：
  FPGA 停在最先找到 SFD 的取樣相位，那個相位解不開就放棄整個 frame，訊號很強時也會發生。
- 解出數少時信賴區間很寬，區間重疊就不能說哪個比較好。

錄製檔在 `data/recordings/<編號>/`（`iq.sc16` 是 int16 交錯的 I、Q，76.8 MS/s；`meta.json` 是設定與各段位置），
結果在 `data/lab/`（保留 200 筆）。回放時不能執行裝置任務，反過來也是。

### YOLO 辨識

量 YOLO 辨識流程每一段的耗時（擷取 → 時頻圖 → 前處理 → 推論 → 後處理）。量測口徑、檔案格式與新增來源的方法見 [docs/yolo.md](docs/yolo.md)。

`run.sh` 依序使用 `$BLADERF_MONITOR_PYTHON`、本專案 `.venv`、`python3`。這一頁需要的套件用以下指令安裝：

```bash
python3 -m venv --system-site-packages .venv && .venv/bin/pip install -r requirements.txt
```

沒裝這些套件時其他頁面照常使用，只有這一頁會說明缺什麼。torch、HailoRT、Ultralytics 都是選用：沒有 torch 時 STFT 改用 numpy，沒有 HailoRT 時不能跑 `.hef`。

- 開始辨識時會自動借用「總覽」連接的裝置，停止後接回；期間其他頁面不能執行任務。上方列的「停止任務」也能停止辨識。
- 模型放 `model/`，在「模型」的「模型檔」選單選擇，辨識中切換會自動重新啟動；放入新檔後，沒在辨識時約 15 秒內會出現在選單。另外會列出 `models/` 與 `/usr/share/hailo-models`，其他目錄用 `--model-dir` 指定（可重複）。預設不選模型，選過的會記住。
- 啟動參數：`--yolo-source`、`--yolo-model`、`--yolo-autostart`（啟動後直接開始辨識）。
- 多頻點偵測的全螢幕版面在 `/detections`，網址參數可固定顯示方式，例如 `/detections?mode=last_hit&max=8`。
- 不開網頁量測：`./run.sh yolo-bench --source synthetic --model none -n 200`。

這一頁取代原本獨立的 YOLO_Recognize_Monitor（8092 埠）。要沿用舊設定與錄音，把它的 `data/settings.json`、`data/iq/`、`data/spectrogram/` 複製到這裡的 `data/yolo/`，自己的模型複製到 `model/`。

### FPGA 資源

FPGA 不會回報用量。顯示的是影像編譯時固定的配置，取自 Quartus 報告（`bladerf_monitor/fpga_images.json`），
依裝置的能力位元辨識影像，也可以手動指定；不在表內的影像顯示未知。
v1.3.0 與 v1.4.0 的能力位元相同，會同時列出並顯示 v1.4.0 的用量。有新影像時，用
`tools/fpga_resources.py <xxx.fit.rpt>` 產生分區資料加進表內。

### Sweep 的方式

| 方式 | 做法 | 範圍 | 特性 |
|---|---|---|---|
| iWaveRx | `iwave_rx.Receiver.sweep()` | 70–6000 MHz | 第一次規劃全頻段約 2.6 秒，之後沿用 |
| 一般 `sweep_plan` | libbladeRF 自行規劃 LO | 70–6000 MHz | 第一次規劃全頻段約 3 秒，之後沿用 |
| quick tune | 舊版 libbladeRF：75、125…5975 MHz 格點 + `sweep_plan_profiles` | 50–6000 MHz | 第一次要預載 119 個 quick tune，約 2.5 秒 |

### STFT 時頻圖

FPGA 以 61.44 MS/s 每 268 個取樣（4.36 µs）算一次 512 點 FFT，送出中間 416 格的對數功率。畫面的刻度已換算成和 IQ 時頻圖相同
（滿刻度的單音是 0 dBFS）；「RMS」只含送出的 ±24.96 MHz，「最強一格」不是取樣峰值。途中有 frame 遺失時整筆不採用，
計入「STFT 遺失」並列在「訊息」，任務會繼續。

接收模式有三種，都需要時頻圖版的影像與 libbladeRF，收到的時頻圖格式相同：

| 接收模式 | 串流 | 換頻 | 增益 |
|---|---|---|---|
| iWaveRx（預設） | 持續開啟（舊版 libbladeRF 每次重開） | quick tune，由 iWaveRx 處理，等 1 ms 穩定 | 0–60 dB |
| quick tune 換頻 | 持續開啟 | 套用預載的設定，等 3 ms 穩定 | −15–60 dB |
| 一般換頻 | 持續開啟 | 每次完整調頻，等 10 ms 穩定 | −15–60 dB |

後兩種以 frame 的時戳丟掉換頻前與穩定之前的資料。開始時要借 iWaveRx 選一次天線，換另一支天線時要重做並重新預載，
所以任務串輪流用兩支天線時請選 iWaveRx。

在 xA4、USB 3 上實測，每筆 15.33 ms、7 個中心頻率輪流：

| | 只收 STFT | 與同模式的 IQ（61.44 MS/s、15.33 ms）交替，一輪 |
|---|---|---|
| iWaveRx，libbladeRF 有 `iwave_rx_stft_begin()` | 17 ms | 57 ms |
| iWaveRx，沒有 `iwave_rx_stft_begin()` | 28 ms | 57 ms |
| quick tune 換頻 | 19 ms | 65 ms |
| 一般換頻 | 129 ms | 未量測 |

iWaveRx 串流不停時只等 1 ms，換頻幅度大時，每筆開頭約 1 ms 的中心頻率附近會多一點直流（最多約 9 dB，只影響中心幾格）。
頻寬不是 56 MHz 時，沒有 `iwave_rx_set_bandwidth()` 的 libbladeRF 每筆要設定再還原濾波器，多約 80 ms。

### 交替執行時要注意的耗時

iWaveRx 的步驟之間可以任意交替，規劃會沿用。iWaveRx 和一般 libbladeRF 的步驟混用時，
每次輪替都要重新接手 RX（耗時表的「切換到 iWaveRx」，約 0.1 秒）並重新設定與規劃。

iWaveRx 的解碼固定 76.8 MS/s，sweep 與 STFT 固定 61.44 MS/s，IQ 可選其中一種（預設 76.8）。切換一次取樣率約 0.1 秒，
所以和 IQ 交替的是哪一種，IQ 就選同一個取樣率。實測 STFT 與 IQ 各一筆約 15 ms 交替 15 輪（xA4，2026-12-21）：
IQ 用 76.8 MS/s 時兩個步驟平均 128 與 125 ms，用 61.44 MS/s 時 33 與 40 ms。

iWaveRx 的 IQ 與解碼步驟可以各設增益與頻寬。IQ 用 76.8 MS/s 時一個來回約多花 20 ms；用到的頻寬會在
第一個循環前校正好（「校正頻寬」，每種約 65 ms）。改頻寬需要有 `iwave_rx_set_bandwidth()` 的 libbladeRF，舊版固定 56 MHz。

以下是只用一般 libbladeRF 時的情況。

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
| 丟棄舊樣本 | 參數變更後清掉 ring buffer 再等穩定。quick tune 換頻與改增益等 3 ms（實測都在 2 ms 內穩定），改取樣率／頻寬、一般換頻或新建串流仍等 10 ms |
| IQ 擷取 | 正式的 `sync_rx`；iWaveRx 的「IQ 擷取（含換頻）」把換頻與穩定時間算在內 |
| STFT 擷取（含換頻） | iWaveRx：換頻、啟動串流、收完設定的長度再結束；每次都重新啟動串流 |
| STFT 擷取 | quick tune 與一般換頻：只有接收；換頻與丟棄舊樣本另外計時 |
| 選擇 STFT 天線 | quick tune 與一般換頻的 STFT 開始前，借 iWaveRx 選天線並取得 dB 換算常數 |
| 解碼停留／解碼進出與收尾 | 收聽的時間／調頻、啟動偵測器與解完佇列的時間 |
| sweep 規劃 / 首次接收 / 接收 / 結束 | 「首次接收」含串流啟動 |
| 啟動準備：… | 按「開始」後、第一個循環前的一次性工作：套用第一個步驟的取樣率與頻寬、預載 quick tune、規劃 sweep、校正頻寬。列在「整體」，不算進任何循環，所以第一個循環就接近穩態 |
| 時頻圖運算 (背景) | 另一執行緒，不計入步驟時間；忙不過來會略過畫面，不會拖慢擷取 |

速度卡片：IQ 的「MS/s」「MB/s」「有效接收比例」以步驟實際耗時計算（含換頻等所有開銷）；
sweep 的「穩態掃描速率」不含首次接收、規劃與結束。
各任務分析的「核心時間」是 IQ 與 STFT 擷取、sweep 接收（含首次）與解碼停留佔步驟時間的比例，其餘（設定、換頻、
建立串流、丟棄舊樣本、規劃、結束）算開銷，「開銷 ms/次」是每次執行平均花在這些上的時間。
「串流錯誤」（iWaveRx 沒有這一項，改看狀態旗標）是 libbladeRF sweep 串流統計中 `frames_corrupt`、`resyncs`、`steps_missing`、
`steps_duplicate`、`fft_overflows`、`sync_timeouts` 在每個步驟內的增量總和，正常應為 0；
不為 0 時「訊息」區會列出是哪一項。IQ 擷取開頭連續 16 個以上樣本全為 0 時，也會在「訊息」區警告（雜訊很弱時零星的 0 是正常的）。

量到的數字是 Monitor 單獨執行時的結果。您的應用程式若同時還有其他工作，耗時會不同，不能直接套用。

## 限制

- 不支援 TX。雙 RX 同時擷取與 76.8 MS/s 只有 iWaveRx 方式有。
- xA9 的 2.4all、5.8all 依 API 文件實作，還沒有在 xA9 上測過。
- 收到的目標與解出的 frame 不存檔，只保留 100 個目標與最近 300 筆 frame。DJI 只有識別碼，不解析位置。
- IQ 資料不存檔（「錄製原始訊號」與 YOLO 頁的「儲存這筆」除外）；錄製檔不會自動刪除，要自己注意磁碟空間；歷史紀錄只存設定與統計。
- YOLO 辨識不能排進任務串，也不會記到歷史紀錄；要留下數字請用該頁的「匯出」。
- IQ 時頻圖固定 1024 點 FFT，每格取最大值；Pi 5 上運算約 80–90 ms，畫面更新比擷取慢。
- 頻譜縮圖每點取區內最大值，放大後可看到原始解析度（1024 點影像約 60 kHz，256 點約 240 kHz）。

## 開發

```bash
python3 -m unittest
```

測試不需要硬體；網頁的測試要有 Node.js，YOLO 的測試要有 `requirements.txt` 的套件（用 `.venv/bin/python -m unittest`），沒有時自動略過。程式在 `bladerf_monitor/`：`device.py`（硬體操作）、`session.py`
（任務鏈執行）、`chain.py`（任務格式）、`decode.py`（解碼計數與 frame）、`bench.py`（解碼速度測試）、`images.py`（掃描影像、配對 libbladeRF）、`program.py`（載入 RAM 與寫 flash 的子程序）、`versions.py`（版本管理的工作）、`recording.py`（錄製檔）、`noise.py`（疊加雜訊）、`detector.py`（FPGA 偵測器的軟體版）、`replay.py`（分塊回放的工作程序）、`lab.py`（回放與 SNR 測試）、`library.py`（選擇 libbladeRF）、`fpga.py`（資源表）、`stats.py`（耗時、速度與逐次紀錄）、`system.py`
（主機資訊與負載）、`dsp.py`、`server.py`（含歷史紀錄）、`yolo/`（YOLO 辨識，架構見 [docs/yolo.md](docs/yolo.md)）、`static/`（網頁，無外部套件）。
