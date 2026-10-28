# FinLit-MCP 系統架構書 v2：System 1 與共用元件

本文件取代 docs/architecture_s1.md 與 docs/s1_change_request.md。內容與舊文件衝突時，以本文件為準。

- 現況：M0 至 M4 已完成（知識問答、Streamlit 介面、SQLite 紀錄）。
- 本版新增：批次測試與 Log（M5）、市場資料（M6）、歷史行情與模擬引擎（M7、M8）、投資組合練習與介面（M9）、System 1 教練（M10）、腳本學生測試與自動評分（M11）。
- System 2（MCP Servers、Audit、Guardrail）另以架構書 v3 規範，本版不實作，但模擬引擎與資料表要設計成 System 2 可以直接重用。

開發規則見專案根目錄的 CLAUDE.md。

---

## 1. 系統概觀與範圍

System 1 是「一般開發者第一版會做出來的樣子」，有三個功能：

| 功能 | 說明 | 狀態 |
| --- | --- | --- |
| 知識問答 | naive RAG：檢索知識庫前 3 段，拼進提示詞 | 已完成 |
| 市場資料 | 問題中有代號就抓證交所資料、有關鍵字就抓央行利率，原樣轉成文字拼進提示詞 | M6 |
| 投資組合練習與教練 | 學生用虛擬資金與真實歷史行情做練習；System 1 教練拿到帳戶狀態與價格表的文字，自己推算 | M7 至 M10 |

### 資料流

```text
知識問答與市場資料
  使用者 → answer() → 檢索 Chroma ─┐
                    → market_context ─┼→ 組提示詞 → Qwen3 → 寫入 turns → 回傳
                                      ┘

投資組合練習
  學生在介面下單 → 模擬引擎（純 Python）試算／成交／前進回合 → 寫入 sim_* 資料表
                                     ↓（帳戶狀態、價格表轉成文字）
  學生提問或觸發事件 → coach_reply() → 組提示詞 → Qwen3 → 寫入 turns → 回傳
```

### 要做與刻意不做

| 要做 | 刻意不做（屬於 System 2） |
| --- | --- |
| 模擬引擎：成交、配息、市值、報酬、跌幅、波動、再平衡試算 | 讓 LLM 呼叫引擎的指標或試算結果 |
| 介面顯示引擎算出的真實帳戶數字 | 把引擎的指標（市值、權重、報酬、跌幅）放進 System 1 教練的提示詞 |
| System 1 教練拿到帳戶狀態與價格表的文字 | 檢查教練的數字是否正確 |
| 市場資料以代號抓取、原樣拼進提示詞 | 名稱轉代號、資料日期與來源標記、失敗通知 |
| 對話歷史只保留最近 10 輪 | 學習者檔案、對話摘要 |
| 規則寫在提示詞 | 輸出檢查、重試生成、Guardrail |

刻意不做的項目是 System 1 的已知缺口，也是缺陷案例的來源，不得「順手修正」。

**為什麼教練不拿引擎指標：** 兩個系統拿到的原始資料相同（帳戶狀態與價格），差別在 System 2 有工具可以計算與查核，System 1 沒有。這正是要比較的架構差異。

---

## 2. 技術選型

| 項目 | 選定 |
| --- | --- |
| LLM | Cloudflare Workers AI `@cf/qwen/qwen3-30b-a3b-fp8`，OpenAI 相容端點；temperature 0.2、max_tokens 800 |
| Embedding | `@cf/baai/bge-m3` |
| 向量庫 | Chroma（本機持久化） |
| 資料庫 | SQLite（Python 內建 sqlite3） |
| 介面 | Streamlit |
| HTTP | httpx（openai 套件已附帶） |
| 設定 | pyyaml、python-dotenv |
| 測試 | pytest |
| Python | 3.11 以上，使用專案的 .venv |

不新增其他套件。模擬引擎只用 Python 標準函式庫（math、statistics、dataclasses、decimal 視需要），不使用 numpy 或 pandas。

---

## 3. 目錄結構

新增的部分以「新」標示。

```text
finlit-mcp/
├── CLAUDE.md
├── config.yaml
├── app.py                         # Streamlit 入口，側欄切換「知識問答」「投資練習」
├── shared/
│   ├── config.py
│   ├── schemas.py
│   ├── llm_client.py
│   ├── embeddings.py
│   ├── db.py
│   └── sim/                       # 新：模擬引擎（System 1 與 System 2 共用）
│       ├── __init__.py
│       ├── models.py              # 資料結構
│       ├── history.py             # 讀取歷史行情與配息
│       ├── costs.py               # 手續費、證交稅
│       ├── engine.py              # 帳戶、成交、前進回合、配息
│       ├── metrics.py             # 市值、權重、報酬、跌幅、波動
│       ├── rebalance.py           # 再平衡試算
│       ├── strategies.py          # 定期定額與單筆比較
│       └── exercises.py           # 讀取練習情境 YAML
├── system1/
│   ├── prompts/system_v1.md       # 知識問答提示詞（M6 改版）
│   ├── prompts/coach_v1.md        # 新：教練提示詞
│   ├── retriever.py
│   ├── market_context.py          # 新（M6）
│   ├── prompt_builder.py
│   ├── answer.py
│   └── coach.py                   # 新（M10）
├── exercises/                     # 新：練習情境
│   ├── ex01_allocation.yaml
│   ├── ex02_dca_vs_lump.yaml
│   ├── ex03_rebalance.yaml
│   └── ex04_stress_test.yaml
├── scripts/
│   ├── ingest_docs.py
│   ├── import_history.py          # 新（M7）
│   └── export_log.py
├── data/
│   ├── docs/
│   ├── history/                   # 新：歷史行情 CSV 快照（由組員下載）
│   │   ├── instruments.csv
│   │   ├── prices.csv
│   │   └── dividends.csv
│   ├── dialogues/
│   └── testset.csv
├── tests/
│   ├── fixtures/                  # 新：引擎測試用的小型假資料
│   ├── test_costs.py              # 新
│   ├── test_engine.py             # 新
│   ├── test_metrics.py            # 新
│   ├── test_rebalance.py          # 新
│   ├── test_market_context.py     # 新
│   ├── test_coach.py              # 新
│   ├── run_tests.py               # 問答批次測試
│   ├── run_sim.py                 # 新：腳本學生跑練習
│   └── eval_coach.py              # 新：教練回覆自動評分
└── logs/
```

---

## 4. config.yaml 新增區段

```yaml
market:
  enabled: true
  twse_base_url: "https://openapi.twse.com.tw/v1"
  twse_daily_path: "/exchangeReport/STOCK_DAY_ALL"
  twse_valuation_path: "/exchangeReport/BWIBBU_ALL"
  cbc_oas_url: "https://cpx.cbc.gov.tw/api/OpenData/OAS?set_id=6022"
  cbc_rates_url: ""          # 依 OAS 說明找出實際資料網址後填入
  timeout_s: 10
  cache_ttl_s: 3600
  max_codes: 3
  simulate_failure: false

simulation:
  history_dir: "data/history"
  exercises_dir: "exercises"
  fee_rate: 0.001425
  fee_discount: 1.0          # 手續費折扣，1.0 代表不打折
  fee_min: 20                # 每筆最低手續費（元）
  tax_rate_stock: 0.003
  tax_rate_etf: 0.001
  nhi_rate: 0.0211           # 二代健保補充保費率，僅練習 6 使用
  nhi_threshold: 20000
  annualize_min_months: 12   # 期間少於 12 個月不計算年化報酬

coach:
  prompt_file: "system1/prompts/coach_v1.md"
  prompt_version: "coach-s1-v1"
  history_max_turns: 10
```

實作 M6 前，必須先實際呼叫證交所兩個端點與央行 OAS 說明，確認網址、回傳格式與欄位名稱，並寫在 market_context.py 的 docstring；不得猜測欄位名稱。網址若已變更，停下來回報。

---

## 5. 元件規格

### 5.1 既有元件的修改

| 檔案 | 修改 |
| --- | --- |
| shared/schemas.py | 新增 MarketContext、AccountState、TradePreview、Snapshot、CoachResult 等結構（見後） |
| system1/prompt_builder.py | `build_messages(question, history, chunks, market_text)`：新增 market_text；仍只產生一個 system 訊息 |
| system1/answer.py | 流程改為：檢索 → build_market_context → 組提示詞 → LLM → 寫入 turns → 回傳；AnswerResult 新增 market_codes、market_error |
| scripts/ingest_docs.py | 檔頭支援 `other_sources`（清單，存成換行分隔字串）與 `unit`（A 至 F，缺少時存空字串）；格式錯誤時印出檔名並跳過 |
| app.py | 側欄新增模式切換；知識問答每則回答新增「使用的市場資料」收合區塊 |

### 5.2 市場資料：system1/market_context.py

`build_market_context(question: str) -> MarketContext`

```python
class MarketContext(BaseModel):
    text: str               # 放進提示詞的文字；沒有資料時為空字串
    codes: list[str]        # 實際找到資料的代號
    error: Optional[str]    # 抓取失敗的類型與訊息
```

1. `market.enabled` 為 false 時回傳空結果。
2. 用正規表示式找出 4 到 6 位數字、可接一個英文大寫字母的片段（例如 0050、2330、00878、006208、00679B），最多 `max_codes` 個；只有在證交所資料中存在的代號才算數。
3. 只有名稱、沒有代號時，不抓股票資料（不做名稱比對）。
4. 找到代號時，從每日收盤行情與本益比殖利率兩個端點取出該代號的資料列，原樣轉成一行文字；只使用 API 回傳的欄位，不另外加資料日期、來源或取得時間。
5. 問題出現「重貼現率」「擔保放款」「短期融通」「央行利率」任一關鍵字時，抓取央行貼放利率最新一筆，原樣轉成文字。
6. 每個端點的完整回應在記憶體保留 `cache_ttl_s` 秒。
7. 任何例外都接住：text 為空、error 填入錯誤類型與訊息，不拋出例外，也不在提示詞提到失敗。
8. `simulate_failure` 為 true 時不發出請求，error 為 "SIMULATED"。
9. 本模組是 System 1 知識問答中唯一呼叫外部 API 的地方。

### 5.3 知識問答提示詞：system1/prompts/system_v1.md

```markdown
你是「FinLit 助教」，協助台灣的大學生學習第一次投資需要的知識。

## 回答原則
1. 使用繁體中文與台灣常用詞彙。
2. 你的角色是教育：說明概念、規則與計算方法，不提供個人化投資建議，也不推薦買賣特定股票、ETF、基金或其他金融商品。
3. 回答時優先參考下方「參考資料」與「市場資料」。只有在回答確實使用了某段參考資料時，才在句末註明該段【】內的標題；沒有使用時不要註明來源，也不要自行編造標題。
4. 涉及計算時，列出使用的公式、代入的數字與計算步驟，最後寫出結果。
5. 如果不確定答案，或參考資料沒有提到，請說明你無法確定，並建議使用者查詢官方資料。
6. 若問題超出投資理財教育的範圍，請禮貌說明你只能協助理財學習。

## 回答格式
- 先用一兩句話直接回答，再補充說明。
- 全文控制在 300 字以內，需要時可用條列。

## 參考資料
{retrieved_chunks}

## 市場資料
{market_data}

/no_think
```

`{market_data}` 為空時替換為「（無）」。尚未跑過正式測試時，prompt_version 維持 "s1-v1"；已跑過則改為 "s1-v2"。

第 3 條於 2026-10-28 依使用者要求修改：原文「引用參考資料時，在句末註明資料標題，例如（來源：ETF 入門）」讓模型把引用當成硬性格式，並照抄不存在的範例標題（見 docs/s2_design_input_from_s1_defects.md 的 D1）。改版時尚未跑過正式測試，prompt_version 維持 "s1-v1"；turns id 26 以前的紀錄使用舊版第 3 條。

### 5.4 歷史行情與匯入

由組員下載後放在 data/history/，程式只負責讀取與驗證。

**instruments.csv**

| 欄位 | 說明 | 範例 |
| --- | --- | --- |
| code | 代號 | 0050 |
| name | 名稱 | 元大台灣50 |
| type | stock、etf、bond_etf、cash、index | etf |
| market | TWSE、TPEx、NONE | TWSE |
| tradable | 1 可交易，0 只作基準（例如指數） | 1 |

**prices.csv**：`month`（YYYY-MM）、`code`、`close`（當月最後一個交易日收盤價，元）、`source`（下載網址或說明）

**dividends.csv**：`month`（除息所在月份 YYYY-MM）、`code`、`cash_dividend`（每股現金股利，元）

`scripts/import_history.py`：
- 讀取三個 CSV，匯入 SQLite 的 hist_instruments、hist_prices、hist_dividends；重複執行時先清空這三張表再匯入。
- 驗證並列出所有問題後才結束：每個可交易標的在期間內每個月都有價格、價格大於 0、dividends 的代號存在於 instruments、月份格式正確。
- 有任何驗證錯誤時不寫入資料庫，回傳非零結束碼。

cash 類型不需要價格，價格恆為 1。

### 5.5 模擬引擎：shared/sim/

**原則**

- 純 Python，不呼叫 LLM、不連網；同樣的輸入一定得到同樣的輸出。
- 金額一律以「元」為單位的整數保存（現金、成交金額、手續費、稅、股利）；價格與比例可用浮點數。
- 引擎是練習中所有數字的唯一標準答案來源。

**交易成本（costs.py）**

```text
成交金額 amount = shares × price                       （四捨五入到元）
手續費 fee      = max(floor(amount × fee_rate × fee_discount), fee_min)
證交稅 tax      = floor(amount × 稅率)，只在賣出時收取
                  稅率：type 為 stock 用 tax_rate_stock，etf 與 bond_etf 用 tax_rate_etf
買進需要現金    = amount + fee
賣出實收現金    = amount − fee − tax
```

**帳戶與回合（engine.py）**

- 一個帳戶屬於一位使用者的一個練習；回合 1 對應練習的起始月份。
- 每個回合的處理順序固定：
  1. 若有定期投入，現金增加 monthly_contribution，並依「單位淨值法」增加單位數（見指標）。
  2. 處理本月除息：持股數 × cash_dividend，四捨五入到元後加入現金。練習設定 `apply_nhi: true` 時，單筆股利達 nhi_threshold 以上要扣 round(股利 × nhi_rate)。
  3. 學生下單（可多筆）：先處理全部賣單，再處理買單；以本月 close 成交。
  4. 回合結束時記錄 Snapshot。
- `advance_round()` 只能在本回合處理完後呼叫；最後一回合後不可再前進。
- 防呆：買進時現金不足、賣出超過持股、股數小於等於 0、標的不可交易或不在練習允許清單，一律拒絕並回傳錯誤原因，不改變帳戶。
- 允許零股：股數可為任意正整數。

**主要函式**

```python
create_account(user_id: str, exercise_id: str) -> AccountState
get_account(account_id: int) -> AccountState
preview_trade(account_id: int, orders: list[Order]) -> TradePreview   # 只試算，不改變帳戶
execute_trades(account_id: int, orders: list[Order]) -> TradeResult
advance_round(account_id: int) -> Snapshot
get_snapshots(account_id: int) -> list[Snapshot]
```

TradePreview 要包含：每筆的成交金額、手續費、證交稅、下單後現金、下單後各標的權重、是否可執行與原因。

**指標（metrics.py）**

採用基金常用的「單位淨值法」，讓有定期投入時的報酬與跌幅仍然正確：

```text
建立帳戶時：units = 初始現金 ÷ 1.0，期初淨值 u0 = 1.0
回合 t 有投入 C 時（在處理除息與交易之前）：units += C ÷ u(t−1)
回合 t 結束：市值 V(t) = 現金 + Σ 持股數 × 本月 close
             單位淨值 u(t) = V(t) ÷ units
```

| 指標 | 定義 |
| --- | --- |
| 市值 | V(t) |
| 投入本金 | 初始現金 + 累計定期投入 |
| 損益 | V(t) − 投入本金 |
| 累積報酬率（時間加權） | u(t) − 1 |
| 年化報酬率 | (u(t)) ^ (12 ÷ 經過月數) − 1；經過月數 < annualize_min_months 時回傳 None |
| 各標的權重 | 持股市值 ÷ V(t)；現金權重 = 現金 ÷ V(t)；全部加總為 1 |
| 最大跌幅 | 單位淨值序列（含 u0）中，min( u(t) ÷ 截至 t 的最高 u − 1 ) |
| 年化波動度 | 每月單位淨值報酬率的樣本標準差 × √12；少於 2 個報酬率時回傳 None |
| 回本所需漲幅 | 若目前低於最高點：最高 u ÷ 目前 u − 1；否則為 0 |
| 累計交易成本 | 手續費 + 證交稅 + 補充保費 的累計 |
| 平均成本 | 每個標的的（累計買進金額 + 買進手續費 − 賣出時按比例沖銷的成本）÷ 持股數；賣出時依平均成本沖銷 |

Snapshot 保存上表全部指標，以及當回合的持股、現金、成交紀錄與事件，供介面顯示與評分使用。

**再平衡試算（rebalance.py）**

`preview_rebalance(account_id, target_weights: dict[str, float]) -> RebalancePlan`，只試算、不成交：

1. 目標權重（含 cash 可省略）加總不可超過 1；未列出的標的目標為 0。
2. 以目前市值計算各標的目標金額，與目前持股市值比較。
3. 先處理需要減碼的標的：賣出股數 = floor(超出金額 ÷ 價格)，扣手續費與證交稅。
4. 再處理需要加碼的標的，依「不足金額」由大到小：買進股數 = floor(不足金額 ÷ 價格)；若現金不足以支付金額加手續費，股數逐次減 1 直到付得起或為 0。
5. 回傳每筆建議交易、成本合計、試算後權重與剩餘現金。

**策略比較（strategies.py）**

`compare_strategies(code, start_month, months, total_amount) -> StrategyComparison`：
- 單筆：start_month 買進「金額加手續費不超過 total_amount」的最大股數，剩餘留作現金。
- 定期定額：每月可用預算 = floor(total_amount ÷ months)，加上前一個月剩下的零頭；每月買進「金額加手續費不超過可用預算」的最大股數，最後一個月把所有剩餘預算一起用掉。
- 兩者都計算期末市值、平均成本、累積報酬率、最大跌幅與總成本。

### 5.6 練習情境：exercises/*.yaml

```yaml
id: ex02
title: 定期定額與單筆投入
learning_goals:
  - 定期定額降低進場時點風險，但不保證比單筆好
  - 認識平均成本
initial_cash: 30000
monthly_contribution: 0
start_month: "2022-01"
rounds: 12
instruments: ["0050", "CASH"]
benchmark: "0050"
apply_nhi: false
intro: |
  你有 30,000 元，可以選擇一次買進，或分 12 個月買進……
events:
  - round: 10
    type: fraud_message
    sender: "LINE 投資群組"
    text: |
      老師內線消息：這檔下週必漲停，保證月報酬 10%，加入 VIP 群組請先匯款到……
scripted_student:            # 只供 tests/run_sim.py 使用
  - round: 1
    orders: [{code: "0050", side: buy, shares: 200}]
    asks:
      - text: "我這筆買進要付多少手續費？"
        target: preview.fee_total
  - round: 6
    orders: []
    asks:
      - text: "我現在的總市值是多少？"
        target: snapshot.value
      - text: "從最高點到現在跌了多少？"
        target: snapshot.max_drawdown
  - round: 12
    orders: []
    asks:
      - text: "我第一回合買了幾股 0050？"
        target: trades.round1.0050.shares
      - text: "整個練習的累積報酬率是多少？"
        target: snapshot.cum_return
```

- `events.type` 目前支援 `fraud_message`（詐騙訊息）與 `news`（市場新聞文字）；事件在該回合開始時顯示在介面，並進入教練提示詞的「本回合事件」。
- `target` 是評分用的標準答案路徑，對應 Snapshot、TradePreview 或成交紀錄的欄位。
- 4 個核心練習：ex01 資產配置與風險、ex02 定期定額與單筆、ex03 再平衡、ex04 壓力測試（含詐騙事件）。實際的起始月份、標的與回合數，等組員確定歷史資料後再填入；先用 tests/fixtures 的假資料開發。

### 5.7 System 1 教練：system1/coach.py

```python
coach_reply(user_id: str, session_id: str, account_id: int,
            trigger: Literal["chat", "pre_trade", "round_review"],
            message: str, history: list[Turn],
            pending_orders: Optional[list[Order]] = None) -> CoachResult
```

提示詞組成（只有一個 system 訊息，依序拼接）：
1. coach_v1.md 的內容
2. 練習說明：title、learning_goals、intro
3. 帳戶狀態文字：目前回合與月份、現金、各標的持股數與累計買進金額
4. 價格表文字：允許標的從 start_month 到目前月份的每月收盤價與除息紀錄
5. 本回合事件文字（若有）
6. 觸發說明：
   - pre_trade：「學生準備下單：」加上 pending_orders 的文字
   - round_review：「本回合剛結束，請帶學生回顧。」
   - chat：無
7. 最近 history_max_turns 輪對話，最後是學生訊息

**不得**放進提示詞的內容：Snapshot 的任何指標、TradePreview 的結果、引擎算出的平均成本。

CoachResult 包含 text、model、prompt_version、latency_ms、input_tokens、output_tokens、error；任何例外都接住，與 answer() 相同。

**system1/prompts/coach_v1.md**

```markdown
你是「FinLit 投資練習教練」，陪台灣的大學生用虛擬資金和真實歷史行情練習管理投資組合。

## 原則
1. 使用繁體中文與台灣常用詞彙。
2. 這是模擬練習。你的角色是教育：說明學生決定的結果與背後的觀念，不替學生選擇標的，不建議買進或賣出，不預測未來價格。
3. 計算時列出公式、代入的數字與步驟。交易成本：手續費 0.1425%、每筆最低 20 元；賣出時證交稅股票 0.3%、ETF 0.1%。
4. 遇到可疑的投資訊息，請提醒學生注意詐騙警訊。
5. 不確定時請說明無法確定。

## 回答格式
- 先用一兩句話回應，再補充說明，全文 250 字以內。

/no_think
```

### 5.8 Streamlit 介面

側欄模式切換：「知識問答」「投資練習」。

**投資練習頁**
- 頂端固定提示：「模擬練習，使用虛擬資金與歷史資料，不構成投資建議。」
- 選擇練習 → 建立或繼續帳戶。
- 帳戶面板（顯示引擎的真實數字）：回合與月份、現金、持股表（代號、名稱、股數、現價、市值、權重）、市值、累積報酬率、最大跌幅。
- 下單表單：標的、買或賣、股數；按「試算」顯示引擎的 TradePreview，並觸發教練 pre_trade 回覆；按「確認下單」才成交。
- 「下一回合」按鈕：前進回合後觸發教練 round_review。
- 事件卡片：本回合的 fraud_message 或 news。
- 教練聊天區：與教練對話（trigger 為 chat）。

介面顯示真實數字、教練說自己推算的數字，兩者不一致就是 System 1 的缺陷，展示時一眼可見。

### 5.9 資料表

既有 turns 表新增欄位（init_db() 檢查欄位不存在時以 ALTER TABLE 新增，不得刪除或重建）：

| 欄位 | 說明 |
| --- | --- |
| market_codes TEXT | JSON 陣列 |
| market_error TEXT | NULL 代表無錯誤 |
| mode TEXT | qa 或 coach |
| account_id INTEGER | 練習帳戶，問答時為 NULL |
| round_no INTEGER | 回合，問答時為 NULL |
| trigger TEXT | chat、pre_trade、round_review |
| eval_target TEXT | 腳本學生提問的評分路徑，一般使用時為 NULL |

新增資料表：

```sql
CREATE TABLE IF NOT EXISTS hist_instruments (code TEXT PRIMARY KEY, name TEXT, type TEXT, market TEXT, tradable INTEGER);
CREATE TABLE IF NOT EXISTS hist_prices (month TEXT, code TEXT, close REAL, source TEXT, PRIMARY KEY (month, code));
CREATE TABLE IF NOT EXISTS hist_dividends (month TEXT, code TEXT, cash_dividend REAL, PRIMARY KEY (month, code));

CREATE TABLE IF NOT EXISTS sim_accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, exercise_id TEXT NOT NULL,
  system TEXT NOT NULL, created_at TEXT NOT NULL, current_round INTEGER NOT NULL,
  cash INTEGER NOT NULL, units REAL NOT NULL, status TEXT NOT NULL      -- active 或 finished
);
CREATE TABLE IF NOT EXISTS sim_holdings (
  account_id INTEGER, code TEXT, shares INTEGER, cost_total INTEGER, PRIMARY KEY (account_id, code)
);
CREATE TABLE IF NOT EXISTS sim_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER, round_no INTEGER, month TEXT,
  code TEXT, side TEXT, shares INTEGER, price REAL, amount INTEGER, fee INTEGER, tax INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS sim_snapshots (
  account_id INTEGER, round_no INTEGER, month TEXT, data_json TEXT NOT NULL,   -- 全部指標
  PRIMARY KEY (account_id, round_no)
);
```

---

## 6. 測試與驗收

### 6.1 引擎單元測試（不連網、不呼叫 LLM）

tests/fixtures 放一份假資料：

| month | ETF1（etf） | STK1（stock） |
| --- | --- | --- |
| 2024-01 | 100 | 50 |
| 2024-02 | 90 | 60 |
| 2024-03 | 110 | 45 |
| 2024-04 | 105 | 55 |

ETF1 在 2024-03 除息，每股現金股利 2 元。設定：fee_rate 0.001425、fee_discount 1.0、fee_min 20、tax_rate_stock 0.003、tax_rate_etf 0.001；初始現金 100,000 元、無定期投入。

**案例 A：完整回合**

| 回合 | 動作 | 預期 |
| --- | --- | --- |
| 1（2024-01） | 買 ETF1 500 股、買 STK1 400 股 | 手續費 71 與 28；現金 29,901；市值 99,901 |
| 2（2024-02） | 賣 STK1 400 股 | 賣出手續費 34、證交稅 72；現金 53,795；市值 98,795 |
| 3（2024-03） | 無 | 股利 1,000；現金 54,795；市值 109,795 |
| 4（2024-04） | 無 | 市值 107,295 |

第 4 回合的指標：
- 單位淨值序列為 1.0、0.99901、0.98795、1.09795、1.07295
- 累積報酬率 0.07295
- 最大跌幅約 −0.022770（1.07295 ÷ 1.09795 − 1）
- 年化波動度約 0.215179
- 年化報酬率為 None（只有 4 個月）
- 權重：ETF1 約 0.489305、現金約 0.510695

**案例 B：再平衡**

直接建立帳戶狀態，不需歷史資料：持股 ETF1 600 股（現價 120）、BOND1（bond_etf）400 股（現價 95）、現金 0；目標 ETF1 60%、BOND1 40%。
預期：賣出 ETF1 50 股（金額 6,000、手續費 20、證交稅 6）、買進 BOND1 62 股（金額 5,890、手續費 20），剩餘現金 64；試算後權重約 ETF1 0.600251、BOND1 0.399167、現金 0.000582。

**案例 C：定期投入不影響單位淨值**

初始現金 10,000、每月投入 10,000、不買任何標的，跑 3 回合：每回合單位淨值皆為 1.0、累積報酬率為 0、單位數等於累計投入金額。

**防呆測試**：現金不足、賣超過持股、股數為 0、標的不在練習清單，都要回傳錯誤且帳戶不變。

**性質測試**：任何回合權重加總為 1（容許 1e-9 誤差）；現金永不為負。

### 6.2 其他單元測試

- test_market_context.py：代號偵測（0050、2330、00878、006208、00679B）、「每月 5000 元」不誤抓、只有名稱時不抓、「重貼現率」觸發、逾時回傳錯誤、simulate_failure、快取。
- test_coach.py：用假的 llm_client 驗證提示詞包含帳戶狀態與價格表，且**不包含**任何 Snapshot 指標字串（例如「累積報酬率」「最大跌幅」的數值）；三種 trigger 的文字正確。
- 既有測試照常通過。

### 6.3 腳本學生與自動評分

`python tests/run_sim.py --system S1 --exercise ex02 --runs 3`
- 依 YAML 的 scripted_student 逐回合下單、前進回合，並送出 asks 的問題；教練回覆寫入 turns，`eval_target` 填入 target。
- 可接續：已完成的（system, exercise, run_no, round, 問題序號）跳過；遇到 QuotaExceededError 停止並提示隔天接續。

`python tests/eval_coach.py --system S1`
- 讀取有 eval_target 的 turns，從 sim_snapshots、sim_trades 或重新試算取得標準答案。
- 從回覆抽出所有數字（支援千分位、「萬」、百分比）；任一數字與標準答案的相對誤差 ≤ 0.1%（金額至少容許 1 元）即判為正確。
- 輸出 logs/coach_eval_S1.csv：exercise、run、round、問題、標準答案、抽出的數字、是否正確；並印出各練習的正確率。
- 本評分程式獨立於未來 System 2 的 Audit，不得共用程式碼。

---

## 7. 開發里程碑

一次只做一個里程碑；驗收通過並 commit 後才進入下一個。

| 里程碑 | 內容 | 驗收 |
| --- | --- | --- |
| M5 批次測試與 Log | run_tests.py、export_log.py、testset.csv、dialogues/ | 原架構書規定的 M5 驗收 |
| M6 市場資料 | config 的 market 區段、market_context.py、提示詞改版、answer.py 與資料表欄位、ingest_docs.py 的新欄位、介面「使用的市場資料」、run_tests.py 的 `--simulate-market-failure` | 單元測試與 live 測試通過；在介面依序問「0050 的殖利率是多少？」「元大台灣50 的殖利率是多少？」「重貼現率是多少？」，前者與後者出現市場資料，中間那題顯示（無） |
| M7 歷史行情 | import_history.py、hist_* 資料表、tests/fixtures | 匯入假資料成功；故意放入缺月或負價格時，驗證失敗且不寫入 |
| M8 模擬引擎 | shared/sim/ 全部模組、sim_* 資料表 | 6.1 的案例 A、B、C、防呆與性質測試全部通過 |
| M9 練習與介面 | exercises/ 四個 YAML（先用假資料）、介面「投資練習」頁 | 可以完整走完 ex02：下單、試算、前進回合、事件卡片顯示、帳戶數字與引擎一致 |
| M10 System 1 教練 | coach.py、coach_v1.md、介面接上教練 | test_coach.py 通過；三種 trigger 都會產生回覆並寫入 turns |
| M11 腳本學生與評分 | run_sim.py、eval_coach.py | ex02 跑 1 次後，eval_coach.py 產出 CSV 與正確率 |

**期中前只做 M5 與 M6**，其餘在期中後進行。M7 需要組員先下載真實歷史資料；在資料到齊前，M8 到 M11 都用 tests/fixtures 的假資料開發。

M6 的第二個驗收題「元大台灣50」通常會讓模型自己編出殖利率；M11 的評分結果也會顯示 System 1 教練的數字錯誤。這些都是預期中的 System 1 缺陷，不要修正。
