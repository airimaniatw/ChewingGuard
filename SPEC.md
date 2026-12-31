# ChewingGuard V1.0 規格書（SPEC）

給設計師的專案說明：這是什麼、給誰用、怎麼操作、資料庫怎麼處理。
最後更新：2026-12-31

## 1. 專案定位

新酷音輸入法（Windows PIME + libchewing）使用者詞庫的本機治理工具。

- 形態：獨立執行的 Windows 桌面程式，雙擊 `ChewingGuard.bat` 啟動，不常駐、不裝服務、不上雲。
- 作用對象：`%APPDATA%\PIME\chewing\chewing.sqlite3` 裡的 `userphrase_v1` 表。
- 核心價值：把輸入法「學錯的詞」快速挑出來、刪掉、記進黑名單，並且能一鍵復原。

## 2. 版本收斂（本次調整）

- 舊的 v1 介面、舊啟動腳本 `run.bat`、舊冒煙測試 `scripts\smoke_test.py` 已移除。
- 原本放在 `v2\` 的工作台整併進專案根目錄，模組改名為正式路徑，版號統一為 V1.0：
  - `v2\app.py` → `src\guard\app.py`（啟動入口、視窗幾何還原與夾取）
  - `v2\main_window_v2.py` → `src\guard\ui\main_window.py`（主視窗、表格模型、委派）
  - `v2\theme_v2.py` → `src\guard\ui\theme.py`
  - `v2\ollama_drawer.py` → `src\guard\ui\ollama_drawer.py`
  - `v2\flow_state.py` → `src\guard\engine\flow_state.py`
  - `v2\whitelist_v2.py` → `src\guard\db\whitelist.py`（設定檔改名 `whitelist.json`）
  - `v2\tests\smoke_v2.py` → `tests\smoke.py`
- 啟動入口只有一個：`ChewingGuard.bat`；`src\guard\__main__.py` 轉呼叫 `guard.app.main()`。
- 底層 `src\guard\db`、`src\guard\engine`、`src\guard\platform` 沿用，未改動資料契約。

## 3. 名詞定義

| 名詞 | 定義 |
| --- | --- |
| 詞條 | `userphrase_v1` 的一列，含詞彙、注音、頻率、時間等欄位 |
| 邏輯時鐘 `time` | libchewing 內部遞增計數器，不是 Unix 時間戳，介面只顯示原始整數 |
| 注音編碼 `phone_0..phone_10` | 以整數位元遮罩打包的注音音節，需查表還原 |
| 斷句叢集 | 時間相鄰的一群詞條，常由一次錯誤斷句大量產生 |
| 基準（Baseline） | 首次初篩後保存的時間戳與詞庫指紋，之後可只看增量 Delta |
| 白名單／保護清單 | 受保護詞條，不進入一鍵圈選候選，狀態欄顯示「受保護」 |
| 黑名單 | 刪除時可同時記錄的詞，供日後追溯 |

## 4. 介面結構

### 4.1 視窗

- 最小尺寸 720×480，半螢幕與窄視窗下不裁切控制項。
- 關閉時記住視窗大小、位置與欄寬；下次啟動若落在所有螢幕可見範圍外，自動夾回主螢幕安全區。

### 4.2 頂部工具列（兩列）

第一列放高頻操作：載入詞庫、篩選模式、搜尋框（詞彙／注音，可彈性縮減）、復原、重做、主題切換。
第二列放低頻操作與狀態：自動儲存開關、建立快照、唯讀鎖、AI 設定、Diff 摘要、字級 `A-`／`A+`、提交寫入。

整組放在可水平捲動的容器內，視窗再窄也只出現捲軸，不會把按鈕文字裁成半截。

### 4.3 主表格（7 欄）

| 欄位 | 內容 | 互動 |
| --- | --- | --- |
| 詞彙 | 詞條本文 | 點表頭排序 |
| 注音 | 由 `phone_N` 查表還原 | 查不到顯示 `[RAW:0xXXXX]` |
| 頻率 | `user_freq` | 點表頭排序；0 為匯入或尚未累加計數之既有詞條 |
| 字數 | `len(phrase)` | 點表頭升冪／降冪 |
| 時鐘 | 邏輯時鐘 `time` 原始值 | 點表頭排序，降冪即最新一筆 |
| 狀態 | 評分等級、`●` 已圈選、AI 標記、受保護標記 | 點表頭排序 |
| 單詞操作 | 刪除／加黑名單兩顆線框按鈕（白名單於右側面板「加入保護」操作，不佔列寬） | 單擊即生效，不需先勾選 |

表格採虛擬化渲染，四萬多筆仍可流暢捲動；支援橡皮筋框選、`Delete` 批次刪除、右鍵檢視完整欄位與命中原因。
8 個節寬皆設定最小寬度（`MIN_SECTION_SIZE = 48`）與預設寬度，並逐一附上完整 toolTip；保留獨立水平捲軸
（`ScrollPerPixel`，關閉 `StretchLastSection`）。

### 4.4 右側面板

寬度鎖在 300–340 px，展開 AI 設定只讓面板內部捲動，不撐寬側欄、不移動 splitter 中線、不壓縮表格 viewport。
由上而下依流程編號，只有目前建議的下一步會發亮：

| 階段 | 條件 | 發亮主鍵 | 提示文案 |
| --- | --- | --- | --- |
| ① 基準 | 未載入或無基準 | 載入詞庫／首次全庫初篩 | 先建立基準或載入詞庫 |
| ② 圈選 | 已有基準、尚無圈選 | 一鍵圈選（或切手動三軸） | 圈出疑似碎片或自行篩選 |
| ④ 批次刪除 | 已有圈選、尚無待寫入 | ④ 批次刪除 (N) | 先挑出要刪的詞，可搭配 Ctrl+Z |
| 提交寫入 | 有待寫入變更 | 儲存寫入（無編號） | 確認無誤後寫入詞庫 |

階段由 `guide_stage(loaded, baseline, picked, pending)` 決定：未載入或無基準為 ①，待寫入大於 0 時發亮「儲存寫入」，
已圈選且尚無待寫入為 ④ 批次刪除，其餘為 ②；同時只有一個階段發亮。③ 的「AI 複核」按鈕不參與發亮，僅在已有圈選時啟用（見第 8 節）。

面板另含今日摘要（新增筆數、叢集數、目前選取、Undo 步數、待寫入筆數、字數分布並附完整數值 tooltip）、
逐筆巡檢（`F3`／`Shift+F3`，顯示「命中 k／N」）、叢集跳轉、只看已圈選、反選、清除圈選，以及收合的
AI 設定區（Ollama 位址、測試連線、模型、逾時）。

### 4.5 底部狀態列

單列呈現：左側常駐命中／叢集／待寫入統計，掃蕩進行中顯示批次計數；右側顯示最近一次操作結果。

## 5. 操作流程

1. 啟動程式，載入詞庫（自動偵測預設路徑）。
2. ① 基準：按「載入詞庫／首次全庫初篩」建立基準點，提示「先建立基準或載入詞庫」。
3. ② 圈選：按「一鍵圈選（或切手動三軸）」自動圈出候選，提示「圈出疑似碎片或自行篩選」；也可自行搜尋、框選。
4. ④ 批次刪除：按「④ 批次刪除 (N)」清除候選，提示「先挑出要刪的詞，可搭配 Ctrl+Z」；
   需要語意複核時，先按「③ AI 複核已圈選（選用）」送本機 Ollama 分批判斷，複核結果回填圈選集合。
5. 提交寫入：按「儲存寫入」把變更落盤，提示「確認無誤後寫入詞庫」；待寫入為 0 時按鈕停用。
6. 需要保留的詞可加入保護清單，之後不再被圈選。

### 5.1 鍵盤快捷鍵

| 快捷鍵 | 動作 |
| --- | --- |
| `Ctrl+Z` | 復原上一筆刪除 |
| `Ctrl+Y`／`Ctrl+Shift+Z` | 重做 |
| `Delete` | 刪除目前選取 |
| `F3`／`Shift+F3` | 下一筆／上一筆命中 |
| `Ctrl+=`／`Ctrl+-` | 放大／縮小字級 |
| `Ctrl+0` | 重設字級 |
| `Ctrl+S` | 提交寫入 |

### 5.2 字級與版面

- 字級範圍 10–18 px，預設 12 px，寫入 QSettings 的 `ui/font_px`，下次啟動還原。
- 列高 = `font_px × 30 / 12`；放大字級只影響列高與字型，不破壞虛擬化捲動。

## 6. 圈選治理邊界

- 「只看已圈選」切換表格只顯示圈選集合。
- 「反選」只反選目前表格篩選後的可見列，被過濾掉的列不受影響。
- 「清除圈選」清空圈選集合與 AI 標記。
- 「加入保護（白名單）」寫入專案根目錄 `whitelist.json`（可用 `CHEWINGGUARD_WHITELIST` 覆寫），
  並立即從圈選集合與可刪集合移除該詞條，狀態欄標示「受保護」，④ 批次刪除計數即時重算，減至 0 即置灰停用。

## 7. 資料庫處理

### 7.1 只碰使用者詞庫這一張表

- 寫入範圍僅限 `userphrase_v1`，欄位為 `time, user_freq, max_freq, orig_freq, length, phone_0..phone_10, phrase`。
- 不新增、不刪除、不修改任何欄位定義，schema 與輸入法原生一致。
- 靜態詞庫 `dictionary.dat`、`tsi.dat` 不讀不寫，程式沒有修改入口。

### 7.2 附屬表（本工具自建）

實際使用的只有黑名單表：

```sql
CREATE TABLE IF NOT EXISTS guard_blacklist_v1 (
    id INTEGER PRIMARY KEY, phrase TEXT NOT NULL, bopomofo TEXT,
    created_at TEXT, source TEXT
);
```

`guard_whitelist_v1` 為保留、未啟用：載入詞庫時仍會執行 `CREATE TABLE IF NOT EXISTS`，避免舊版建立過的
資料庫缺表報錯；但程式沒有任何讀寫該表的路徑，保護清單一律以專案根目錄 `whitelist.json` 為準（見第 6 節）。

限制：黑名單表只有本工具會讀寫，新酷音本身不會主動讀取。

### 7.3 讀取

- 以唯讀連線開啟，`PRAGMA busy_timeout = 5000`，避免輸入法正在寫入時直接失敗。
- 每列附 `rowid`，排序、圈選、AI 標記回填一律以 `rowid` 對齊，排序不打斷背景 SweepWorker 也不錯位。

### 7.4 寫入

- 單一交易 `BEGIN IMMEDIATE`，失敗即 `rollback`。
- 遇 `SQLITE_BUSY`／locked 自動重試三次，仍失敗才回報。
- 自動寫入預設關閉；開啟後採 2000 ms 防抖，寫入前先建立快照。

### 7.5 快照與 Undo

- 每次寫入前把整個詞庫複製到 `snapshots/`，命名 `{db 檔名}_{YYYYMMDD_HHMMSS_mmm}.sqlite3`，並在
  `manifest.jsonl` 追加紀錄（路徑、時間、SHA-256、大小、來源）。
- 每筆刪除（含「刪除＋黑名單」）追加一行 JSON 到 `undo_journal.jsonl`，記錄被刪列全部欄位、注音、
  phones 與黑名單狀態。
- `Ctrl+Z` 在同一交易內以 `INSERT OR REPLACE` 還原並撤銷黑名單列；`Ctrl+Y` 再次刪除並重建黑名單。
- 狀態列即時顯示可回溯步數。

### 7.6 唯讀鎖

「唯讀鎖」以 Windows 檔案屬性鎖定詞庫檔案，避免輸入法同時寫入；鎖定時所有寫入操作會被擋下並提示先解鎖。

### 7.7 注音解碼

- `phone_0..phone_10` 是位元遮罩，不能直接串接十進位數字。
- 解碼表由 `scripts/build_phone_table.py` 從真實詞庫樣本投票產生，覆蓋 1,132／1,135 個實際出現的
  phone 值（約 99.74%）。
- 未命中組合顯示 `[RAW:0xXXXX]` 並保留原始碼；換用不同版本詞庫時可重跑腳本校準。

## 8. AI 複核三態與零 CMD

- 未圈選：「③ AI 複核（請先圈選）」，停用。
- 已圈選但未連線：按鈕啟用，tooltip 提示「請先展開 AI 設定並測試連線」。
- 逾時或失敗：摘要列保留失敗首因與失敗批次數，並顯示「可調高逾時後重試，目前維持規則結果」，
  同時提供「調高逾時」快捷。
- 喚醒採單次鎖＋60 秒冷卻；所有 Ollama 喚醒、健康檢查與批次推論子程序在 Windows 一律加上
  `CREATE_NO_WINDOW` 與 `STARTUPINFO(SW_HIDE)`；同一次批次複核共用連線，不逐批拉起外部程式。

## 9. 視覺規範

### 9.1 色票

| 用途 | 深色 | 淺色 |
| --- | --- | --- |
| 視窗底色 | `#0C0F14` | `#F4F6FA` |
| 面板／表格底 | `#141922` | `#FFFFFF` |
| 浮層／按鈕 | `#1B2230` | `#EAEEF5` |
| 輸入框底 | `#0F141C` | `#FFFFFF` |
| 框線 | `#242C3A` | `#CBD4E1` |
| 淡框線 | `#1C2431` | `#DEE4ED` |
| 主文字 | `#E6EAF2` | `#1B2230` |
| 次文字 | `#93A0B4` | `#5A6678` |
| 弱文字 | `#6B7788` | `#8A94A4` |
| 強調藍 | `#4C8DFF` | `#2F6FE0` |

### 9.2 元件規則

- 字型堆疊：`Microsoft JhengHei UI`、`Segoe UI`、`Noto Sans TC`。
- 列內操作按鈕為低彩度線框，hover 才提高對比，避免搶過詞彙本身。
- 選取列以整列填色加細框線光棒標示，不用粗邊框。
- 表格 `ScrollPerPixel`，關閉 `StretchLastSection`，避免欄位被壓縮。
- 兩套 QSS 均明確覆蓋 `QAbstractScrollArea`、`QScrollBar` 縱向／橫向、`::handle`、
  `::add-line`／`::sub-line`、`QSplitter::handle` 的背景色與圓角；切換主題時主視窗、表格、側欄與
  AI 抽屜一併重套，無殘留舊色。

## 10. 目錄結構

```text
D:\AI\ChewingGuard\
├── ChewingGuard.bat        # 唯一啟動入口（pythonw + start，隱藏 CMD 黑窗）
├── pyproject.toml          # 版本 1.0.0
├── README.md               # 使用者說明
├── SPEC.md                 # 本文件
├── scripts/                # 假詞庫產生、注音表建置
├── tests/
│   ├── smoke.py            # 介面／流程冒煙（10 項）
│   └── smoke_core.py       # 底層回歸（12 項）
└── src/guard/
    ├── __main__.py         # 入口轉呼叫 guard.app.main()
    ├── app.py              # QSettings、視窗幾何還原與越界夾取
    ├── db/                 # 連線、讀寫、注音解碼、快照、保護清單
    ├── engine/             # 規則評分、斷句掃描、Undo 日誌、Ollama 批次、流程狀態機
    ├── platform/           # PIME 偵測與唯讀鎖
    └── ui/                 # 主視窗、表格模型、委派、主題、AI 抽屜
```

上表只列發佈內容。首次執行後會在工作目錄生成 `baseline.json`、`whitelist.json`、`undo_journal.jsonl`
與 `snapshots/`（含 `manifest.jsonl`），屬執行時產物，不隨版本發佈。

## 11. 驗收方式

```bat
.venv\Scripts\python.exe tests\smoke_core.py --db "%APPDATA%\PIME\chewing\chewing.sqlite3"
.venv\Scripts\python.exe tests\smoke.py
```

- `smoke_core.py`（12 項）：假詞庫載入耗時、注音解碼、後台圈選耗時、叢集分級、低頻雙字詞、
  評分分級互斥、自動儲存連刪、Undo 逐欄還原、`integrity_check`、真實詞庫唯讀讀取。
- `smoke.py`（10 項）：Baseline／Delta、四階段引導狀態機、視窗越界夾取、主畫面流程與落盤、
  右側 AI 面板收合不壓縮表格、逾時提示與調高逾時、深淺色主題切換、硬規格驗收
  （展開 AI 設定與長狀態文字前後 viewport 寬度變化、深色捲軸與分隔條非白、反選僅作用可見列、
  保護清單寫檔且不被圈選命中、①→④ 步驟高亮與三態文案、④ 計數與圈選數同步且 0 筆停用）、
  喚醒單次鎖與取消。

## 12. 已知限制

- 黑名單為自建附屬表、保護清單為獨立 JSON，新酷音原生不讀取；要真正阻擋誤學仍需搭配輸入法端設定。
- AI 複核預設關閉，只處理已圈選候選，全程不寫入 SQLite。
- PIME 沒有公開可靠的重載 API，程式僅嘗試結束 `PIMETextService.exe`，其餘提供手動指引。
- 注音解碼表以本機 libchewing 編碼為基準，換版本可能出現 `[RAW]`，需重跑建表腳本。
