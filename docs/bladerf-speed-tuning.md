# bladeRF IQ / Sweep 交替執行的速度調校（給主系統參考）

本文整理 BladeRF_Monitor 實測得到的設定與原因，目的是讓主系統
`/home/iwave/git_repo/ismartwave` 的 bladeRF 接收端達到類似速度。
讀者假設是要修改主系統的 AI agent：先讀「結論」，動手前讀「libbladeRF 的規則」。

環境：Raspberry Pi 5、bladeRF 2.0 micro (USB 3)、firmware 2.6.0、FPGA 0.16.0-S.2、
libbladeRF 2.6.1-S.2（客製 sweep 版，原始碼在
`/home/iwave/git_repo/BladeRF2_sweep_FPGA/bladeRF2_sweep_ext-0.16.0-S.2/bladeRF/host/libraries/libbladeRF`）。

---

## 結論（照做即可得到的設定）

| 項目 | 設定 | 理由 |
|---|---|---|
| sweep 方式 | `sweep_plan_profiles` + 預載的 quick tune 格點（75、125 … 5975 MHz，50 MHz 一格） | 一般 `sweep_plan` 每次規劃要逐一調頻，全頻段約 **3 秒** |
| IQ 換頻 | quick tune（`schedule_retune`） | 0.45 ms；一般 `set_frequency` 約 **110 ms** |
| IQ 與 sweep 的取樣率／RF 頻寬 | **兩者完全相同**：61.44 MS/s、50 MHz | 不同就每次切換都要重寫頻寬（每次約 45 ms，來回約 90 ms） |
| sweep plan | 同一組（通道、LO 列表、取樣率、頻寬、dwell、quick tune 版本）**沿用同一個 plan 物件** | 新 plan 第一次 `sweep_run` 要逐筆寫 Nios profile 對應，119 個 LO 約 **18 ms** |
| 每次 sweep 任務的掃描次數 | 依需求盡量多 | 每個 sweep 任務有約 130 ms 固定開銷（見下），次數越多分攤越少 |
| RF 參數 | 只寫入有變動的值 | 寫一次取樣率或頻寬（即使同值）就會讓 sweep plan 失效 |

主系統現況（2026-11-27 讀碼）：
- 已經是 quick tune + `sweep_plan_profiles`，YOLO 與 sweep 都用 61.44 MS/s / 50 MHz
  （`packages/scheduler/mission_builder.py` 的 `YOLO_SAMPLE_RATE_HZ`、`YOLO_BANDWIDTH_HZ`），這兩點已符合。
- **待改**：`packages/receiver/sa/bladeRF_sweep.py` 的 `run_band_sweep()` 每次拜訪頻段都重新呼叫
  `sweep_plan_profiles`，每次多約 18 ms（119 個 LO 時；LO 少則按比例減少）。見「改法 1」。
- **注意**：`zc_capture_mode="native"`（15.36 MS/s / 15.36 MHz）會破壞「設定相同」這一條，
  每次切換都要重寫取樣率與頻寬；預設的 `yolo_stream` 沒有這個問題。

---

## 實測結果（BladeRF_Monitor）

任務鏈：quick sweep 70–6000 MHz（119 個 LO、dwell 50 µs、每步驟 5 次）
→ IQ 2440 MHz（61.44 MS/s、50 MHz、15.36 ms × 8 次、quick tune 換頻）。463 個循環。

| 版本 | 每個循環 |
|---|---|
| 一般 `sweep_plan` + 一般換頻 IQ（IQ 頻寬 56 MHz） | 約 3600 ms |
| 改 quick sweep + quick tune IQ | 約 830–870 ms |
| IQ 頻寬改成 50 MHz（與 sweep 相同） | 約 746 ms |
| 沿用 quick sweep plan | **約 722 ms** |

最後一版的分配（ms，平均）：

| 階段 | 時間 | 性質 |
|---|---|---|
| sweep 首次接收 | 164.7 | 含 sweep 串流啟動，比一般掃描多約 72 ms |
| sweep 接收 × 4 | 4 × 92.3 | 全頻段一次約 92 ms ≈ 64 GHz/s |
| sweep 結束 (`sweep_stop`) | 32.7 | 9–35 ms 不等，見下 |
| sweep 規劃 | 0（沿用） | 只有第一次約 0.5–17 ms |
| IQ 設定 RF 參數 | 約 6（每循環一次） | sweep 後重寫增益 |
| IQ 換頻 (quick tune) | 0.45 | |
| IQ 建立串流 | 2.7 | `sync_config` + enable |
| IQ 丟棄舊樣本 | 11.6 | 16×8192 樣本 + 10 ms settle，與主系統相同 |
| IQ 擷取 × 8 | 8 × 15.2 | |
| 步驟間未計時 | 約 19 | 停用 RX、資料交接 |

約 80% 的時間在真正收資料。
dwell 100 µs（主系統預設 `sweeper_blade_dwell_us`）每個 LO 多約 50 µs，全頻段一次估計約 98 ms，**未在本輪實測**。

---

## libbladeRF 的規則（為什麼這些設定有效）

原始碼路徑以 `src/board/bladerf2/` 為根。

1. **plan 失效條件**：`bladerf_sweep_run` 檢查 `state->generation != board_data->sweep_generation`，
   不符就回 `BLADERF_ERR_INVAL`（Python：`_bladerf.InvalError`），log 為 “sweep plan is stale”。
   下列呼叫**無條件**讓 generation +1（即使寫入的值和原本相同）：
   `set_sample_rate`、`set_rational_sample_rate`、`set_bandwidth`、`set_rf_port`、
   `get_quick_tune`（規劃中除外）、`set_tuning_mode`（`bladerf2.c`）。
   `set_frequency`、`set_gain`、`schedule_retune` **不會**讓 plan 失效。
   → 主程式必須自行快取 RF 參數，只在值變動時寫入。

2. **一般 `sweep_plan`**（`sweep.c` `_sweep_plan_locked`）：逐一 `set_frequency` + `get_quick_tune`
   每個 LO，全頻段約 3 秒。並會把頻寬設成「可用頻寬 × 1.25」（`sweep_plan.c`
   `bladerf2_sweep_rf_bandwidth_policy`，夾在 200 kHz–56 MHz）。它和 quick tune 共用 fastlock profile，
   兩者混用時每次都要重做預載或規劃。**主系統不要用一般 `sweep_plan`。**

3. **`sweep_plan_profiles`**：只複製呼叫端給的 quick tune，不調頻，約 0.5 ms；
   要求當下取樣率等於 `sample_rate_hz`，否則 INVAL。quick tune 必須在 Nios slot 上連續編號（共 256 個）。

4. **新 plan 的第一次 `sweep_run`**：寫 6 個引擎暫存器，並對每個 step 寫一次
   `NIOS_SWEEP_REG_PROFILE_META`（每次 USB 往返約 150 µs，`state->meta_written` 之後跳過）。
   沿用同一個 plan 才能省掉這段。

5. **sweep 串流啟動與結束比 IQ 慢的原因**：sweep 串流（`_sweep_stream_start` / `_sweep_stream_stop`）
   用 `SC16_Q11_META` 格式、`SWEEP_STREAM_BUFFER_SAMPLES = 2048`。引擎閒置時每個 FFT frame 只送一個 keepalive 字，
   填滿一個 USB 緩衝約 34 ms（由 2048 × 1024 點 FFT 時間估算，未逐項量測）。啟動時有一次「暖機」`sync_rx` 要等第一個緩衝，停用通道時也要等傳輸中的緩衝完成，
   所以 `sweep_stop` 在 9–35 ms 之間跳動。IQ 串流 61.44 MS/s 填一個緩衝只要 0.13 ms，感覺不到。
   這部分要改 libbladeRF，主系統也會受影響。2026-12-01 已在 libbladeRF 端修改並實測，見下節。

6. 串流在連續的 `sweep_run` 之間保持開啟（`state->stream_active`），直到 `sweep_stop`。
   所以同一任務內多次掃描只付一次啟動成本。

---

## libbladeRF 端的修改（2026-12-01，已實測）

只改 libbladeRF，FPGA 與 Nios 沒動。編好的函式庫在
`bladeRF2_sweep_ext-0.16.0-S.2/bladeRF/host/build-host/output/libbladeRF.so`，系統安裝版未更換；
修改前的原始檔備份在 `backup-pre-switch-opt-20261201/`。

| 修改 | 位置 | 預估效果 |
|---|---|---|
| 串流啟動改用 `sync_prime_stream()`，不再預讀等 keepalive 填滿 | `sweep.c` `_sweep_stream_start` | 首次 sweep 約 180 → 100 ms |
| 關閉前先 `sync_request_stop()` 再送 `NIOS_SWEEP_CTRL_FLUSH`（順序不可反） | `sweep.c` `_sweep_stream_stop`、`sync.c` | `sweep_stop` 約 32 ms → 數 ms |
| flatten 的 median 改 quickselect、`pow` 改 `exp` | `sweep.c` `_sweep_flatten_tiles` | 後處理 20.7 → 9.0 ms，之後每次約 104 → 92 ms |

實測（BladeRF_Monitor，同一任務鏈各跑 15 秒暖機 + 60 秒：quick sweep 50–6000 MHz、dwell 200 µs、
增益 20 dB、每步驟 5 次，接 9 個 IQ 步驟各 15 ms、quick tune、61.44 MS/s / 50 MHz）：

| 階段 | 安裝版 | 新版 |
|---|---|---|
| sweep 首次接收 | 183.2 ms | **103.0 ms** |
| sweep 接收 | 110.9 ms | **99.2 ms** |
| sweep 結束 | 25.9 ms | **5.1 ms** |
| sweep 步驟合計 | 665.1 ms | **517.4 ms** |
| 整個循環 | 991.3 ms | **842.3 ms**（−15%） |
| 串流錯誤／異常次數 | 0 / 0 | 0 / 0 |

IQ 各階段兩版相同；sweep 後的 IQ 開頭沒有 FLUSH 殘留的零值。
（雜訊很弱時 I、Q 偶爾同時為 0：5 GHz、增益 40 dB 約 0.2%，最長連續 2 個，屬正常。）

驗證方式（BladeRF_Monitor）：`./run.sh --lib <build-host/output>`，跑與上面相同的任務鏈，比對
「sweep 首次接收」「sweep 接收」「sweep 結束」；「串流錯誤」必須維持 0，「訊息」區不能出現
IQ 開頭全零樣本的警告（FLUSH 留在 FIFO 的零值若漏到 IQ 會被抓到）。
主系統的 IQ 在 sweep 後也會先丟棄舊樣本（`_needs_drain`），與 BladeRF_Monitor 相同。

## LO 中心每 50 MHz 一根 spike（2026-12-01 修正於 libbladeRF，尚未安裝）

現象：quick sweep 在每個 LO 中心（x25 / x75 MHz）有約 +3 dB、寬約 1 MHz 的突起，偏向正頻率一側。

原因：AD9361 是零中頻，LO 落在每段頻譜正中央；dwell 只有幾百 µs，直流偏移與 1/f 雜訊在 DC 附近留下
不對稱的突起。`sweep.c` 的 `_sweep_flatten_tiles` 會扣掉各段共同的形狀，但在 LO 前後
`lo_guard = lo_spur_bins + 8 + 1` 個 bin（預設約 ±0.6 MHz）完全不修正，突起就留了下來。
加大 `lo_spur_bins` 無效：不修正的範圍會跟著變大（實測 16 時反而出現斜坡）。

修法：LO 附近改用「未平滑」的各段中位數修正；LO 濾波器內插的 bin 也一起修正（它們是從突起內插出來的）。
LO 濾波器關閉時，原始 LO 線與其 Hann 主瓣（±2 bin）仍保持不動。只扣各段共有的形狀，真實訊號不受影響。

實測（50–6000 MHz、119 個 LO、dwell 200 µs、增益 20 dB、30 次平均）：

| | LO ±10 bin 中位數（AVG） | LO 中心 bin | 每次 sweep_run |
|---|---|---|---|
| 修正前 | +2.83 dB | +2.5 dB | 101.9 ms |
| 修正後 | **+0.03 dB** | +0.3 dB | 101.9 ms |

2625 MHz LO 旁 13–16 dB 的真實訊號修正前後差異中位數 0.0 dB；串流錯誤 0。
編好的函式庫在 `build-host/output/`，修改前的 `sweep.c`、`bladeRF2.h`、`libbladeRF.so.2` 備份在
`BladeRF2_sweep_FPGA/backup-pre-lo-flatten-20261201/`。

## 改法 1：主系統沿用 sweep plan

目標檔案：`packages/receiver/sa/bladeRF_sweep.py`（`run_band_sweep`），必要時配合
`packages/receiver/sa/bladeRF.py`（`BladeRF` 類別）。

做法（參考 `bladerf_monitor/device.py` 的 `_plan_quick` 與 `sweep`）：

```python
key = (channel, tuple(los), sample_rate, bandwidth, dwell_ns, device.quick_tune_epoch)
if device.sweep_plan_key != key:
    device.sweep_plan = handle.sweep_plan_profiles(...)
    device.sweep_plan_key = key
plan = device.sweep_plan
...
try:
    handle.sweep_run(channel, plan, result, timeout)
except _bladerf.InvalError:
    # plan 過期（有東西寫了取樣率／頻寬或重抓 quick tune）：重新規劃一次再試，再失敗就拋出
```

必須注意：
- **不同頻段要各自的 plan，但 libbladeRF 一次只保留一個**（`board_data->sweep`，新規劃會取代舊的），
  所以只有「連續拜訪同一頻段」或「只有一個頻段」時沿用才有效。多頻段輪流時，快取只能存最後一個，
  效益取決於排程。
- `quick_tune_epoch`：在 `preload_quick_tunes()`、`refresh_quick_tunes()`（會重開 handle）、
  `_reopen_and_configure()` 時遞增，或直接清掉快取的 plan。舊 handle 的 plan 不可用。
- `sweep_alloc_result(plan)` 也可以跟著 plan 一起快取。
- 驗收：每次 `sweep_run` 檢查 `result.status_flags`（去掉 `SWEEP_STATUS_SPUR_CAL_APPLIED`）與
  `result.completed_steps == plan.step_count`，沿用 plan 後異常次數應維持 0。
  BladeRF_Monitor 沿用 plan 跑了 463 個循環，沒有任何一次重新規劃。

## 改法 2：減少 sweep 任務的切換次數

每個 sweep 任務固定約 130 ms（串流啟動多出的約 72 ms + `sweep_stop` 約 33 ms + 進出 IQ 的重建串流與 drain）。
- 同一頻段一次掃多次（`band["sweeps"]`）比分多次拜訪划算。
- 多個相鄰的窄頻段，合成一次較寬的 sweep 再切開，比逐一拜訪省（每次拜訪都付固定開銷）。

估算每次平均：(首次約 165 + (N−1) × 92 + 結束約 33) / N ms（119 個 LO、dwell 50 µs）。
N=5 約 120 ms，N=20 約 101 ms，N=50 約 97 ms。

## 改法 3：quick tune 換頻與改增益後的穩定時間從 10 ms 縮到 3 ms（2026-12-01／02 實測）

主系統 `packages/receiver/sa/bladeRF.py` 的 `calc_drain_num_samples()` 一律丟棄
「16×8192 + 10 ms」，BladeRF_Monitor 原本也照做。10 ms 是一般換頻（要重新校正 VCO）的標準；
quick tune 直接套用預存的 fastlock profile。

量測方式：讀裝置時間戳後立刻 `schedule_retune(NOW)`，再用 `SC16_Q11_META` 從該時間戳開始讀，
以 50 µs 為單位與 40 ms 後的穩定狀態比較（61.44 MS/s、50 MHz、增益 40 dB、每組 12 次取中位數）。

| 項目 | 結果 |
|---|---|
| 換頻實際生效 | 呼叫後約 0.2–0.25 ms |
| 頻譜（PLL）正確 | 生效後 0.1–0.3 ms（以 2625 MHz 上的連續訊號比對） |
| 直流偏移暫態 | 只有大跳躍（2.4↔5 GHz、5230→5750 MHz）才有；0.5 ms 約 7 LSB、1 ms 約 3 LSB、**2 ms 回到量測底限**（雜訊 σ 約 9 LSB）。25–30 MHz 的小跳躍沒有暫態 |

採用 3 ms（2 ms + 1 ms 餘裕），只用在「上次擷取後唯一的變更是 quick tune 換頻」的情況；
改取樣率／頻寬／增益、一般換頻、新建串流仍用 10 ms（未量測）。
驗證：以實際程式路徑循環 9 個頻率 30 輪，擷取開頭 1 ms 與最後 5 ms 的直流差，3 ms 與 10 ms 的分布相同（中位數約 0.2 LSB）。

BladeRF_Monitor 使用者任務鏈（sweep + 9 個 IQ 步驟，quick tune）：

| | 10 ms | 3 ms |
|---|---|---|
| IQ 步驟的丟棄舊樣本 | 11.6 ms | 約 4.5 ms（sweep 後第一個 IQ 仍 11.6 ms：新串流 + 改增益） |
| IQ 步驟有效接收比例 | 約 51% | 68–71% |
| 整個循環 | 約 841 ms | **約 788 ms** |

主系統照做：在 `set_parameters()` 記下這次觸發 drain 的原因，只有 quick tune 命中、其他參數未變時
把 `calc_drain_num_samples()` 的 settle 改用 3 ms。

### 改增益（AGC）也適用（2026-12-02 實測）

主系統有 AGC，IQ 增益會持續變動。BladeRF_Monitor 原本每次改增益要 7.3 ms 設定 + 10 ms 丟棄：

| 項目 | 結果 |
|---|---|
| `set_gain_mode(Manual)` | 4.05 ms，BladeRF_Monitor 原本每次改增益都呼叫（主系統只在初始化時設一次，沒有這個問題） |
| `set_gain` | 約 2.0–2.3 ms（內含讀 LO 頻率 0.36 ms 選增益表） |
| 新增益生效 | 呼叫返回時（呼叫開始後 2.25–2.5 ms） |
| 直流暫態 | 最壞 2455 MHz 40→55 dB：生效時約 71 LSB，呼叫開始後 4.5 ms 回到量測底限，即**返回後約 2 ms**；一般 1.5 ms 內 |

改為：手動增益模式只設一次；只改增益時丟棄的穩定時間用 3 ms（`GAIN_SETTLE_MS`）。
擷取開頭直流差 3 ms 與 10 ms 分布相同（中位數 0.16 / 0.15 LSB，p95 0.87 / 0.80）；
5175 MHz 偶發的大值來自 5 GHz Wi-Fi，10 ms 時也一樣出現。

使用者任務鏈、每個 IQ 步驟都換增益（40/30/45/35/40/55/30/45/35 dB）：

| 每個改增益的 IQ 步驟 | 修改前 | 修改後 |
|---|---|---|
| 設定 RF 參數 | 7.33 ms | 約 2.3 ms |
| 丟棄舊樣本 | 11.6 ms | 約 4.5 ms |
| 步驟合計 | 約 36 ms | 約 24 ms |
| 整個循環 | — | 799 ms（不換增益約 788 ms） |

主系統照做：`set_parameters()` 只有增益或 quick tune 變更時，`calc_drain_num_samples()` 的 settle 用 3 ms。

## 不建議為了速度去動的

- 丟棄舊樣本的「16×8192」部分：換頻前收進主機緩衝的舊頻率資料，一定要讀掉。
  穩定時間則見「改法 3」，quick tune 換頻可從 10 ms 縮到 3 ms。
- sweep 的 settle（預設 400 µs）與 dwell：縮短會犧牲靈敏度或穩定度。
- sweep 後重寫增益（約 6 ms）：bladeRF2 的增益 dB 換算和頻率有關，BladeRF_Monitor 保守地重寫。
  主系統的 `enter_sweep` 之後沒有作廢增益快取，若 IQ 增益與 sweep 相同就不會重寫；是否需要重寫未驗證。

## 怎麼驗證

1. 用 BladeRF_Monitor（`./run.sh`，瀏覽器 `http://<pi>:8090/`）照上面的任務鏈跑，對照「階段耗時」表。
   主系統要先停：`sudo systemctl stop ismartwave.target`，用完按「釋放裝置」再啟動。
2. 主系統改完後，看 sweep 輸出的 `capture_sweeps_per_sec` 與 log 的 “band … sweep discarded”。
3. 若 libbladeRF log 出現 “sweep plan is stale”，表示有東西寫了取樣率／頻寬或重抓 quick tune。
