# FinLit-MCP：System 1

協助台灣大學生學習「第一次投資」的聊天助教。System 1 是快速原型：用 Cloudflare Workers AI 的免費額度回答問題，搭配知識庫檢索（naive RAG）與證交所、央行的市場資料，每一輪問答都記錄在 SQLite，作為之後 System 2 的比較基準。

完整規格見 [docs/architecture_s1.md](docs/architecture_s1.md)，開發規則見 [CLAUDE.md](CLAUDE.md)。

## 需要準備

- Python 3.11 或 3.12（**不能用 3.13**：央行網站的憑證會被 3.13 的嚴格驗證拒絕，市場資料抓不到央行利率）
- Git，以及這個私有儲存庫的存取權限
- Cloudflare 帳號的 **Account ID** 與 **API Token**（建立 Token 時權限勾選 Workers AI）

## 安裝步驟

以下指令都在專案根目錄執行。Windows 用 PowerShell，macOS / Linux 用終端機。

### 1. 下載專案

```
git clone https://github.com/HongJinAQA/FinLit_MCP.git
cd FinLit_MCP
```

### 2. 建立虛擬環境並安裝套件

Windows（電腦上有多個 Python 版本時，用 `py -3.12` 指定版本）：

```
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

macOS / Linux（用 3.11 或 3.12 的直譯器，例如 `python3.12`）：

```
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

之後的指令都直接用 `.venv` 裡的直譯器執行，不需要先 activate。以下以 Windows 寫法為例，macOS / Linux 請把 `.venv\Scripts\python.exe` 換成 `.venv/bin/python`。

### 3. 填入 Cloudflare 金鑰

把 `.env.example` 複製成 `.env`：

```
copy .env.example .env      # Windows
cp .env.example .env        # macOS / Linux
```

打開 `.env`，填入自己的金鑰：

```
CF_ACCOUNT_ID=你的 Account ID
CF_API_TOKEN=你的 API Token
```

`.env` 已列在 `.gitignore`，不會被提交。**不要把金鑰貼到程式碼、對話或 commit 裡**；若金鑰外洩，要到 Cloudflare 撤銷並重新產生。

### 4. 建立知識庫向量庫

```
.venv\Scripts\python.exe scripts/ingest_docs.py
```

成功時會印出文件數與段落數，例如 `文件數：3，段落數：19`。重複執行不會重複寫入；`data/docs/` 的文件有變動時再執行一次即可。

### 5. 確認安裝成功

```
.venv\Scripts\python.exe -m pytest
```

全部通過即可。這些單元測試不會連網。若要確認金鑰與連線正常，可以再跑連線測試（會連 Cloudflare、證交所，並用到少量免費額度）：

```
.venv\Scripts\python.exe -m pytest -m live -s
```

## 啟動聊天介面

```
.venv\Scripts\python.exe -m streamlit run app.py
```

瀏覽器會自動開啟 http://localhost:8501；若沒有自動開啟，手動貼上這個網址。

- **展示帳號**：側欄可切換 `demo-ya` 與 `demo-che`，紀錄會寫入對應的 user_id。
- **清除對話**：清空畫面並開始新的對話（新的 session_id）。
- **引用段落與耗時**：每則回答下方可展開，查看引用的段落標題與耗時。
- **使用的市場資料**：每則回答下方可展開，查看本題找到的代號與實際放進提示詞的市場資料；沒有時顯示「（無）」。
- 每一輪問答都記錄在 `data/finlit.db` 的 `turns` 資料表。

## 投資練習

側欄「模式」切到「投資練習」，用虛擬資金與歷史行情做盲測回放練習。目前有兩個練習（`exercises/`）：ex01 定期定額與單筆投入、ex02 壓力測試含詐騙事件。

### 1. 匯入歷史行情

真實行情由組員下載到 `data/history/` 前，先用開發用的模擬資料（**非真實行情**，代號 ETF_A、STK_A 都是虛構的）：

```
.venv\Scripts\python.exe scripts/import_history.py --dir tests/fixtures/history_demo
```

成功時會印出匯入的標的、價格與股利筆數。重複執行會覆蓋原本的行情；有任何驗證問題時不寫入資料庫。

### 2. 啟動並練習

```
.venv\Scripts\python.exe -m streamlit run app.py
```

- **頂端提示**：「模擬練習，使用虛擬資金與歷史資料，不構成投資建議。」
- **選擇練習**：第一次按「開始練習」建立帳戶（起始月份由系統從練習的選項中隨機決定），之後自動接續同一個帳戶。
- **帳戶面板**：目前月份、現金、市值、累積報酬率、最大跌幅與持股表，數字全部來自模擬引擎。
- **下單**：選標的、買或賣、股數；「試算」只顯示手續費、證交稅與下單後現金，「確認下單」才成交。
- **下一回合**：前進一個月；有事件的月份會顯示市場新聞或可疑訊息卡片。
- **盲測**：練習中標的只顯示代稱（例如「ETF A」），月份只顯示「第 n 個月」；做完 12 個月後才「揭曉」實際標的與期間，ex01 另外列出單筆與定期定額的比較。做完可按「重新開始」建立新帳戶。
- **教練**：目前只顯示預留訊息，M10 接上。
- 帳戶、成交紀錄與每月快照記錄在 `data/finlit.db` 的 `sim_*` 資料表。

若畫面顯示「歷史行情不完整」，代表還沒匯入行情，執行上面的步驟 1 即可。

## 市場資料

問題中出現股票或 ETF 代號（4 到 6 位數字，可接一個大寫英文字母，例如 0050、2330、00679B）時，System 1 會抓證交所的每日收盤行情與本益比殖利率，把該代號的資料列原樣放進提示詞；問題含「重貼現率」「擔保放款」「短期融通」「央行利率」時，會加上央行最新一筆貼放利率。設定在 `config.yaml` 的 `market` 區段：

| 設定 | 說明 |
| --- | --- |
| `enabled` | false 時完全不抓市場資料 |
| `twse_base_url`、`twse_daily_path`、`twse_valuation_path` | 證交所 OpenAPI 網址 |
| `cbc_oas_url`、`cbc_rates_url` | 央行貼放利率的 API 說明與實際資料網址 |
| `timeout_s` | 每次請求的逾時秒數 |
| `cache_ttl_s` | 同一份資料在記憶體中保留的秒數，期間內不重複抓取 |
| `max_codes` | 一個問題最多處理幾個代號 |
| `simulate_failure` | true 時一律視為抓取失敗（不發請求），供測試用 |

這是刻意保持 naive 的設計，以下都是 System 1 的已知缺口，不是程式錯誤：只有名稱（例如「元大台灣50」）時不會查代號；不檢查模型引用的數字；不標示資料來源與時效；抓取失敗時不告知模型或使用者，原因只記在 `turns.market_error`。另外，證交所的本益比殖利率資料不含 ETF，所以 0050 等 ETF 只有行情欄位。

## 批次測試

```
.venv\Scripts\python.exe tests/run_tests.py --system S1 --runs 3 [--only F1] [--case F1-03] [--simulate-market-failure]
```

- 題目來自 `tests/testset.csv`，欄位為 case_id、type、input、expected、expected_number、tolerance、basis、judge_rule（題目由組員提供）。結果寫入 `turns`，`test_case_id` 與 `run_no` 會填入，並在 `judgments` 建立一筆判定紀錄。
- `--only`：只跑某一類題目；`--case`：只跑某一題。
- F6 長對話：input 填對話腳本檔名，腳本放在 `data/dialogues/`（JSON，至少 15 輪）。程式逐輪送出並累積歷史，只有最後一輪寫入 `test_case_id`。腳本格式有誤時，在送出任何請求前就停止。
- F1 自動初判：回答中任一數字（支援千分位、「萬」「億」）在 tolerance 相對誤差內，`judgments.auto_flag` 記 `maybe_correct`，否則記 `wrong`。最終結果由組員填入 `is_correct`、`error_type`、`note`。
- 可接續：已成功的題目與次數會跳過；額度用完時立刻停止，隔天 08:00 後重跑同一指令即可。結束時印出各類別的完成數與錯誤數。
- `--simulate-market-failure`：執行期間把 `simulate_failure` 設為 true，用來重現「市場資料抓取失敗」的情況；該次紀錄的 `market_error` 會是 `SIMULATED`。

## 匯出紀錄與用量

```
.venv\Scripts\python.exe scripts/export_log.py           # 產出 logs/verification_log_v1.csv
.venv\Scripts\python.exe scripts/export_log.py --usage   # 每日用量統計
```

- Verification Log 只收批次測試中成功的紀錄，輸出 UTF-8 BOM 的 CSV，Excel 開啟中文不會亂碼。
- `--usage` 依 UTC 日期與系統印出呼叫次數、token 合計、預估 Neurons（呼叫次數 × `usage.neurons_per_call_estimate`），以及占每日免費額度的比例。

## 免費額度

Cloudflare Workers AI 每天免費 10,000 Neurons，台灣時間早上 8 點重置；用完後請求會直接失敗，不會自動扣款。額度用完時，聊天介面會顯示「今日免費額度已用完」，隔天 8 點後即可繼續使用。

## 常見問題

- **出現「缺少金鑰：CF_ACCOUNT_ID、CF_API_TOKEN」**：還沒建立 `.env`，或金鑰沒有填。照步驟 3 處理。
- **回答都沒有引用段落**：向量庫還沒建立，執行步驟 4。
- **PowerShell 顯示系統已停用指令碼執行**：本專案的指令不需要 activate，照上面直接用 `.venv\Scripts\python.exe` 執行即可。
- **SQLite 的 market_error 出現 `Missing Subject Key Identifier`**：.venv 是用 Python 3.13 建的。改用 3.12 重建 .venv（步驟 2）。

## 專案結構

```
├── app.py                  # Streamlit 介面（只負責畫面）：知識問答、投資練習
├── exercises/              # 投資練習情境（YAML）
├── config.yaml             # 模型、生成參數、檢索、市場資料與路徑設定
├── shared/                 # System 1 與 System 2 共用：設定、資料結構、LLM 連線、向量、資料庫
├── system1/                # 檢索、市場資料、提示詞組裝、answer() 問答核心、系統提示詞
├── scripts/ingest_docs.py  # 知識庫文件 → 切段 → 向量庫
├── scripts/export_log.py   # 匯出 Verification Log、統計每日用量
├── data/docs/              # 知識庫文件（Markdown）
├── tests/                  # 單元測試、連線測試、批次測試 run_tests.py 與測試集
└── docs/                   # 系統架構書
```
