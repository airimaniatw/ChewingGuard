# ChewingGuard V1.0

新酷音（Windows PIME / libchewing）本機詞庫治理工作台。單一版本，治理 `%APPDATA%\PIME\chewing\chewing.sqlite3` 的 `userphrase_v1` 表，提供規則圈選、批次刪除、黑名單、保護清單、寫入前自動快照、完整 Undo/Redo，以及（選用）本機 Ollama 語意複核。

## 介面預覽

![主介面：7 欄詞庫表格、右側 ①→④ 治理流程與底部狀態列](assets/readme/screenshot_01.jpg)

## 安裝與啟動

- 需求：Python 3.12+；可選 Ollama 依賴：`pip install -e ".[ollama]"`
- 啟動：雙擊 `ChewingGuard.bat`（以 `pythonw.exe` + `start ""` 脫離終端機，不彈 CMD 黑窗），或執行 `.venv\Scripts\python.exe -m guard`
- 視窗與安全區：記錄大小、位置與欄寬於 QSettings；越界自動夾回主螢幕可用區

## 核心功能與介面

- **主表格（7 欄）**：詞彙、注音（`phone_0..phone_10` 查表，未命中 `[RAW:0xXXXX]`）、頻率（`user_freq`）、字數、時鐘（邏輯時鐘 `time` 原始值，降冪為最新）、狀態（含 `●` 已圈選、AI 標記、受保護）、單詞操作（刪除／加黑名單；白名單於右側面板「加入保護」操作，不佔列寬）。採 `QAbstractTableModel` 虛擬化與獨立水平捲軸。
- **右側面板（①→④）**：① 載入／建立基準 → ② 一鍵圈選斷句碎片 → ④ 批次刪除 → 儲存寫入；③ AI 複核為選用且不搶亮。支援「只看已圈選」、僅作用於可見列的「反選」、清除圈選與收合式 AI 設定。
- **快捷鍵**：`Ctrl+Z` 復原、`Ctrl+Y`／`Ctrl+Shift+Z` 重做、`Delete` 刪除、`F3`／`Shift+F3` 巡檢、`Ctrl+=`/`Ctrl+-`/`Ctrl+0` 字級、`Ctrl+S` 寫入。

## 資料庫與保護邊界

- 僅寫入 `userphrase_v1`；靜態詞庫 `dictionary.dat`、`tsi.dat` 不讀不寫。
- 每次寫入前自動建立快照至 `snapshots/`（附 `manifest.jsonl`），刪除記錄寫入 `undo_journal.jsonl`。
- 「刪＋黑名單」寫入附屬表 `guard_blacklist_v1`（Undo 同步撤銷）；保護清單以 `whitelist.json` 為準（可由 `CHEWINGGUARD_WHITELIST` 覆寫），libchewing 原生不讀取兩者。

## AI 複核（選用）

- 預設關閉，僅對已圈選候選分批送本機 Ollama（預設 `http://127.0.0.1:11434`，只認原生 `/api/tags`），依（詞彙＋注音）快取，單批上限 20 筆，不直接寫入 SQLite。
- 喚醒採單次鎖＋60 秒冷卻，Windows 子程序統一 `CREATE_NO_WINDOW` 與 `STARTUPINFO(SW_HIDE)`。

## 驗收與已知限制

- 測試：`tests\smoke_core.py`（12 項）與 `tests\smoke.py`（10 項），皆於暫存假詞庫執行。
- 限制：PIME 無公開重載 API，僅嘗試結束 `PIMETextService.exe`；唯讀鎖依賴 Windows 檔案屬性；換用不同編碼詞庫出現 `[RAW]` 需重跑 `scripts\build_phone_table.py`。

## 版本紀錄

- 詳見 [CHANGELOG.md](CHANGELOG.md)。
