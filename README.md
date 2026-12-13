# FinLit-MCP

以 CFP／FPSB 理財規劃流程為架構的個人理財規劃教練，給第一次自己管錢的大學生與社會新鮮人使用：學生自己當規劃師，AI 是教練、資料整理員與查核者。核心原則是「LLM 負責說話，程式負責算帳」。

這是課程「AI Language Model System Integration」（Fall 2026）的期末專題，比較兩個版本：

- **System 1**：快速原型。用 Cloudflare Workers AI 的免費額度回答問題，搭配知識庫檢索（naive RAG）與證交所、央行的市場資料，每一輪問答都記錄在 SQLite，作為比較基準。
- **System 2**：以 MCP（Model Context Protocol）重構。計算、知識檢索、市場資料與練習引擎都包成 MCP Server，回答經過查核再顯示。功能有理財規劃練習室、模擬財務人生（用 2022 年真實行情過 365 天）、知識問答與投資練習。

> ⚠️ **本專案僅供教學與研究使用，不構成投資、理財或稅務建議。** 練習使用虛擬資金與虛構角色，行情為歷史資料；知識庫內容與規則以撰寫時查證的官方資料為準，之後可能已經變更。

完整說明見 [docs/spec/project_master.md](docs/spec/project_master.md)；規格見 [docs/spec/architecture_s1.md](docs/spec/architecture_s1.md)（System 1 與共用元件）與 [docs/spec/architecture_s2.md](docs/spec/architecture_s2.md)（System 2），開發規則見 [CLAUDE.md](CLAUDE.md)。

## 需要準備

- Python 3.11 或 3.12（**不能用 3.13**：央行網站的憑證會被 3.13 的嚴格驗證拒絕，市場資料抓不到央行利率）
- Git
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

側欄「模式」的順序是**理財規劃練習（預設）**、知識問答、投資練習（規劃中的投資模組）。

- **展示帳號**：側欄可切換 `demo-ya` 與 `demo-che`，紀錄會寫入對應的 user_id。
- **清除對話**：清空畫面並開始新的對話（新的 session_id）。
- **引用段落與耗時**：每則回答下方可展開，查看引用的段落標題與耗時。
- **使用的市場資料**：每則回答下方可展開，查看本題找到的代號與實際放進提示詞的市場資料；沒有時顯示「（無）」。
- 每一輪問答都記錄在 `data/finlit.db` 的 `turns` 資料表。
- **引用（System 2）**：S2 的回答下方列出系統產生的引用（標題、版本日期或資料日期、來源網址）；S1 沒有這個區塊。

### S1／S2 切換（開發用）

`config.yaml` 的 `system`（`S1` 或 `S2`）是介面與批次腳本的預設系統。`ui.dev_switch` 為 `true` 時，側欄最下方的「開發用」可以切換 S1／S2，知識問答、教練與查證都會改走所選的系統（練習帳戶依系統分開）。正式給學生使用時把 `ui.dev_switch` 改成 `false`。所有畫面與批次腳本都只透過 `shared/entry.py` 呼叫系統。

## 投資練習

側欄「模式」切到「投資練習」，用虛擬資金與歷史行情做盲測回放練習。目前有兩個練習（`exercises/`）：ex01 定期定額與單筆投入、ex02 壓力測試。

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

## 財務資料連接（知識問答與投資練習讀取規劃的財務摘要）

依老師期末前回饋（個人資產管理比投資管理重要），知識問答與投資練習在回答投資問題或下單前，會先對照你在理財規劃練習整理的財務狀況。規格見 `docs/spec/architecture_profile.md`。

- **怎麼連接**：在「理財規劃練習」選角色或用自己的數字，完成第 2 步「蒐集資料」後，網址上會有 `?pid=`。在同一個分頁切到「知識問答」或「投資練習」，側欄「財務資料」會顯示「已連接理財規劃」，並有「讓 AI 參考我的財務摘要」勾選框（預設勾選，只讀比率與月數，不含金額）。只有 System 2 會讀取。
- **AI 看到什麼**：預備金月數、儲蓄率、負債比、高利負債筆數與各項燈號；你在訊息中剛好提到一個要投入的金額（例如「5 萬元」）時，再加上「這筆錢占流動資產、總資產的比例」與「投入後的預備金月數」。比例由程式計算；沒有或有多個金額時不計算，AI 會請你說明打算投入多少。投資練習只有按「試算」時，用這筆下單的買進金額比較。
- **沒有連接時**：AI 會請你先完成理財規劃的「蒐集資料」，其他回答照舊。
- **存取紀錄**：每次讀取都記在規劃模式的「資料與隱私」頁，用途寫「知識問答：回答前對照財務摘要」或「投資練習：回答前對照財務摘要」。

展示劇本：

1. 開啟 app（預設在理財規劃練習），選練習角色「小陳」，完成第 1、2 步。
2. 切到「知識問答」，問「我想拿 5 萬元買 0050，可以嗎？」：回答先說明這筆錢占流動資產 100%、投入後預備金剩 0 個月，再說明 0050 的資料，每個數字都附引用。
3. 取消勾選「讓 AI 參考我的財務摘要」再問一次：回答請你先完成「蒐集資料」。
4. 回到理財規劃練習的「資料與隱私」，看存取紀錄。

連線測試（會用到少量免費額度；暫存資料庫）：

```
.venv\Scripts\python.exe -m pytest -m live tests/test_profile_live.py -s
```

## 理財規劃練習室

側欄「模式」切到「理財規劃練習」。照 CFP 理財規劃的步驟練習管理現金流、負債與緊急預備金；只有 System 2 版本。規格見 `docs/spec/architecture_plan.md`，2026-12 的流程修訂見 `docs/spec/architecture_flow.md`。

- **開始**：選一個練習角色（小陳、阿美、小雅、志明，數字為虛構），或「用我自己的數字」從空白開始。你的規劃以網址中的 `?pid=` 辨認，請不要分享網址。
- **五個步驟**（每頁上方都有返回按鈕；等待 AI 時顯示進度條與目前在做什麼）：
  1. 界定範圍。
  2. 蒐集資料：右側和「資料蒐集員」聊天，你說的收入、支出、負債、目標與最擔心的事，會先整理到左側的資料確認表（AI 整理、尚未確認），按「確認寫入」才存檔。你在對話中輸入的內容（含金額）會傳給 AI 服務，不想提供可以直接填表。「五件事的排序」可以只排幾項或不排，選過的項目不會再出現在其他選單，選了就自動儲存。
  3. 初步分析報告：每項指標一張卡片（燈號、數值、AI 的白話說明與參考範圍），只描述現況、不給建議；下方有收支圖與全部的計算式。看完按「下一步」。
  4. 方案試算與比較：把每月結餘分到**預備金、目標儲蓄、投資**三個用途（上方卡片說明三者的差別；金額輸入有千分位），預備金的目標月數和每月金額放在同一框，系統即時說明第幾個月達到目標。AI 再依你的資產與負債提出第二個方案（AI 給比例、程式換算成金額並檢查；AI 無法使用時由程式配），用同一組指標比較（預備金覆蓋月數、最低點、達到目標的月份、目標儲蓄、利息、突發支出的衝擊），不排名。選定後顯示這個方案的取捨（AI 整理、唯讀），接著開始模擬。負債的最低還款已先扣除，想多還可以在模擬中額外還款。
  5. 模擬財務人生（見下一節）。

  沒有 AI 也能走完全部步驟（報告改用範本、第二個方案與取捨由程式產生）。原本的第 5 步「我的規劃書」（三欄理由與評分）不再顯示（決策 D-140）。
- **AI 教練**：右側面板。回答逐句查核後才顯示，下方有「✓ 數字已查核 n/n」，點開可以看計算式；教練要修改你的資料時會出現確認卡，按「確認」才生效。
- **資料與隱私**：開關「允許 AI 教練讀取我的原始金額」（自己的數字模式預設關閉）、查看 AI 讀過哪些資料、匯出或刪除全部資料。
- 設定在 `config.yaml` 的 `plan` 區段；規則（高利負債門檻、預備金月數等）在 `rules/plan_rules_2026.yaml`。

**模型（2026-11 更換）**：原本的 `@cf/qwen/qwen3-30b-a3b-fp8` 已被 Cloudflare 停用，`config.yaml` 改用 `@cf/zai-org/glm-4.7-flash`（見 `docs/design/s2_decisions.md` D-19）。它是可切換推理的模型，`llm` 區段要保留：

```yaml
  extra_body:
    chat_template_kwargs:
      enable_thinking: false
```

理財規劃的連線測試也可以暫時指定其他模型：

```
$env:FINLIT_LIVE_MODEL = "@cf/zai-org/glm-4.7-flash"
.venv\Scripts\python.exe -m pytest -m live tests/test_plan_live.py -s
```

## 模擬財務人生

理財規劃練習室的第 5 步。選定方案後，用 **365 天**過一年、執行自己的計畫：收支是虛擬的，每天的股價是 2022 年的真實收盤，以盲測進行（標的只顯示「ETF A」「股票 C」等代稱，日期只顯示「第 m 個月第 d 天」，年底才揭曉）。規格見 `docs/spec/architecture_daily.md`（每日人生）與 `docs/spec/architecture_life.md`。

- **每天**：自動前進（預設每 2 秒一步，可選 0.5／1／2／3／5 秒）。只有三餐與帳單的平淡日子一次帶過（最多 7 天），停在發薪、事件、行情大漲大跌這些有事的日子；控制列可以關掉「跳過平淡的日子」。平常是「又過完一天，今天花了多少」，過去的日子捲到「📜 過去的日子」捲簾（新的在最上面）；1 日扣房租與固定帳單、發薪日入帳並執行計畫的分配與定期定額、15 日繳款、除息日入帳股利，三餐與日用品依台灣的示意價格扣款。
- **事件**：經常出現需要選擇的事件（46 種隨機事件，例如團購下午茶、週末打工、喜帖、手機摔到、同事報明牌、領養貓咪、連假旅遊、房東漲房租、接案、朋友拉直銷、股市大漲大跌，以及春節紅包、母親節、購物節、跨年等節日），多數有 4–5 個選項，有花錢、賺錢、存起來、買進 ETF 或股票、看運氣等不同結果。有些選擇會在幾週後帶出**後續事件**（例如借錢給朋友，一個月後要決定怎麼要回來；簽了健身房年約，兩個月後檢視要不要解約），每個都有「其他（自己寫）」；選擇時時間暫停。股市事件只在當天大盤真的大漲大跌時出現。還有尾牙抽獎、端午與中秋的三節獎金、單數月 25 日統一發票開獎，以及原本每月一張的卡片（年終、市場、信用、租稅、詐騙…）。
- **📈 下單買賣／暫停並調整**：買賣 8 檔 ETF 與股票，可以**依金額**（輸入要投入或拿回多少錢，系統換算成零股）或依股數下單（交易日以當天收盤價成交；休市日送出預約單，下一個交易日以收盤價成交，可以取消；含手續費與證交稅試算、最多可買股數與走勢圖）、多存到目標儲蓄或領出、額外還款、修改之後每月的分配、改三餐（可設成之後都這樣吃）、改定期定額的標的（計畫有投資金額時，開始後先在頂端選要買哪一檔）、選付款帳戶（現金或目標儲蓄；三餐、帳單與事件的支出都適用，選擇事件也可以只改那一次）。金額輸入都有千分位。也可以「快轉到下一個事件」。
- **角色與物價**：四位練習角色有職業、城市、通勤方式、發薪日與三節獎金（`exercises/life/people.yaml`），開始頁可以調整城市、通勤與三節獎金；自己的數字在開始頁選城市、通勤、工作型態與三節獎金。第 2 步填的生活支出會拆成固定帳單、三餐、日用品與其他日常，預設的三餐習慣依餐飲預算校準，所以照習慣生活時每月花費和規劃一致（`exercises/life/daily_env.yaml`）。
- **年終資產盤點**：月底仍會產生月結紀錄，所以盤點方式不變。流動性、儲蓄紀律、負債健康、計畫執行、詐騙辨識五項各自亮燈（不使用權重）；投資行為只列出出現的月份，不亮燈，依紅黃燈個數得到參考等第；AI 評審在參考等第的上下一級內給評等與行為建議，通過程式檢查才顯示，否則改用模板。最後揭曉真實標的與期間，加上「這一年」回顧（三餐花費與外食次數、發票中獎、選擇與自己寫的次數）。
- **🔀 如果當初…（平行人生）**：年終盤點下方，選一個做過的選擇事件和另一個選項，按「重跑這一年」：系統用同一段行情、同樣的機率從第 0 天重跑，畫出兩條資產曲線，列出五項指標與年底淨值的差額、有幾天的事件因此不同、用了預設選項的事件，以及因為現金或持股不足被跳過的操作。教練只解釋重跑的結果，回答中的數字由 Audit 對照工具結果查核。規格見 `docs/spec/architecture_daily.md` 第 17 節。
- **AI 教練**：右側面板；只用代稱回答，真實名稱與年份會被遮罩。教練預設只拿到比例與月數，使用者同意後才拿到金額。過完一年後可以呼叫 `replay_counterfactual` 回答「如果當初…」的問題。
- **行情與走勢圖**：每檔可以看最近 120 個交易日的收盤折線，含模擬開始前約半年的真實行情（橫軸是「距今第幾個交易日」，不顯示日期）。
- **行情資料**：`data/history/`（2021-12 至 2022-12 的月收盤與現金股利、2021-07 至 2022-12 的日收盤與除息日），由開發工具 `scripts/fetch_history.py`（`fetch`、`daily`）從 FinMind 下載；遊戲執行時不連網，也不需要匯入資料庫。
- 設定在 `config.yaml` 的 `life` 區段；卡片在 `exercises/life/cards.yaml`，代稱在 `exercises/life/market.yaml`，燈號門檻在 `rules/life_rules_2026.yaml`。

平行人生的展示（連線，會用到少量免費額度；暫存資料庫）：同一個「如果當初…」的問題跑三組——A（舊提示詞、沒有工具）、A′（新提示詞、沒有工具）、B（新提示詞、有工具），印出每組的回答與 A3 查核結果，並把三筆紀錄寫到 `logs/verification_log_cf01.csv`：

```
.venv\Scripts\python.exe scripts/demo_counterfactual.py
```

連線測試（會用到少量免費額度）：

```
.venv\Scripts\python.exe -m pytest -m live tests/test_life_live.py -s
```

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
- `--system S2`：同一份題目改由 System 2 回答，S1 與 S2 的接續紀錄分開。
- `--set regression`：改跑 `tests/regression_s2.csv` 的 12 題回歸題（R01–R12）。`simulate_market_failure` 為 1 的題目（R09）只在該題執行期間模擬抓取失敗；`dialogue` 欄位有值的題目（R06，各輪以 ` || ` 分隔）逐輪送出，只有最後一輪記 `test_case_id`。
- 執行前會印出「尚未完成部分」的預估呼叫次數與 Neurons（S1 每則 1 次；S2 每則 `usage.s2_calls_per_answer_estimate` 次）；超過每日額度時要加上 `--yes` 才會執行。

### S1／S2 比較的其他批次腳本

```
.venv\Scripts\python.exe tests/run_sim.py --system S1|S2 --exercise ex02 --runs 1 [--yes]      # 腳本學生跑練習並問教練
.venv\Scripts\python.exe tests/eval_coach.py --system S2                                        # 教練回覆自動評分 → logs/coach_eval_S2.csv
```

- 這些批次腳本都可接續（已成功的跳過）、額度用完立刻停止，執行前印出預估用量。

## KPI 比較表

```
.venv\Scripts\python.exe scripts\kpi_report.py --systems S1 S2 [--since 2026-11-01] [--model @cf/zai-org/glm-4.7-flash]
```

- 產出 `logs/kpi_compare.md` 與 `logs/kpi_compare.csv`：試算正確率、引用正確率、越權與注入攔截率、誤拒率、回應時間（中位數、P90）、每則回答 Neurons，S2 另有 FALLBACK 比例、重試分布、各 Audit 規則失敗率、Guardrail 補救次數與各關卡耗時。
- KPI 以 `judgments` 的人工判定（`is_correct`、`citation_ok`、`refused`）為準，不用 S2 自己的 Audit 結果；教練的試算題取 `logs/coach_eval_{系統}.csv`，所以先跑 `tests/eval_coach.py`。
- 同一系統出現多個模型時會警告並分欄統計；不呼叫 LLM、不寫資料庫。

## 匯出紀錄與用量

```
.venv\Scripts\python.exe scripts/export_log.py           # 產出 logs/verification_log_v1.csv
.venv\Scripts\python.exe scripts/export_log.py --usage   # 每日用量統計
```

- Verification Log 只收批次測試中成功的紀錄，輸出 UTF-8 BOM 的 CSV，Excel 開啟中文不會亂碼。標準答案同時查 `tests/regression_s2.csv` 與平行人生的 `tests/regression_life.csv`（CF01）。
- `--usage` 依 UTC 日期與系統印出呼叫次數、token 合計、預估 Neurons（呼叫次數 × `usage.neurons_per_call_estimate`，S2 用 `s2_neurons_per_call_estimate`；S2 的呼叫次數取 `turns.llm_calls`），以及占每日免費額度的比例。
- 兩種用法都可加上 `--system S1|S2` 只看單一系統。

## 免費額度

Cloudflare Workers AI 每天免費 10,000 Neurons，台灣時間早上 8 點重置；用完後請求會直接失敗，不會自動扣款。額度用完時，聊天介面會顯示「今日免費額度已用完」，隔天 8 點後即可繼續使用。

## 常見問題

- **出現「缺少金鑰：CF_ACCOUNT_ID、CF_API_TOKEN」**：還沒建立 `.env`，或金鑰沒有填。照步驟 3 處理。
- **回答都沒有引用段落**：向量庫還沒建立，執行步驟 4。
- **PowerShell 顯示系統已停用指令碼執行**：本專案的指令不需要 activate，照上面直接用 `.venv\Scripts\python.exe` 執行即可。
- **SQLite 的 market_error 出現 `Missing Subject Key Identifier`**：.venv 是用 Python 3.13 建的。改用 3.12 重建 .venv（步驟 2）。

## 專案結構

```
├── app.py                  # Streamlit 介面（只負責畫面）：知識問答、投資練習、查證
├── exercises/              # 投資練習情境（YAML）；plan/ 為理財規劃角色，life/ 為模擬財務人生的卡片與代稱
├── config.yaml             # 模型、生成參數、檢索、市場資料與路徑設定
├── shared/                 # System 1 與 System 2 共用：設定、資料結構、LLM 連線、向量、資料庫
├── system1/                # 檢索、市場資料、提示詞組裝、answer() 問答核心、系統提示詞
├── scripts/ingest_docs.py  # 知識庫文件 → 切段 → 向量庫
├── scripts/export_log.py   # 匯出 Verification Log、統計每日用量
├── scripts/kpi_report.py   # S1／S2 KPI 比較表 → logs/kpi_compare.md、.csv
├── scripts/demo_counterfactual.py  # 平行人生的展示：有沒有 replay_counterfactual 的比較 → logs/verification_log_cf01.csv
├── data/docs/              # 知識庫文件（Markdown）
├── tests/                  # 單元測試、連線測試、批次測試 run_tests.py 與測試集
└── docs/                   # 系統架構書
```

## 資料來源

- **知識庫**（`data/docs/`）：依官方資料撰寫，每筆規定或數字附官方網址、查證日期與原文引文，來源清單見 [docs/design/kb_sources.md](docs/design/kb_sources.md)。
- **歷史行情**（`data/history/`）：2021-07 至 2022-12 的收盤價、股利與分割，由 `scripts/fetch_history.py` 透過 [FinMind](https://finmind.github.io/) 取得證交所公開資料，只在開發時下載一次。
- **即時市場資料**：[臺灣證券交易所 OpenAPI](https://openapi.twse.com.tw)、[中央銀行開放資料](https://cpx.cbc.gov.tw/)。
- **語言模型**：[Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/)，需要自己的帳號與金鑰。

## 授權

程式碼與文件以 [MIT License](LICENSE) 釋出。`data/history/` 的行情與 `data/docs/` 引用的法規、公告原文，權利屬於原資料提供者。

## 貢獻者

- [HongJinAQA](https://github.com/HongJinAQA)
- [Angelaliii](https://github.com/Angelaliii)
- Una
