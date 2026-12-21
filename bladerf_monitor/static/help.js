"use strict";
// 參數與數字的說明彈窗。滑鼠停留、鍵盤 Tab 移到欄位，或觸控長按時顯示。
// 節點用 data-help 指到 HELP 的鍵；鍵是「類別/名稱」，名稱多半就是畫面上的標籤。
// 先於 app.js 載入，這個檔只定義內容與彈窗，不碰其他狀態。

/** 一則說明：標題、內文、[小標, 內容]… */
const h = (title, text, ...rows) => ({ title, text, rows });

const HELP = {
  // ── 設定欄位 ──────────────────────────────────────────
  "field/mode": h("Sweep 方式", "三種方式都是讓 LO 一步一步換頻、由 FPGA 做 FFT，差別在由誰規劃與控制。",
    ["iWaveRx", "與主系統相同的呼叫，兩支天線同時掃，每掃完一次就停止 sweep。和 IQ、解碼交替時最合適。"],
    ["sweep_plan", "直接呼叫 libbladeRF，只掃選的天線，整個步驟跑完才停止，並提供串流錯誤統計。"],
    ["quick tune", "舊版 libbladeRF 的 75、125…5975 MHz 固定格點；新版已移除，所以可能不在選單內。"]),
  "field/tune": h("擷取方式", "決定換頻的方法、樣本格式，以及同時收幾支天線。",
    ["iWaveRx", "與主系統相同的呼叫：76.8 或 61.44 MS/s，可只收 RX1、只收 RX2，或兩支同一時刻取樣。只收一支時用 16 位元（12 位元 ADC），兩支時用 8 位元。第一次用某個頻率要完整調頻，之後沿用。"],
    ["一般換頻", "單天線、16 位元格式（12 位元 ADC）。每次換頻約 110 ms。"],
    ["quick tune 換頻", "單天線、16 位元格式。先預載各頻率的設定，之後每次換頻約 0.3 ms。"]),
  "field/start_mhz": h("起始頻率", "掃描範圍的下限。",
    ["範圍", "iWaveRx：70–6000 MHz；sweep_plan 與 quick tune：50–6000 MHz。必須小於終止頻率。"],
    ["注意", "sweep_plan 從 70 MHz 以下起掃時，每步可用頻寬要夠大；不夠時表單下方會提示。"]),
  "field/stop_mhz": h("終止頻率", "掃描範圍的上限，最高 6000 MHz。", ["影響", "範圍越大，步數越多，每次 sweep 越久；第一次規劃也越久（全頻段約 2.6–3 秒）。"]),
  "field/gain_db": h("增益", "接收機的手動增益（關閉自動增益）。",
    ["範圍", "iWaveRx：0–60 dB（RX1、RX2 相同）；其他方式：−15–60 dB。實際上限會隨頻率不同。"],
    ["太低", "弱訊號被雜訊淹沒。"],
    ["太高", "訊號削波，頻譜出現假訊號、整片底噪升高。"],
    ["怎麼調", "看 IQ 頁的「削波」：明顯大於 0% 就降低增益。"]),
  "field/dwell_us": h("dwell（停留時間）", "每個 LO 位置收多久來做 FFT。AVG 是這段時間的平均，MAX 是這段時間的最大值。",
    ["範圍", "17–10000 µs，預設 100 µs。"],
    ["換算", "1024 點 FFT 在 61.44 MS/s 下每次約 16.7 µs，100 µs 約可做 6 次。"],
    ["調長", "AVG 更平滑，也更容易抓到間歇的訊號，但 sweep 變慢。"],
    ["上限", "FPGA 最多累積 255 次 FFT：1024 點影像約 4.25 ms、256 點影像約 1.06 ms，設更長也不會多收。"]),
  "field/usable_bw_mhz": h("每步可用頻寬", "每個 LO 位置收進來的 61.44 MHz 頻譜中，實際採用中間多寬；也就是 LO 每一步移動的距離。",
    ["範圍", "5–56 MHz。iWaveRx 預設 44.8，sweep_plan 預設 40。"],
    ["調大", "步數少、掃得快，但會用到濾波器邊緣，邊緣的功率可能偏低。"],
    ["調小", "頻譜較平坦，但步數變多、掃得慢。"],
    ["注意", "改變這個值需要重新規劃 sweep。"]),
  "field/channel": h("RX 通道", "使用哪一個接收埠（RX1 或 RX2），請選有接天線的那一個。",
    ["iWaveRx 的 Sweep", "兩支天線一定同時掃，這裡只決定畫面顯示哪一支。"],
    ["其他方式", "只接收選的這一支。"]),
  "field/iq_antenna": h("天線", "iWaveRx IQ 要收哪幾支天線。預設 RX1 + RX2，兩支在同一時刻取樣。",
    ["只收一支", "只有那一支經 USB 傳送，自動改用 16 位元（ADC 的 12 位元全保留），USB 資料量與兩支 8 位元相同（76.8 MS/s 時 307.2 MB/s）；15.36 ms 一筆連續擷取時約 17 ms，兩支約 23 ms。"],
    ["兩支同時", "自動用 8 位元（捨去 ADC 最低 4 位元）：兩支都用 16 位元，在 61.44 MS/s 就要 491.5 MB/s，超過 USB 介面的 400 MB/s。"],
    ["換天線", "相鄰兩筆的天線不同時要重新啟動串流，那一筆多約 8 ms。"],
    ["限制", "需要有這個選項的 iWaveRx libbladeRF；舊版只能選 RX1 + RX2，只收一支時也是 8 位元。"]),
  "field/count": h("Sweep 次數", "總共掃幾次後自動停止。0 表示一直掃到按下停止。",
    ["0 的做法", "每 10 次 sweep 算一個循環，不斷重複。"]),
  "field/sweeps": h("掃描次數", "每次輪到這個步驟時，連續掃幾次。",
    ["範圍", "1–10000。"], ["影響", "第一次含啟動的時間，次數多一些，平均速度會更接近穩態。"]),
  "field/freqs_mhz": h("中心頻率", "要擷取的頻率，可用逗號分隔多個，會依序輪流擷取。",
    ["範圍", "70–6000 MHz，最多 32 個。"],
    ["涵蓋範圍", "中心頻率 ± 取樣率的一半；例如 76.8 MS/s 涵蓋中心 ±38.4 MHz，類比頻寬約 56 MHz，靠邊緣會衰減。"],
    ["STFT", "固定涵蓋中心 ±24.96 MHz。"]),
  "field/sample_rate_msps": h("取樣率", "每秒取幾百萬個複數樣本，決定一次能看到多寬的頻譜。",
    ["範圍", "0.521–61.44 MS/s。"],
    ["影響", "越高看得越寬，USB 資料量也越大：每個樣本 4 位元組，61.44 MS/s 約 246 MB/s。"]),
  "field/iq_rate": h("取樣率", "iWaveRx IQ 每秒取幾百萬個複數樣本，只有兩種。",
    ["76.8", "預設，涵蓋中心 ±38.4 MHz。與解碼的取樣率相同，和解碼交替時選這個。"],
    ["61.44", "涵蓋中心 ±30.72 MHz，背景雜訊較低。與 STFT、sweep 的取樣率相同，和它們交替時不用切換取樣率。"],
    ["換取樣率", "在兩種取樣率之間切換一次約多 0.1 秒。"],
    ["限制", "需要有這個選項的 iWaveRx libbladeRF；舊版只有 76.8。"]),
  "field/bandwidth_mhz": h("頻寬", "接收機類比濾波器的頻寬，擋掉範圍外的訊號。",
    ["範圍", "0.2–56 MHz。"],
    ["怎麼設", "一般不要大於取樣率，否則範圍外的訊號會折疊進來。"],
    ["iWaveRx", "頻寬可以和解碼步驟不同。每種頻寬第一次校正約 65 ms（任務開始前先做完），之後每次切換約 1 ms。"]),
  "field/decode_bandwidth": h("解碼頻寬", "解碼時類比濾波器的頻寬，以頻段中心為準。和 IQ 步驟各自設定，切換約 1 ms。",
    ["範圍", "0.2–56 MHz，預設 56。"],
    ["只收中心頻道", "例如 2.4 GHz 只收 ch 6，設 18–20 MHz 可擋掉其他頻道的強訊號。"],
    ["多個頻道或收 DJI", "用 56 MHz。ch 1、ch 11 離中心 25 MHz，調窄就收不到。"]),
  "field/duration_ms": h("擷取長度", "每次擷取連續收多久。",
    ["範圍", "0.2–200 ms，預設 15 ms。"],
    ["影響", "越長越容易抓到間歇的訊號，但資料量與每次耗時也等比例增加；時頻圖的縱軸就是這段時間。"]),
  "field/stft_tune": h("接收模式", "決定換頻的方法，以及串流要不要一直開著。三種收到的時頻圖格式相同，都需要時頻圖版的影像與 libbladeRF。",
    ["iWaveRx", "與主系統相同的呼叫。換頻也用 quick tune，串流一直開著（舊版 libbladeRF 每次擷取都重開）；增益 0–60 dB。和 iWaveRx 的 IQ 交替時最合適。"],
    ["quick tune 換頻", "串流一直開著，先預載各頻率的設定，之後每次換頻約 0.3 ms，再等 3 ms 穩定。增益 −15–60 dB。"],
    ["一般換頻", "串流一直開著，每次換頻都完整調頻，約 110 ms，再等 10 ms 穩定。用來和另外兩種比較。增益 −15–60 dB。"],
    ["換天線", "quick tune 與一般換頻要借 iWaveRx 選天線，改用另一支時要重新接手並預載；任務串裡輪流用兩支天線請選 iWaveRx。"]),
  "field/stft_antenna": h("天線", "STFT 要用哪一支天線。FPGA 一次只算一支。", ["換天線", "不用重新載入影像，下一次擷取就生效。"]),
  "field/stft_bandwidth": h("頻寬", "接收機類比濾波器的頻寬。STFT 送出的範圍固定是中心 ±24.96 MHz。",
    ["範圍", "0.2–56 MHz，預設 56。"], ["調窄", "可擋掉旁邊的強訊號，但時頻圖兩側也會跟著變暗。"],
    ["耗時", "iWaveRx 且不是 56 MHz 時，有些 libbladeRF 版本每次擷取要設定再還原濾波器，多約 80 ms；另外兩種接收模式只在改變時設定一次。"]),
  "field/stft_duration": h("擷取長度", "每次連續收多久，會換算成整數個 frame（每個 4.36 µs）。",
    ["範圍", "0.2–200 ms，預設 15.33 ms（3,514 個 frame）。"], ["影響", "越長越容易抓到間歇的訊號，每次耗時也等比例增加。"]),
  "field/repeats": h("重複次數", "所有中心頻率輪完一遍算一次，這裡設定每個循環要輪幾遍。", ["範圍", "1–1000。"]),
  "field/loops": h("循環次數", "整組設定跑幾遍後自動停止。0 表示一直跑到按下停止。"),
  "field/wait_ms": h("等待時間", "什麼都不做、只是等待，用來模擬主系統在兩個任務之間的空檔。", ["範圍", "1–60000 ms。"],
    ["統計", "等待時間會算進循環耗時。"]),

  "field/band": h("頻段", "選一組解碼設定。FPGA 固定聽「中心頻率加上固定偏移」的幾個頻道，所以能選的 Wi-Fi 與 DJI 頻道由頻段決定。",
    ["2.4 GHz", "中心 2437 MHz，Wi-Fi 頻道 1–11，DSSS 與 OFDM 都有。"],
    ["DJI 上移", "Wi-Fi 相同，DJI 通道改成 2429.5、2444.5、2459.5 MHz。"],
    ["5.8 GHz", "中心 5765（頻道 149、153、157）或 5786.5 MHz（頻道 153、157、161），只有 OFDM。"],
    ["雙天線", "xA9 影像專用，兩支天線各有一組偵測器，需要 5 V DC 供電。"]),
  "field/wifi_channels": h("Wi-Fi 頻道", "同時要聽的頻道，每個頻道用掉 FPGA 內一組 Wi-Fi 接收器。",
    ["數量上限", "看 FPGA 影像與 libbladeRF。xA4 的影像：v1.0 一個，v1.1 與 v1.2 兩個，v1.3 三個。選滿後其他頻道會變灰，要先取消一個。"],
    ["怎麼選", "OpenDroneID 的基準頻道是 6 與 149，但實機會跟著自己的 Wi-Fi 設定走。"],
    ["影響", "頻道越多，主機要解的 OFDM 視窗越多，解碼負載越高。"]),
  "field/dsss": h("DSSS", "接收 802.11b 的 1 Mbit/s 訊號，從前導到 FCS 檢查都在 FPGA 內完成，幾乎不增加主機負載。",
    ["用途", "OpenDroneID 的 Wi-Fi beacon 與 NAN。"],
    ["限制", "只有 2.4 GHz 有；5.8 GHz 頻段時這一項不能勾。"]),
  "field/ofdm": h("OFDM", "接收 802.11a/g 的 OFDM 訊號。FPGA 偵測前導並送出 600 µs 的 IQ 視窗，再由主機解碼。",
    ["限制", "只解 6 Mbit/s 的管理 frame（例如 beacon），一般上網流量不會解出內容。"],
    ["影響", "這是解碼時主機 CPU 的主要負擔。"]),
  "field/dji": h("同時收 DJI", "同時開啟 3 個 DJI DroneID 通道（雙天線頻段為 4 個），解出的封包列在「解出的 frame」。",
    ["影響", "增加 USB 資料量與主機解碼負載。只想量 Wi-Fi 時請關閉。"]),
  "field/antenna": h("天線", "解碼用哪一支天線。xA4 一次只能聽一支；xA9 的雙天線頻段可以選 RX1 + RX2。",
    ["注意", "選到沒接天線的埠時，通常只剩很近的訊號收得到。"]),
  "field/decode_gain": h("解碼增益", "解碼時 RX1 與 RX2 的手動增益。",
    ["範圍", "0–60 dB。切換頻段時會帶入預設值：2.4 GHz 為 30、5.8 GHz 為 35。"],
    ["太低", "找到的前導變少，遠處的訊號收不到。"],
    ["太高", "近距離訊號飽和而解不出來；實測很近的 OFDM 發射源要降到約 15 dB 才正常。"]),
  "field/dwell_ms": h("停留時間", "每次解碼連續聽多久。聽完後要等主機把剩下的視窗解完，才進行下一次。",
    ["範圍", "1–10000 ms，預設 500 ms。"],
    ["太短", "beacon 通常約 100 ms 才發一次，低於 100 ms 很容易漏掉；調頻與收尾佔的比例也變高。"],
    ["太長", "畫面更新變慢；每頻道的 FPGA 計數也可能超過上限而回繞（會標示 ≥）。"]),
  "field/dwells": h("停留次數", "總共停留幾次後自動停止。0 表示一直跑到按下停止。"),
  "field/decode_repeats": h("重複次數", "每次輪到這個步驟時，連續停留幾次。", ["範圍", "1–10000。"]),

  // ── 任務串 ────────────────────────────────────────────
  "chain/loops": h("循環次數", "整個任務串從頭到尾跑幾遍。0 表示一直跑到按下停止。", ["範圍", "0–1,000,000。"]),
  "chain/continue": h("錯誤時繼續", "某個步驟失敗時的處理方式。",
    ["不勾選", "立刻停止整個任務串，並顯示錯誤。"],
    ["勾選", "記錄錯誤、等 0.5 秒後繼續下一個步驟；連續失敗 5 次仍會停止。"]),
  "chain/bulk": h("方式（套用到全部）", "一次把所有 Sweep、IQ 與 STFT 步驟改成同一種方式，解碼與等待步驟不受影響。",
    ["建議", "同一個任務串只用一種方式。混用時每次切換都要重新接手接收機並重新規劃，量到的時間會包含這些開銷。"]),
  "chain/presets": h("已儲存的任務串", "存在執行 Monitor 的主機上（data/presets.json），換瀏覽器也看得到。",
    ["載入", "取代目前編輯中的任務串。"], ["刪除", "只刪除選取的儲存項目，會先詢問。"]),
  "chain/enabled": h("啟用這個步驟", "取消勾選時執行會跳過它，但設定會保留，方便比較有無這一步的差別。"),
  "chain/progress": h("執行進度", "目前在第幾個循環、第幾個步驟。「啟動準備」是第一個循環之前的一次性工作。"),

  // ── 上方狀態列與主機 ──────────────────────────────────
  "sys/cpu": h("主機 CPU", "執行 Monitor 這台主機的整體 CPU 使用率，100% 表示所有核心都滿載，每 2 秒更新。",
    ["和行程 CPU 不同", "WiFi 頁的「行程 CPU」只算 Monitor 自己，而且 100% 是一個核心。"]),
  "sys/temp": h("主機溫度", "主機的第一個溫度感測器（thermal_zone0），在 Raspberry Pi 上就是 CPU 溫度。讀不到時顯示「-」。"),
  "sys/mem": h("記憶體", "主機已使用的記憶體比例（總量扣掉可用量）。"),
  "sys/load": h("負載", "Linux 最近 1 分鐘的平均負載，大約是同時在跑或等待的工作數。長時間高於 CPU 核心數，表示主機忙不過來。"),
  "sys/rfic": h("RFIC 溫度", "bladeRF 上射頻晶片 AD9361 的內部溫度。", ["怎麼看", "啟動後會慢慢上升到穩定；溫度變化大時，頻率與增益可能些微漂移。"]),
  "sys/conn": h("連線狀態", "瀏覽器與 Monitor 伺服器之間的連線，不是 USB 連線。顯示「連線中斷」時，請檢查 Monitor 是否還在執行。"),
  "sys/release": h("釋放裝置", "停止任務並關閉 bladeRF。一片 bladeRF 同一時間只能給一個程式使用，主系統要用之前必須先釋放。"),
  "sys/log": h("訊息", "任務開始、結束、錯誤與警告，最多顯示最近 50 筆，新的在上。橘色是警告，紅色是錯誤。"),

  "kv/狀態": h("狀態", "裝置目前在閒置、執行任務，或因錯誤而停止。"),
  "kv/型號": h("型號", "libbladeRF 回報的板子型號；bladerf2 就是 bladeRF 2.0 micro。"),
  "kv/序號": h("序號", "每片 bladeRF 唯一的識別碼，有多片時用來分辨。"),
  "kv/USB": h("USB", "連線速度與所在的匯流排位置。",
    ["Super", "USB 3，雙天線 76.8 MS/s 的 IQ 約需 307 MB/s，必須用這個速度。"],
    ["High", "USB 2（480 Mbit/s），高取樣率會掉樣本；請改用 USB 3 的線與插孔。"]),
  "kv/FPGA 容量": h("FPGA 容量", "FPGA 的邏輯容量（千個邏輯單元）。49 KLE 是 xA4，301 KLE 是 xA9，兩者使用的影像不同。"),
  "kv/Flash": h("Flash", "板上 SPI flash 的容量，存放 FX3 韌體，也可以存放開機自動載入的 FPGA 影像。Monitor 只讀取資訊，不會寫入。"),
  "kv/通道": h("通道", "裝置的接收與傳送通道數。iWaveRx 影像已移除 TX 電路，所以不能發射。"),
  "kv/iWaveRx": h("iWaveRx", "能不能使用 iWaveRx 介面，以及有哪些功能。libbladeRF 與 FPGA 影像都要支援才會顯示「可用」。",
    ["兩種版本", "v1.0.3 是時頻圖版（IQ、STFT），其他版本有 IQ、Sweep、解碼。影像與 libbladeRF 要用同一種。"]),
  "kv/同時解 Wi-Fi 頻道": h("同時解 Wi-Fi 頻道", "一次最多能選幾個 Wi-Fi 頻道，取影像與 libbladeRF 兩者較小的值。",
    ["libbladeRF 較小時", "系統安裝的可能是舊版；在總覽的「改用其他 libbladeRF」選支援較多頻道的版本即可提高。"]),
  "kv/Sweep FFT": h("Sweep FFT", "FPGA 做 sweep 的 FFT 點數，決定頻譜的解析度。1024 點時每點 60 kHz，256 點（只有 v1.1.0 影像）時每點 240 kHz。"),
  "kv/STFT": h("STFT", "FPGA 直接算好的時頻圖規格：格數、每格寬度與相鄰 frame 的時間間隔。只有時頻圖版（v1.0.3）有。"),
  "kv/RFIC 溫度": null,
  "kv/供電": h("供電", "板子目前的耗電與電源來源，每 2 秒量一次。",
    ["注意", "xA9 影像全開約 5 W，超過 USB 3 的 4.5 W，必須接 5 V DC，否則可能從 USB 斷線。"]),
  "kv/FX3 韌體": h("FX3 韌體", "板上 USB 控制器的韌體版本。"),
  "kv/FPGA": h("FPGA 版本", "FPGA 回報的基礎版本號。不同的 iWaveRx 影像可能回報相同的號碼，要分辨請看「iWaveRx 影像」。"),
  "kv/iWaveRx 影像": h("iWaveRx 影像", "由 FPGA 的能力位元（支援幾個 Wi-Fi 頻道、FFT 點數等）推斷目前載入的影像版本。",
    ["不只一個或未知", "能力位元相同的版本分不出來；不在已知清單內的影像顯示未知。"]),
  "kv/FPGA 載入來源": h("FPGA 載入來源", "目前的 FPGA 影像從哪裡來。",
    ["SPI flash", "開機時自動載入，重新上電後還在。"], ["USB host (RAM)", "由電腦載入，斷電後就消失。"]),
  "kv/libbladeRF": h("libbladeRF", "實際載入的 libbladeRF 版本。"),
  "kv/libbladeRF 檔案": h("libbladeRF 檔案", "實際載入的函式庫路徑。版本字串相同時，看路徑才分得出用的是系統安裝版還是自編版。"),
  "lib/select": h("改用其他 libbladeRF", "選擇 Monitor 要載入哪一份 libbladeRF，Python binding 會一起換成同一版。只影響這個 Monitor，不會更動系統安裝的檔案、主系統或板子上的影像。",
    ["切換時", "先在另一個程序試載，可用才切換；Monitor 會重新啟動幾秒，並重新連接原本的裝置。"],
    ["不能切換", "任務或解碼速度測試執行中要先停止。"],
    ["下次啟動", "會沿用這次的選擇；用 ./run.sh --lib 啟動時以指定的為準。選的那份不能用時，改用系統安裝的。"],
    ["清單來源", "系統安裝的、--lib 指定過的、用 tools/build_libraries.sh 建置的各發行版本，以及 BladeRF_Monitor 旁邊各專案建置好的版本與 release 套件。"]),
  "kv/Python binding": h("Python binding", "bladerf Python 套件的版本，Monitor 透過它呼叫 libbladeRF。"),
  "kv/numpy": h("numpy", "數值運算套件的版本，用來算 IQ 時頻圖。"),
  "kv/Python": h("Python", "執行 Monitor 的 Python 版本。"),
  "kv/BladeRF Monitor": h("BladeRF Monitor", "這個網頁程式本身的版本。"),
  "kv/機型": h("機型", "主機的硬體型號；只有 Raspberry Pi 這類裝置會提供，一般電腦顯示「—」。"),
  "kv/OS": h("OS", "主機的作業系統版本。"),
  "kv/Kernel": h("Kernel", "Linux 核心版本。"),
  "kv/架構": h("架構", "主機的 CPU 架構，例如 x86_64 或 aarch64。"),
  "kv/CPU 核心": h("CPU 核心", "主機的邏輯核心數。OFDM 解碼只用一個執行緒，核心多不會讓單一裝置的解碼變快。"),
  "kv/主機名稱": h("主機名稱", "執行 Monitor 的電腦名稱。"),
  "kv/查詢時間": h("查詢時間", "這份主機資訊的取得時間（主機時鐘）。"),
  "kv/中心頻率": h("中心頻率", "接收機 LO 目前的頻率。RX1 與 RX2 共用同一個 LO，所以兩者相同；sweep 之後會停在最後一步。"),
  "kv/取樣率／頻寬": h("取樣率／頻寬", "目前實際的取樣率，與類比濾波器的頻寬。", ["iWaveRx", "解碼用 76.8 MS/s，sweep 與 STFT 用 61.44 MS/s，IQ 用步驟選的那一種。"]),
  "kv/增益": h("目前增益", "接收機目前的增益，從裝置讀回，可能與設定值有小幅差異。"),
  "kv#range-info/頻率": h("可接收頻率", "裝置回報的 RX 頻率範圍。"),
  "kv#range-info/取樣率": h("取樣率範圍", "一般模式的取樣率範圍。iWaveRx 另外使用超取樣模式，所以能到 76.8 MS/s。"),
  "kv#range-info/頻寬": h("頻寬範圍", "類比濾波器可以設定的頻寬範圍。"),
  "kv#range-info/增益": h("增益範圍", "裝置回報的整體增益範圍；實際可用的上下限會隨頻率不同。"),
  "kv#cal-info/狀態": h("Spur 校正", "Spur 是硬體自己產生的固定假訊號。校正資料存在 flash，sweep 時會自動扣除。這裡只讀取，不會寫入。"),
  "kv#cal-info/校正時間": h("校正時間", "這份校正資料的產生時間。影像的 FFT 點數改變後需要重做校正。"),
  "kv#cal-info/通道": h("校正的通道", "校正資料涵蓋哪些 RX 通道。"),
  "kv#cal-info/取樣率": h("校正的取樣率", "校正時使用的取樣率；只有相同條件的 sweep 才適用。"),
  "kv#cal-info/增益": h("校正的增益", "校正時量測的增益點。"),
  "kv#cal-info/線數": h("線數", "校正資料記錄了幾條 spur。"),

  // ── FPGA 資源 ─────────────────────────────────────────
  "fpga/image": h("影像", "要顯示哪個 FPGA 影像的用量。「自動」依裝置回報的能力位元辨識；手動指定只改變顯示，不會載入影像。"),
  "fpga/alm": h("ALM", "Adaptive Logic Module，FPGA 的基本邏輯單元，所有運算與控制電路都由它組成。",
    ["怎麼看", "超過約 90% 時，編譯時的佈線與時序會明顯變難，再加功能的空間有限。"],
    ["來源", "影像編譯時就固定，不會隨任務改變。"]),
  "fpga/m10k": h("M10K", "FPGA 內建的記憶體區塊，每塊 10 Kbit，用來做 FIFO、歷史緩衝與查表。",
    ["怎麼看", "v1.3.0 與 v1.4.0 在 xA4 上只剩 9 個，是最先用完的資源。"]),
  "fpga/dsp": h("DSP", "FPGA 內建的硬體乘法器，用在降頻、濾波、FFT 與相關運算。"),
  "fpga/base": h("共用系統", "USB 介面、Nios 處理器、AD9361 介面與時戳，不論執行什麼任務都需要。"),
  "fpga/stream": h("RX 串流 FIFO", "取樣資料送往 USB 之前的緩衝，用來吸收 USB 傳輸的停頓，用掉不少 M10K。"),
  "fpga/sweep": h("FFT sweep", "在 FPGA 內做 FFT，並累積平均值與最大值，只有 Sweep 會用到。"),
  "fpga/stft": h("STFT 時頻圖", "在 FPGA 內乘窗、做 512 點 FFT、轉成對數功率並封裝，只有 STFT 步驟會用到。"),
  "fpga/dji": h("DJI 偵測", "DJI DroneID 的降頻、相關偵測與歷史緩衝，每個通道各一組。"),
  "fpga/wifi": h("Wi-Fi 解碼", "每個 Wi-Fi 頻道各一組：降頻、DSSS 解碼，以及 OFDM 前導偵測與視窗擷取。"),
  "fpga/decode": h("解碼共用", "所有解碼器共用的頻率換算、仲裁與輸出電路。"),
  "fpga/state": h("目前任務", "目前執行中的任務會不會用到這個區塊。", ["注意", "待命的區塊一樣占用資源，用量不會因此減少。"]),

  // ── Sweep 的數字與圖 ──────────────────────────────────
  "tile/平均 sweep 速度": h("平均 sweep 速度", "每秒完成幾次 sweep，包含首次接收、規劃、結束等所有開銷。", ["計算", "sweep 次數 ÷ 步驟的實際總耗時。"],
    ["用途", "代表實際執行任務時能達到的速度。"]),
  "tile/穩態掃描速率": h("穩態掃描速率", "連續掃描時的速度，不含首次接收、規劃與結束。", ["用途", "看硬體掃描本身有多快。和平均速度差很多，表示開銷佔了大部分時間。"]),
  "tile/掃描速度": h("掃描速度", "每秒掃過多少頻寬，含所有開銷。", ["用途", "不同頻率範圍的 sweep 要比較快慢時，看這個比看次數公平。"]),
  "tile/每次 sweep (穩態)": h("每次 sweep（穩態）", "連續掃描時平均每次的時間，是穩態掃描速率的倒數。"),
  "tile/累計 sweeps": h("累計 sweeps", "這次任務（或上次重置統計之後）完成的 sweep 次數。"),
  "tile/異常 sweep": h("異常 sweep", "資料不完整的 sweep 次數，正常應為 0。",
    ["原因", "缺少步進、PLL 未鎖定、frame 損毀或 FFT 溢位；詳細原因會寫在任務串頁的「訊息」。"],
    ["不計入", "步進延遲、dwell 重新開始只是時序提示，頻譜仍可使用。"]),
  "tile/串流錯誤": h("串流錯誤", "libbladeRF 回報的 sweep 串流錯誤總和，正常應為 0。包含 frame 損毀、重新同步、缺少或重複的步進、FFT 溢位與逾時。",
    ["iWaveRx", "沒有這一項，改看「異常 sweep」。"]),
  "sweep/step": h("顯示哪個步驟", "任務串有多個 Sweep 步驟時，選擇要看哪一個。「自動跟隨」顯示最新完成的。"),
  "sweep/avg": h("AVG", "每個頻率在 dwell 期間的平均功率，適合看持續的訊號與底噪。瀑布圖畫的也是 AVG。"),
  "sweep/max": h("MAX", "每個頻率在 dwell 期間的最大功率，適合抓短暫的訊號，例如跳頻或 Wi-Fi 封包。"),
  "sweep/hold": h("Max hold", "開始以來每個頻率出現過的最大值，只升不降。適合找很少出現的訊號。", ["重新開始", "按「清除 hold」，或重新啟動任務。"]),
  "sweep/clear": h("清除 hold", "讓 Max hold 從目前這一次的 MAX 重新累積，不影響其他統計。"),
  "sweep/zoom": h("全範圍", "取消放大，顯示整個掃描範圍。雙擊頻譜也有相同效果。"),
  "sweep/peaks": h("峰值", "MAX 曲線上最強的 5 個頻率，彼此至少相隔顯示範圍的 2%，避免同一個訊號重複列出。",
    ["單位", "dBFS，0 是接收機的滿刻度，不是天線端的絕對功率（dBm）。"]),

  // ── IQ 的數字與圖 ─────────────────────────────────────
  "tile/IQ 有效速率": h("IQ 有效速率", "平均每秒實際收到多少樣本，含換頻等所有開銷。", ["計算", "樣本數 ÷ 步驟實際耗時；樣本數以單支天線計。"],
    ["怎麼看", "越接近取樣率，表示浪費在換頻與等待的時間越少。"]),
  "tile/USB 資料量": h("USB 資料量", "平均每秒從 bladeRF 收進的 IQ 資料，含所有開銷的時間。"),
  "tile/有效接收比例": h("有效接收比例", "步驟時間中，真正在收訊號的比例。", ["計算", "樣本涵蓋的時間 ÷ 步驟實際耗時。"],
    ["怎麼提高", "拉長每次擷取，或減少中心頻率數量，換頻的開銷就會被攤薄。"]),
  "tile/累計資料": h("累計資料", "這次任務收到的 IQ 資料總量。資料只用來算時頻圖，不會存檔。"),
  "tile/掉樣本": h("掉樣本", "FPGA 在擷取期間丟失取樣點的次數，正常應為 0。只有 iWaveRx 會回報。",
    ["原因", "USB 速度不足，或主機太忙來不及讀取。"]),
  "tile/STFT 擷取速度": h("STFT 擷取速度", "平均每秒完成幾次擷取，含換頻等所有開銷。每次的長度由「擷取長度」決定。"),
  "tile/STFT frame 速率": h("STFT frame 速率", "平均每秒收到幾個 frame，含所有開銷。連續不停時是每秒 229.3 千個。"),
  "tile/STFT 有效接收比例": h("STFT 有效接收比例", "步驟時間中，時頻圖涵蓋的比例。", ["怎麼提高", "拉長每次擷取，換頻與啟動的開銷就會被攤薄。"]),
  "tile/STFT 資料量": h("STFT 資料量", "平均每秒收到的時頻圖資料，每個 frame 832 位元組，不含傳輸用的標頭。"),
  "tile/STFT 累計擷取": h("STFT 累計擷取", "這次任務完成幾次擷取，包含資料遺失的。"),
  "tile/STFT 遺失": h("STFT 遺失", "途中有 frame 遺失而整筆不採用的次數，正常應為 0。", ["原因", "USB 速度不足，或主機太忙來不及讀取。"]),
  "tile/STFT 擷取平均": h("STFT 擷取平均", "平均每次擷取的時間。iWaveRx 含換頻、啟動串流與結束，所以比設定的擷取長度多；另外兩種接收模式把這些分開計時。"),
  "tile/換頻平均": h("換頻平均", "平均每次換頻的時間。iWaveRx 的換頻算在擷取時間內，所以不會單獨顯示。"),
  "tile/丟棄舊樣本平均": h("丟棄舊樣本平均", "改變設定後，緩衝區裡還留著舊設定的樣本，要先丟掉並等硬體穩定。這是平均每次花的時間。"),
  "tile/IQ 擷取平均": h("IQ 擷取平均", "平均每次擷取的時間。iWaveRx 包含換頻與穩定時間，所以會比設定的擷取長度多一些。"),
  "iq/plot": h("IQ 時頻圖", "每個中心頻率顯示最近一次擷取。橫軸是頻率、縱軸是時間（由上往下），顏色是功率；上方藍線是整段的平均頻譜。",
    ["處理方式", "1024 點 FFT，縮圖時每格取最大值，短脈衝不會消失。"], ["中央的直線", "正中央的細直線通常是接收機本身的直流偏移，不是訊號。"],
    ["更新", "運算在背景進行，忙不過來時會跳過畫面，不影響擷取速度。"]),
  "stft/plot": h("STFT 時頻圖", "FPGA 算好的時頻圖，每個中心頻率顯示最近一次擷取。橫軸是頻率、縱軸是時間（由上往下），顏色是功率；上方藍線是整段的平均頻譜。",
    ["處理方式", "384 點 Kaiser 窗、每 268 個取樣算一次，每格 120 kHz。縮圖時同一格取最大值，短脈衝不會消失。"],
    ["刻度", "已換算成和 IQ 時頻圖相同：滿刻度的單音是 0 dBFS。兩者的窗與格寬不同，雜訊底會差一些。"],
    ["中央的直線", "正中央的細直線通常是接收機本身的直流偏移，不是訊號。"]),
  "iq/meta": h("RMS、峰值、削波", "這次擷取的訊號強度，單位 dBFS，0 是滿刻度。",
    ["RMS", "整段的平均功率。"], ["峰值", "最大的單一取樣值。接近 0 表示快要飽和。"],
    ["最強一格", "STFT 沒有取樣值，改顯示時頻圖中最強的一格；RMS 只含送出的 ±24.96 MHz。"],
    ["削波", "超過滿刻度約 93% 的取樣比例。大於 0.1% 時標示 ▲，建議降低增益。"]),
  "iq/scale": h("色階", "顏色對應的功率範圍，可在「顯示設定」調整上下限與配色。"),

  // ── 解碼的數字 ────────────────────────────────────────
  "tile/OFDM 視窗": h("OFDM 視窗", "FPGA 偵測到 OFDM 訊號後，每次送給主機一段 600 µs 的 IQ，稱為一個視窗。這裡是停留期間平均每秒收到幾個。",
    ["怎麼看", "代表環境中 Wi-Fi 的忙碌程度，不等於解出的 frame 數。"]),
  "tile/主機解碼": h("主機解碼", "每秒真正進入解碼的視窗數，已扣掉太短、缺塊與丟棄的視窗。"),
  "tile/OFDM FCS 正確": h("OFDM FCS 正確", "完整解出且檢查碼正確的 OFDM frame 數。只計 6 Mbit/s 的管理 frame。",
    ["一直是 0", "不一定是異常：附近的基地台可能用其他速率送 beacon。請看「OFDM 視窗的去向」卡在哪一步。"]),
  "tile/DSSS 找到 SFD": h("DSSS 找到 SFD", "FPGA 每秒找到幾次 DSSS 前導的結尾標記（SFD），代表偵測到 802.11b 長前導的訊號。",
    ["和 FCS 正確差很多", "訊號太弱、互相碰撞，或 frame 不是 1 Mbit/s。"]),
  "tile/DSSS FCS 正確": h("DSSS FCS 正確", "FPGA 解到檢查碼（FCS）正確的 DSSS frame。", ["注意", "只有帶 OpenDroneID 的 frame 會送到主機並列在表格，其餘只計數。"]),
  "tile/OpenDroneID": h("OpenDroneID", "收到的無人機遠端識別（Remote ID）訊息數，DSSS 與 OFDM 合計。內容列在「目標」檢視。"),
  "tile/DJI 封包數": h("DJI 封包數", "主機從 FPGA 收到的 DJI DroneID 視窗數。FPGA 以 CP 相關與 ZC 序列確認一個 burst 後，就把它的 IQ 送給主機，不保證解得出內容。",
    ["沒有顯示", "步驟沒有開「同時收 DJI」。"],
    ["未知", "歷史紀錄存檔時還沒有這個數字，不代表是 0。"]),
  "tile/DJI 解出數": h("DJI 解出數", "主機解碼後兩個 CRC 都正確的 DJI DroneID 數。內容列在「目標」檢視。"),
  "tile/DJI 解出比例": h("DJI 解出比例", "收到的 DJI 封包中，成功解出的比例。沒有收到封包時顯示「—」。", ["計算", "DJI 解出數 ÷ DJI 封包數；分母包含缺塊與主機丟棄的封包。"],
    ["比例偏低", "訊號太弱、飽和或互相干擾，可以調整增益、天線或距離；也要看「DJI 主機丟棄」是不是 0。"]),
  "tile/DJI 主機丟棄": h("DJI 主機丟棄", "資料完整、但主機沒有解碼的 DJI 封包，正常應為 0。不計入「錯誤 / 異常」。", ["原因", "解碼佇列已滿（256 個封包），或停留被停止。"],
    ["和通道的「丟棄」不同", "各 DJI 通道計數的「丟棄」是 FPGA 來不及確認的候選位置，還沒送到主機。"]),
  "tile/漏接的視窗": h("漏接的視窗", "沒有機會解碼的 OFDM 視窗，正常應為 0。",
    ["包含", "主機來不及解而丟棄、FPGA 溢位；WiFi 解碼頁另外加上缺塊的視窗。"],
    ["怎麼改善", "減少 Wi-Fi 頻道、降低增益，或關掉主機上其他吃 CPU 的程式。"]),
  "tile/解碼執行緒負載（推算）": h("解碼執行緒負載（推算）", "解碼 OFDM 的執行緒有多忙。OFDM 只用一個執行緒解碼，接近 100% 就會開始丟棄視窗。",
    ["計算", "各種結果的視窗數 × 速度測試量到的平均時間 ÷ 停留時間。"],
    ["沒有顯示", "請先執行一次左側的「解碼速度測試」。"]),
  "tile/行程 CPU": h("行程 CPU", "整個 Monitor 行程使用的 CPU，100% 是一個核心，所以可能超過 100%。包含 USB 接收、解碼與網頁。"),
  "tile/偵測器串流": h("偵測器串流", "解碼時 FPGA 送到主機的資料量，主要是 OFDM（與 DJI）視窗的 IQ。遠小於直接傳原始 IQ。"),
  "tile/每次停留額外時間": h("每次停留額外時間", "每次停留除了收聽以外花的時間：調頻、啟動偵測器、等剩下的視窗解完。",
    ["怎麼看", "額外時間越長，漏聽的時間越多。頻道很忙時會增加。"]),
  "tile/停留次數": h("停留次數", "累計完成幾次停留。下方的「收聽時間佔」是實際收聽佔總時間的比例。"),
  "wifi/view-targets": h("目標", "只看收到的無人機：識別碼、位置、操作者，以及帶有這些資料的 frame。數字是目標數。"),
  "wifi/view-status": h("運行狀況", "看接收與解碼本身：計數、速度、負載、趨勢、速度測試、FPGA 用量與階段耗時。",
    ["出現 ▲", "有資料漏接或丟棄，可能因此漏掉目標。"]),
  "wifi/targets": h("收到的目標", "帶有 OpenDroneID 或 DJI DroneID 的無人機，一架一列，顯示最新的資料。沒有識別碼的 DJI 封包合併成一列「無法識別」。重新開始任務或重置統計會清空。",
    ["怎麼合併", "OpenDroneID 依來源位址，DJI 依識別碼。同一架同時發送兩種時會各佔一列。"],
    ["無法識別", "收到 DJI 訊號但沒有識別碼，分不出是哪一架：可能不只一架，也可能是清單中另一架 DJI 沒解成功的封包。太像雜訊的不列入，只留在下方的 frame 清單。"],
    ["欄位是 —", "還沒有收到這項資料。OpenDroneID 的一則訊息可能只帶部分欄位，先前收到的值會保留。"],
    ["數量上限", "100 個，超過時移除最久沒收到的。"]),
  "wifi/all-frames": h("含一般 Wi-Fi", "也列出沒有無人機資料的 Wi-Fi 管理 frame，例如基地台的 Beacon。"),
  "tile/目標數": h("目標數", "收到的無人機數量，與下方清單的列數相同。"),
  "tile/最近收到": h("最近收到", "最後一次收到任何目標的時間。"),
  "wifi/step": h("顯示哪個步驟", "任務串有多個解碼步驟時，選擇要看哪一個的結果。"),
  "wifi/reset": h("重置統計", "把累計的數字歸零，並清空目標與 frame，不會中斷執行中的任務。趨勢圖的歷史會保留。"),
  "wifi/channels": h("各頻道計數", "每個 Wi-Fi 接收器在 FPGA 內的計數，累加所有停留。滑鼠停在數字上可看每秒的值。",
    ["計數上限", "FPGA 每次停留重新計數：SFD 與前導最多 65535，其餘最多 255，超過會回繞。"]),
  "wifi/dji": h("各 DJI 通道計數", "每個 DJI DroneID 通道在 FPGA 內的計數，累加所有停留。開了「同時收 DJI」才會顯示，滑鼠停在數字上可看每秒的值。",
    ["怎麼看", "CP 事件 → ZC 確認 → 主機收到封包 → 解出，看數字在哪一步掉下來。"],
    ["計數上限", "FPGA 每次停留重新計數：CP 事件最多 65535，ZC 確認與丟棄最多 255，超過會回繞。封包總數以上方由主機計數的為準。"]),
  "wifi/funnel": h("OFDM 視窗的去向", "每個視窗最後停在哪一步，用來找出解不出來的原因與 CPU 花在哪裡。",
    ["找不到 LTF 很多", "多半是雜訊、太弱的訊號，或不是 802.11a/g 的訊號。"],
    ["不是 6 Mbit/s 很多", "一般的 Wi-Fi 流量，屬正常情況。"],
    ["FCS 錯誤很多", "訊號太弱、飽和或互相干擾，可以調整增益。"]),
  "wifi/frames": h("解出的 frame", "檢查碼正確並送到主機的 frame，最多保留 300 筆，重新開始任務會清空。",
    ["DSSS", "只有帶 OpenDroneID 的。"], ["OFDM", "所有解出的 6 Mbit/s 管理 frame。"]),
  "wifi/trend": h("解碼速度與負載趨勢", "每次停留畫一點，滑鼠停在圖上可看數值。時間範圍在「顯示設定」調整；被停止打斷的那一次不畫。"),
  "wifi/fpga": h("Wi-Fi 解碼用到的 FPGA 資源", "FPGA 影像中每個 Wi-Fi 接收器與共用電路的用量，以及目前任務有沒有用到。完整的用量在「總覽」。"),

  "funnel/total": h("收到的視窗", "主機從 FPGA 收到的全部 OFDM 視窗，下面各列的加總。"),
  "funnel/short": h("略過：太短", "訊號在 100 µs 內就結束，是 ACK 這類控制 frame，不會有需要的內容，所以不解碼。"),
  "funnel/incomplete": h("略過：缺塊", "視窗的資料不完整，或被 FPGA 標記有問題，無法解碼。正常應為 0。", ["原因", "USB 傳輸或主機讀取來不及。"]),
  "funnel/dropped": h("丟棄：主機來不及", "解碼佇列已滿（512 個視窗），或停留被停止，因此沒有解碼。", ["怎麼改善", "減少 Wi-Fi 頻道，或降低主機的其他負載。"]),
  "code/ok": h("FCS 正確", "6 Mbit/s 的管理 frame，完整解出且內容正確。這種視窗要解完整個 frame，通常最花時間。"),
  "code/bad_fcs": h("FCS 錯誤", "解完整個 frame，但檢查碼不符，表示有位元錯誤。", ["原因", "訊號太弱、飽和，或與其他訊號碰撞。"]),
  "code/not_mgmt": h("不是管理 frame", "是資料或控制 frame。只有管理 frame 會帶 OpenDroneID，所以讀到標頭就停止。"),
  "code/other_rate": h("不是 6 Mbit/s", "讀完 SIGNAL 欄位發現是其他速率就停止。OpenDroneID 都用 6 Mbit/s 發送。"),
  "code/skip_len": h("長度不符", "SIGNAL 欄位標示的長度不可能是管理 frame，所以不繼續解。"),
  "code/bad_signal": h("SIGNAL 錯誤", "標示速率與長度的 SIGNAL 欄位無效，可能是雜訊或訊號太弱。"),
  "code/no_ltf": h("找不到 LTF", "找不到 OFDM 的長訓練符號（LTF），可能不是 802.11a/g 的訊號，或訊號太弱。"),
  "code/short": h("太短", "視窗內的訊號太短，不足以解碼。"),

  // ── 速度測試 ──────────────────────────────────────────
  "bench/run": h("解碼速度測試", "用內附的 53 個實際錄下的 OFDM 視窗與兩段模擬串流，測這台主機的解碼速度。不需要裝置，約 1 秒完成。",
    ["什麼時候做", "換主機、換 libbladeRF 版本之後。結果也用來推算解碼執行緒負載。"],
    ["注意", "任務執行中會互搶 CPU，數字會偏慢，請先停止任務。"]),
  "tile/單執行緒解碼能力": h("單執行緒解碼能力", "一個執行緒每秒能解幾個視窗，用 53 個實錄視窗平均。", ["怎麼比較", "與「主機解碼」的實際數量相比，就知道還有多少餘裕；實際內容的比例不同，速度也會不同。"]),
  "tile/每個視窗平均": h("每個視窗平均", "解一個 OFDM 視窗的平均時間。"),
  "tile/p95": h("p95", "95% 的視窗在這個時間內解完，用來看較慢的情況。"),
  "tile/結果與預期相符": h("結果與預期相符", "解碼結果與標準答案相同的視窗數，應該全部相符。不相符表示這版 libbladeRF 的解碼結果有問題。"),
  "tile/太短判斷": h("太短判斷", "解碼前先判斷訊號是否太短的時間，每個視窗都要做一次。"),
  "tile/DSSS 串流處理": h("DSSS 串流處理", "主機處理 DSSS 資料的速度是即時的幾倍；70 表示 1 秒的資料約 1/70 秒就能處理完。低於 1 表示跟不上。",
    ["包含", "拆解串流與解析 OpenDroneID。DSSS 的解調在 FPGA 內完成，不含在內。"]),
  "tile/OFDM 串流處理": h("OFDM 串流處理", "主機處理 OFDM 資料的速度是即時的幾倍，低於 1 表示跟不上。", ["測試內容", "模擬的 12 ms 訊號，含 4 個要解碼的視窗。"]),

  // ── 循環與整體 ────────────────────────────────────────
  "tile/已執行": h("已執行", "這次任務從開始到現在（或到結束）的時間。"),
  "tile/完成循環": h("完成循環", "完整跑完的循環數；有設定上限時顯示「完成 / 總數」。被停止打斷的循環不算。"),
  "tile/平均循環": h("平均循環", "跑完一個循環平均花的時間，不含第一個循環之前的啟動準備。"),
  "tile/最近循環": h("最近循環", "最後一個完整循環的耗時。"),
  "tile/最快循環": h("最快循環", "所有完整循環中最短的耗時。"),
  "tile/最慢循環": h("最慢循環", "所有完整循環中最長的耗時。第一個循環常因建立串流而較慢。"),
  "tile/循環 p95": h("循環 p95", "最近 200 個循環中，95% 在這個時間內完成。比平均更能反映偶爾變慢的情況。"),
  "tile/循環速率": h("循環速率", "每分鐘能跑幾個循環，由平均循環時間換算。"),
  "tile/啟動準備": h("啟動準備", "按下開始後、第一個循環之前的一次性工作，例如接手接收機、規劃 sweep、預載 quick tune。不算進任何循環。"),
  "tile/核心時間比例": h("核心時間比例", "所有步驟的時間中，真正在接收的比例：IQ 與 STFT 擷取、sweep 接收與解碼停留。其餘是設定、換頻、規劃等開銷。"),
  "tile/Sweep 速度": h("Sweep 速度", "每秒完成幾次 sweep，含規劃、首次接收等所有開銷。"),
  "tile/解碼額外時間": h("解碼額外時間", "每次停留除了收聽以外花的時間：調頻、啟動偵測器、等剩下的視窗解完。"),
  "tile/錯誤 / 異常": h("錯誤 / 異常", "所有步驟的異常總數，正常應為 0。", ["包含", "異常 sweep、串流錯誤、IQ 掉樣本、STFT 遺失、漏接的 OFDM 視窗，以及解碼串流重新同步時跳過的資料。"],
    ["查原因", "左側「訊息」會列出是哪一項。"]),
  "tile/RFIC 溫度": null,
  "tile/功耗": h("功耗", "板子目前的耗電，每 2 秒量一次。", ["參考", "USB 3 最多供應 4.5 W，接近時請改用 5 V DC 供電。"]),
  "dash/speed": h("運作速度", "目前任務的速度；閒置時顯示最後一次任務的結果。沒跑過的類型不會顯示。"),
  "dash/recent": h("最近任務", "最近 8 次任務。點選一列可以查看完整紀錄。"),

  // ── 表格欄位 ──────────────────────────────────────────
  "col/步驟": h("步驟", "任務串中的第幾個步驟。「整體」不屬於單一步驟，例如啟動準備與整個循環。"),
  "col/階段": h("階段", "步驟內的一段工作，滑鼠停在各列的名稱上可以看說明。"),
  "col/次數": h("次數", "這一列累計了幾次。"),
  "col/最近": h("最近", "最後一次的耗時（ms）。"),
  "col/平均": h("平均", "全部次數的平均耗時（ms）。"),
  "col/最小": h("最小", "最短的一次（ms）。"),
  "col/p95": h("p95", "最近 200 次中，95% 的耗時低於這個值（ms）。比平均更能反映偶爾變慢的情況。"),
  "col/最大": h("最大", "最長的一次（ms）。常是第一次執行或主機忙碌時造成。"),
  "col/合計 s": h("合計", "這個階段累計花的時間（秒）。想縮短整體時間，先看合計最大的階段。"),
  "col/方式": h("方式", "這個步驟使用的方法：iWaveRx、sweep_plan、quick tune 或一般。"),
  "col/設定": h("設定", "這個步驟的參數摘要。"),
  "col/平均 ms": h("平均", "每次執行這個步驟的平均耗時。"),
  "col/最近 ms": h("最近", "最後一次執行這個步驟的耗時。"),
  "col/佔循環": h("佔循環", "這個步驟佔整個循環時間的比例。比例最大的步驟，最值得優先改善。"),
  "col/主要速度": h("主要速度", "這類步驟最重要的速度：IQ 是有效取樣率，STFT 與 Sweep 是每秒次數，解碼是每秒收到的 OFDM 視窗。"),
  "col/傳輸 / 頻寬": h("傳輸 / 頻寬", "IQ、STFT 與解碼是每秒的資料量，Sweep 是每秒掃過的頻寬。"),
  "col/有效比例": h("有效比例", "IQ 與 STFT 是收訊號的時間比例，解碼是收聽的時間比例，Sweep 則顯示穩態的每秒次數。"),
  "col/核心時間": h("核心時間", "步驟時間中真正在接收的比例，其餘是設定、換頻、規劃等開銷。"),
  "col/開銷 ms/次": h("開銷", "每次執行這個步驟，花在接收以外工作的平均時間。"),
  "col/錯誤": h("錯誤", "這個步驟累計的異常數，正常應為 0：異常 sweep、串流錯誤、掉樣本、STFT 遺失或漏接的視窗。"),
  "col/時間": h("時間", "發生或開始的時間。"),
  "col/循環": h("循環", "第幾個循環，或總共完成幾個循環。"),
  "col/耗時 ms": h("耗時", "這一次執行花的時間。"),
  "col/速度": h("速度", "這一次執行的主要速度，含所有開銷。"),
  "col/內容": h("內容", "這一筆的詳細資料。"),
  "col/來源": h("來源", "從哪個頁面啟動的任務。"),
  "col/說明": h("說明", "任務的設定摘要。"),
  "col/平均循環": null, "col/平均循環 ms": null,
  "col/項目": h("項目", "比較的項目。每欄是一筆紀錄，綠色標示該列最佳的值。"),
  "col/頻道": h("頻道", "Wi-Fi 頻道編號；DJI 則顯示通道的中心頻率。"),
  "col/天線": h("天線", "收到訊號的是哪一支天線。"),
  "col/DSSS SFD": null, "col/DSSS FCS 正確": null,
  "col/DSSS ODID": h("DSSS ODID", "帶有 OpenDroneID 的 DSSS frame 數，會送到主機解析。"),
  "col/OFDM 前導": h("OFDM 前導", "FPGA 偵測到 OFDM 前導的次數，通常比視窗數多。"),
  "col/OFDM 視窗": h("OFDM 視窗", "這個頻道送給主機的視窗數。", ["標示 ≥", "FPGA 計數只有 8 位元，單次停留超過 255 個就會回繞，只能當下限；縮短停留時間可避免。"]),
  "col/OFDM 溢位": h("OFDM 溢位", "FPGA 偵測到訊號、但輸出來不及而漏掉的視窗數，正常應為 0。", ["怎麼改善", "減少同時開啟的頻道。"]),
  "col/OFDM FCS 正確": null,
  "col/頻率 MHz": h("頻率", "DJI 通道的中心頻率，由頻段決定。"),
  "col/CP 事件": h("CP 事件", "FPGA 以循環前綴（CP）相關偵測到疑似 DJI burst 的次數。其他 OFDM 訊號也可能觸發，所以通常比 ZC 確認多。"),
  "col/ZC 確認": h("ZC 確認", "再以 Zadoff-Chu（ZC）序列確認是 DJI DroneID 的次數。"),
  "col/丟棄": h("丟棄", "FPGA 來不及做 ZC 確認而放棄的候選位置數，越少越好。一個 burst 可能有好幾個候選位置，所以不等於漏掉的封包數；與「DJI 主機丟棄」分開計數。"),
  "col#wifi-targets/狀態": h("狀態", "目標現在還收不收得到，下方是最後一次收到的時間。",
    ["● 收到中", "持續有收到。偶爾漏幾秒是正常的，不會馬上變成消失。"],
    ["○ 已消失", "連續收聽 10 秒都沒收到，可能已離開、關機或訊號太弱。再收到就會恢復。"],
    ["■ 已停止", "任務已停止，沒有在收聽，無法判斷目標還在不在。"],
    ["任務串", "10 秒只算解碼停留的時間。解碼只佔一部分時間時，實際經過的時間會更久。"]),
  "col/序號 / ID": h("序號 / ID", "OpenDroneID 的無人機序號，或 DJI DroneID 的識別碼。加密的 DJI 只有 8 碼編號，同一架輪流送出的 INFP 與 CRYP 合併成一列，各自的筆數在「說明」欄。還沒有收到序號時顯示「未提供」，DJI 解不出識別碼時顯示「無法識別」。"),
  "col#wifi-targets/類型": h("類型", "目標使用的識別方式，括號內是 Wi-Fi 的調變方式，或 DJI 的內容有加密。"),
  "col/位置": h("位置", "無人機最後回報的緯度、經度。「未知」是無人機回報自己還沒有定位。", ["DJI", "位置欄位不解析，顯示「—」。"]),
  "col/高度 m": h("高度", "無人機回報的大地高度（WGS-84），不是離地高度。"),
  "col/速度 m/s": h("速度", "無人機回報的水平速度。"),
  "col/航向 °": h("航向", "無人機回報的移動方向，正北是 0°，順時針增加。"),
  "col/操作者位置": h("操作者位置", "無人機回報的操作者緯度、經度，依機型可能是起飛點。"),
  "col#wifi-targets/次數": h("次數", "收到這個目標的 frame 數。"),
  "col/平均 筆/s": h("每秒平均接收筆數", "次數 ÷ 從第一次收到這個目標起的收聽時間。",
    ["收聽時間", "只算解碼停留的時間，不含 Sweep、IQ 與切換；任務串有多個解碼步驟時全部計入。"],
    ["怎麼看", "剛收到時收聽時間很短，數字會偏高，之後才穩定。目標離開後會逐漸下降，請搭配「狀態」判斷。"]),
  "col/接收": h("接收", "最後一次從哪個頻道與天線收到。"),
  "col#wifi-targets/說明": h("說明", "操作者 ID，以及操作者填寫的說明文字。加密的 DJI 列出 INFP 與 CRYP 各自的筆數與最後收到時間；「無法識別」的 DJI 列出兩種情況的筆數。",
    ["內容完整但無法識別", "封包正確收到，但內容不是已知的格式，靠近或調增益也不會改善。"],
    ["訊號解不開", "偵測到 DJI 的特徵，但內容錯誤太多：訊號太弱、飽和或互相干擾。"]),
  "col/去向": h("去向", "視窗最後停在哪一步，滑鼠停在各列的名稱上可以看說明。"),
  "col/比例": h("比例", "佔全部視窗的比例，以長條表示。"),
  "col/視窗數": h("視窗數", "累計的視窗數。"),
  "col/佔比": h("佔比", "佔全部視窗的百分比。"),
  "col/每個 µs*": h("每個視窗的時間", "解這種視窗的平均時間，取自解碼速度測試，不是即時量測。沒做過測試時顯示「—」。"),
  "col/每次停留 ms*": h("每次停留的時間", "推算每次停留花在這種視窗的 CPU 時間：視窗數 × 每個視窗的時間 ÷ 停留次數。"),
  "col/類型": h("類型", "訊號的種類：DSSS、OFDM 或 DJI。"),
  "col/Frame": h("Frame", "802.11 frame 的種類，例如 Beacon（基地台廣播）或 Action。標示 NAN 表示用 Wi-Fi NAN 傳送的 OpenDroneID。"),
  "col/來源位址": h("來源位址", "發射端的 MAC 位址。無人機常使用隨機位址，不一定能辨識廠牌。"),
  "col/SSID": h("SSID", "Wi-Fi 網路名稱。「（隱藏）」表示發射端沒有公開名稱。"),
  "col/位元組": h("位元組", "frame 的長度，從 MAC 標頭到檢查碼。"),
  "col/OFDM 視窗的結果": h("OFDM 視窗的結果", "依解碼結果分類；停在越後面的步驟，花的時間越長。"),
  "col#bench-table/平均": h("平均（長條）", "平均時間的長條圖，以最慢的一類為滿格。"),
  "col/平均 µs": h("平均", "解一個這類視窗的平均時間。"),
  "col/p50 µs": h("p50", "中位數：一半的視窗比這個時間快。"),
  "col/p95 µs": h("p95", "95% 的視窗在這個時間內解完。"),
  "col/最大 µs": h("最大", "最慢的一次，容易受主機上其他程式影響。"),
  "col/功能": h("功能", "區塊屬於哪一種功能，顏色與上方的長條相同。"),
  "col/區塊": h("區塊", "FPGA 內的電路區塊。"),
  "col/ALM": null, "col/M10K": null, "col/DSP": null, "col/目前任務": null,
  "col/影像": h("影像", "各版 iWaveRx FPGA 影像；標示底色的是目前顯示的版本。"),
  "col/FPGA": h("FPGA", "影像適用的 FPGA 型號，xA4 與 xA9 的影像不能互換。"),
  "col/Wi-Fi": h("Wi-Fi", "這個影像能同時解幾個 Wi-Fi 頻道。"),
  "col/FFT": h("FFT", "Sweep 的 FFT 點數，越多解析度越細。"),

  // ── 耗時階段 ──────────────────────────────────────────
  "panel/stages": h("階段耗時", "把步驟拆成一段一段的工作，統計每段花多少時間，用來找出時間花在哪裡。", ["單位", "除了「合計 s」是秒，其餘都是 ms。"]),
  "stage/整個循環": h("整個循環", "從第一個步驟開始到最後一個步驟結束的時間。"),
  "stage/步驟合計": h("步驟合計", "這個步驟從頭到尾的時間，包含各階段以及階段之間的空檔。"),
  "stage/切換到 iWaveRx": h("切換到 iWaveRx", "從一般 libbladeRF 用法換成 iWaveRx 時，重新接手並設定接收機，約 0.1 秒。只用 iWaveRx 時只會發生一次。"),
  "stage/設定 RF 參數": h("設定 RF 參數", "寫入取樣率、頻寬與增益。數值沒變時會略過，所以通常只有第一次較久。"),
  "stage/換頻 (一般)": h("換頻（一般）", "完整調頻，包含頻率合成器的校正與鎖定，約 110 ms。"),
  "stage/換頻 (quick tune)": h("換頻（quick tune）", "套用預先載入的調頻設定，約 0.3 ms。"),
  "stage/quick tune 預載": h("quick tune 預載", "先把各頻率完整調一次並存下設定，119 個格點約 2.5 秒。若每個循環都出現，表示任務串混用了不同方式。"),
  "stage/建立串流": h("建立串流", "設定 USB 傳輸並啟動接收。串流會沿用，所以通常只有第一次，或從其他功能切換回來時才有。"),
  "stage/丟棄舊樣本": h("丟棄舊樣本", "改變設定後，先丟掉緩衝區內舊設定的樣本，並等硬體穩定，確保收到的是新設定的資料。"),
  "stage/IQ 擷取": h("IQ 擷取", "正式接收樣本的時間，大約等於設定的擷取長度。"),
  "stage/IQ 擷取（含換頻）": h("IQ 擷取（含換頻）", "iWaveRx 的擷取時間，含換頻與穩定時間，所以比設定的擷取長度多一些。"),
  "stage/選擇 STFT 天線": h("選擇 STFT 天線", "quick tune 與一般換頻的 STFT 開始前，借 iWaveRx 選好天線並取得 dB 換算常數。天線不變就只做一次。"),
  "stage/STFT 擷取": h("STFT 擷取", "收完設定長度的時頻圖。串流一直開著，換頻與等待穩定另外計時，所以大約等於設定的擷取長度。"),
  "stage/STFT 擷取（含換頻）": h("STFT 擷取（含換頻）", "換頻、啟動串流、收完設定的長度再結束。每次都重新啟動，所以比設定的擷取長度多。"),
  "stage/校正頻寬": h("校正頻寬", "第一次使用某個頻寬時校正類比濾波器，約 65 ms。結果會存下來，之後切換只要約 1 ms。"),
  "stage/sweep 規劃": h("sweep 規劃", "計算每一步的 LO 並逐點校正。範圍越大越久，全頻段約 2.6–3 秒；範圍、dwell 與可用頻寬不變就會沿用。",
    ["iWaveRx", "啟動準備時的規劃還包含試掃一次。"]),
  "stage/sweep 重新規劃 (plan 過期)": h("sweep 重新規劃", "其他步驟改動了取樣率、頻寬或 quick tune，使原本的規劃失效，只好重做。", ["怎麼避免", "所有步驟都使用 iWaveRx。"]),
  "stage/sweep 首次接收": h("sweep 首次接收", "步驟中的第一次 sweep，包含啟動串流的時間，所以比後面幾次久。"),
  "stage/sweep 接收": h("sweep 接收", "第二次以後的 sweep，代表穩態的掃描時間。"),
  "stage/sweep 結束": h("sweep 結束", "停止 sweep 並讓接收機回到閒置。iWaveRx 每次掃完就停止，時間算在接收內，所以沒有這一列。"),
  "stage/解碼停留": h("解碼停留", "實際收聽的時間，等於設定的停留時間。"),
  "stage/解碼進出與收尾": h("解碼進出與收尾", "每次停留除了收聽以外的時間：調頻、啟動偵測器、等剩下的視窗解完。頻道越忙越久。"),
  "stage/時頻圖運算 (背景)": h("時頻圖運算（背景）", "在另一個執行緒算畫面用的時頻圖，不計入步驟時間；忙不過來時會跳過畫面。"),
  "stage/等待": h("等待", "等待步驟設定的時間。"),
  "panel/timeline": h("時間軸", "最近一個完整循環中，每個步驟何時開始、花多久。滑鼠停在色塊上可看該階段的時間；空白是階段之間的空檔。"),
  "cat/core": h("核心", "真正在接收的時間：IQ 與 STFT 擷取、sweep 接收與解碼停留。"),
  "cat/tune": h("換頻", "改變接收頻率的時間。"),
  "cat/setup": h("設定 / 串流 / 收尾", "寫入參數、建立串流、丟棄舊樣本與結束工作的時間。"),
  "cat/plan": h("規劃 / 預載", "規劃 sweep 或預載 quick tune 的時間。每個循環都出現時，表示設定一直失效而重做。"),
  "cat/wait": h("等待", "等待步驟的時間。"),
  "panel/per-task": h("各任務分析", "每個步驟的平均耗時、速度與開銷，用來找出最該改善的步驟。"),
  "panel/records": h("執行明細", "每個步驟每次執行的紀錄，最近 200 筆，新的在上。"),
  "panel/overall": h("整體運作速度", "整個任務串的循環時間與各類步驟的速度。「重置統計」會歸零重新計算，不會中斷任務。"),

  // ── 趨勢圖 ────────────────────────────────────────────
  "chart/ch-sweep": h("Sweep 速度", "每執行一次 Sweep 步驟畫一點，含所有開銷的每秒次數。突然變低，通常是重新規劃或主機忙碌。"),
  "chart/ch-iq": h("IQ 有效速率", "每執行一次 IQ 步驟畫一點，含換頻等開銷的有效取樣率。"),
  "chart/ch-stft": h("STFT 擷取速度", "每執行一次 STFT 步驟畫一點，含換頻等開銷的每秒擷取次數。"),
  "chart/ch-decode": h("收到的 OFDM 視窗", "每執行一次解碼步驟畫一點，反映環境中 Wi-Fi 的忙碌程度。"),
  "chart/ch-decode-extra": h("每次停留的額外時間", "調頻、啟動與解完佇列的時間。持續上升表示主機解碼跟不上。"),
  "chart/ch-sys": h("主機負載", "主機的 CPU、記憶體（%）與溫度（°C），每 2 秒一點。縱軸共用 0–100。"),
  "chart/ch-cycle": h("循環與步驟耗時", "每個循環與每個步驟各畫一條線。用來看時間是否穩定，以及變慢時是哪個步驟造成。"),
  "chart/ch-wifi-ofdm": h("OFDM 視窗", "「收到視窗」是 FPGA 送來的數量，「主機解碼」是扣掉太短、缺塊與丟棄之後的數量。"),
  "chart/ch-wifi-dsss": h("DSSS", "「找到 SFD」是偵測到訊號的次數，「FCS 正確」是成功解出的 frame。兩條線越接近，表示接收品質越好。"),
  "chart/ch-wifi-extra": h("每次停留的額外時間", "調頻、啟動與解完佇列的時間。持續上升表示主機解碼跟不上。"),
  "chart/ch-wifi-cpu": h("行程 CPU", "整個 Monitor 行程的 CPU 使用率，100% 是一個核心。"),

  // ── 歷史紀錄 ──────────────────────────────────────────
  "kv/開始": h("開始", "任務開始的時間。"),
  "kv/結束": h("結束", "任務結束的時間。"),
  "kv/時長": h("時長", "從開始到結束的時間，包含啟動準備。"),
  "kv/結果": h("結果", "正常結束、手動停止，或造成停止的錯誤訊息。"),
  "kv/裝置序號": null,
  "kv/完成循環": null,
  "kv/FPGA / 韌體": h("FPGA / 韌體", "執行當時的 FPGA 基礎版本與 FX3 韌體版本。"),
  "cmp/開始時間": null,
  "cmp/步驟配置": h("步驟配置", "啟用的步驟與使用的方式；QT 表示 quick tune。"),
  "cmp/異常 + 串流錯誤": h("異常 + 串流錯誤", "異常 sweep 與 sweep 串流錯誤的總和，應該是 0。"),
  "cmp/解碼丟棄的視窗 %": h("解碼丟棄的視窗", "主機來不及解而丟棄的 OFDM 視窗比例，應該是 0。"),
  "cmp/step": h("各步驟平均", "這個步驟每次執行的平均耗時。步驟類型或設定不同時，不能直接比較。"),
  "hist/filter": h("篩選", "只顯示從某個頁面啟動的任務。"),
  "hist/compare": h("比較勾選的紀錄", "把勾選的紀錄並排，每一列用綠色標出最佳值。至少要勾選兩筆。"),

  // ── 顯示設定 ──────────────────────────────────────────
  "set/interval": h("畫面更新間隔", "瀏覽器多久向 Monitor 取一次新資料。", ["調短", "頻譜更流暢，但瀏覽器與主機的負載較高。"],
    ["注意", "表格與數字最快約每 0.5 秒更新一次，不受更短的設定影響；也不影響任務本身的速度。"]),
  "set/window": h("趨勢圖時間範圍", "所有趨勢圖最多顯示最近多長的時間。"),
  "set/colormap": h("色階", "時頻圖與瀑布圖的配色，只影響顯示。不容易分辨紅綠時，建議選單色藍、Inferno 或灰階。"),
  "set/dbmin": h("色階下限", "低於這個功率的點都顯示成最暗的顏色。", ["怎麼調", "設在底噪附近，背景會變暗、訊號更明顯。"]),
  "set/dbmax": h("色階上限", "高於這個功率的點都顯示成最亮的顏色。", ["怎麼調", "強訊號糊成一片時調高；整張圖太暗時調低。"]),
  "set/ymin": h("頻譜縱軸下限", "頻譜圖縱軸的最小值，也套用在 IQ 時頻圖上方的平均頻譜。"),
  "set/ymax": h("頻譜縱軸上限", "頻譜圖縱軸的最大值。訊號超出圖的上緣時調高。"),
};

// 同一個數字在別的地方出現時共用說明
for (const [key, source] of Object.entries({
  "kv/RFIC 溫度": "sys/rfic", "tile/RFIC 溫度": "sys/rfic", "kv/裝置序號": "kv/序號", "kv/完成循環": "tile/完成循環",
  "col/平均循環": "tile/平均循環", "col/平均循環 ms": "tile/平均循環",
  "col/DSSS SFD": "tile/DSSS 找到 SFD", "col/DSSS FCS 正確": "tile/DSSS FCS 正確", "col/OFDM FCS 正確": "tile/OFDM FCS 正確",
  "col/ALM": "fpga/alm", "col/M10K": "fpga/m10k", "col/DSP": "fpga/dsp", "col/目前任務": "fpga/state",
  "cmp/來源": "col/來源", "cmp/開始時間": "kv/開始", "cmp/完成循環": "tile/完成循環", "cmp/平均循環 ms": "tile/平均循環",
  "cmp/循環 p95 ms": "tile/循環 p95", "cmp/循環速率 (循環/分)": "tile/循環速率", "cmp/啟動準備 ms": "tile/啟動準備",
  "cmp/核心時間比例 %": "tile/核心時間比例", "cmp/Sweep 平均 sweeps/s": "tile/平均 sweep 速度",
  "cmp/Sweep 穩態 sweeps/s": "tile/穩態掃描速率", "cmp/掃描速度 GHz/s": "tile/掃描速度",
  "cmp/IQ 有效 MS/s": "tile/IQ 有效速率", "cmp/IQ USB MB/s": "tile/USB 資料量", "cmp/IQ 有效接收比例 %": "tile/有效接收比例",
  "cmp/STFT 擷取次/s": "tile/STFT 擷取速度", "cmp/STFT 有效接收比例 %": "tile/STFT 有效接收比例", "cmp/STFT 遺失": "tile/STFT 遺失",
  "cmp/解碼 OFDM 視窗/s": "tile/OFDM 視窗", "cmp/解碼 DSSS FCS 正確/s": "tile/DSSS FCS 正確",
  "cmp/解碼額外時間 ms/次": "tile/解碼額外時間", "cmp/解碼行程 CPU %": "tile/行程 CPU", "cmp/libbladeRF 檔案": "kv/libbladeRF 檔案",
  "cmp/DJI 封包數": "tile/DJI 封包數", "cmp/DJI 解出數": "tile/DJI 解出數", "cmp/DJI 解出比例 %": "tile/DJI 解出比例",
  "cmp/DJI 主機丟棄": "tile/DJI 主機丟棄",
})) HELP[key] = HELP[source];

/** 把第一個有內容的鍵掛到節點上；都沒有就不掛。 */
function withHelp(node, ...keys) {
  const key = keys.find((k) => HELP[k]);
  if (key) node.dataset.help = key;
  return node;
}

// ── 彈窗 ────────────────────────────────────────────────
// 數字方塊與表格每半秒重建一次，所以用事件委派，並以鍵（不是節點）判斷是不是同一項。
const HELP_DELAY = 400, HELP_GRACE = 200;   // 停留多久才顯示；離開後留多久，讓滑鼠能移進彈窗
const helpUi = { box: null, key: null, anchor: null, pending: null, showTimer: 0, hideTimer: 0, muted: null, x: 0, y: 0, keyboard: false };

function hideHelp() {
  clearTimeout(helpUi.showTimer);
  clearTimeout(helpUi.hideTimer);
  helpUi.focused?.removeAttribute("aria-describedby");
  Object.assign(helpUi, { key: null, anchor: null, pending: null, focused: null });
  helpUi.box.hidden = true;
}

function showHelp(node, focused = null) {
  const key = node.dataset.help;
  const { title, text, rows } = HELP[key];
  const part = (tag, content) => Object.assign(document.createElement(tag), { textContent: content });
  const list = document.createElement("dl");
  for (const [name, value] of rows) list.append(part("dt", name), part("dd", value));
  helpUi.box.replaceChildren(part("b", title), part("p", text), ...(rows.length ? [list] : []));
  hideHelp();
  Object.assign(helpUi, { key, anchor: node, focused });
  focused?.setAttribute("aria-describedby", "help");
  helpUi.box.hidden = false;
  placeHelp(node.getBoundingClientRect(), Boolean(node.closest(".form, .tb")));
}

/** 設定欄位優先放右邊，才不會蓋住下一個欄位；其他放下面。放不下就換邊。 */
function placeHelp(anchor, beside) {
  const { offsetWidth: w, offsetHeight: hgt } = helpUi.box, gap = 8;
  const clamp = (v, size, limit) => Math.max(gap, Math.min(v, limit - size - gap));
  const fits = (x, y) => x >= gap && y >= gap && x + w + gap <= innerWidth && y + hgt + gap <= innerHeight;
  const x = clamp(anchor.left, w, innerWidth), y = clamp(anchor.top, hgt, innerHeight);
  const sides = [[anchor.right + gap, y], [anchor.left - w - gap, y]];
  const stacked = [[x, anchor.bottom + gap], [x, anchor.top - hgt - gap]];
  const order = beside ? [...sides, ...stacked] : [...stacked, ...sides];
  const [left, top] = order.find(([px, py]) => fits(px, py)) || [x, clamp(anchor.bottom + gap, hgt, innerHeight)];
  helpUi.box.style.left = `${left}px`;
  helpUi.box.style.top = `${top}px`;
}

function queueHelp(node, focused = null) {
  const key = node.dataset.help;
  clearTimeout(helpUi.hideTimer);
  if (helpUi.muted === key) return;
  helpUi.muted = null;
  if (helpUi.key === key && (helpUi.anchor === node || !helpUi.anchor.isConnected)) { helpUi.anchor = node; return; }
  if (helpUi.pending === key) return;
  helpUi.pending = key;
  clearTimeout(helpUi.showTimer);
  helpUi.showTimer = setTimeout(() => {
    helpUi.pending = null;
    // 等待期間節點可能已經重建，改用滑鼠位置上的新節點
    const target = node.isConnected ? node : document.elementFromPoint(helpUi.x, helpUi.y)?.closest("[data-help]");
    if (target?.dataset.help === key) showHelp(target, focused);
  }, helpUi.key ? HELP_GRACE / 2 : HELP_DELAY);
}

function leaveHelp() {
  clearTimeout(helpUi.showTimer);
  clearTimeout(helpUi.hideTimer);
  helpUi.pending = null;
  helpUi.muted = null;
  if (helpUi.key) helpUi.hideTimer = setTimeout(hideHelp, HELP_GRACE);
}

function bindHelp() {
  helpUi.box = document.querySelector("#help");
  const mute = () => {
    const key = helpUi.key || helpUi.pending;
    hideHelp();
    helpUi.muted = key;
  };
  document.addEventListener("pointermove", (e) => { helpUi.x = e.clientX; helpUi.y = e.clientY; }, { passive: true });
  document.addEventListener("pointerover", (e) => {
    helpUi.x = e.clientX;
    helpUi.y = e.clientY;
    if (helpUi.box.contains(e.target)) { clearTimeout(helpUi.hideTimer); return; }
    const node = e.target.closest?.("[data-help]");
    if (node) queueHelp(node); else leaveHelp();
  });
  document.documentElement.addEventListener("pointerleave", (e) => { if (e.pointerType !== "touch") leaveHelp(); });
  document.addEventListener("pointerdown", (e) => {
    helpUi.keyboard = false;
    if (helpUi.box.contains(e.target)) return;
    if (e.pointerType !== "touch") mute();   // 按下去就是要操作，不要擋住
    else if (!e.target.closest?.("[data-help]")) hideHelp();
  }, true);
  // 觸控：長按顯示，放開後留著，點別處關閉；只是點一下則不顯示
  for (const type of ["pointerup", "pointercancel"]) {
    document.addEventListener(type, (e) => {
      if (e.pointerType === "touch") { clearTimeout(helpUi.showTimer); helpUi.pending = null; }
    }, true);
  }
  document.addEventListener("keydown", (e) => {
    helpUi.keyboard = e.key === "Tab" || (helpUi.keyboard && e.key !== "Escape");
    if (e.key === "Escape") mute();
  }, true);
  document.addEventListener("focusin", (e) => {
    const node = helpUi.keyboard && e.target.closest?.("[data-help]");
    if (node) queueHelp(node, e.target);
  });
  document.addEventListener("focusout", () => { if (helpUi.focused) hideHelp(); });
  document.addEventListener("scroll", (e) => { if (e.target !== helpUi.box) hideHelp(); }, { capture: true, passive: true });
  window.addEventListener("resize", hideHelp);
}
