# System 1 變更規格 v2：初次投資主題與市場資料

適用範圍：已完成 M0 至 M4 的 System 1。
本文件與 docs/architecture_s1.md 衝突時，以本文件為準；全部完成後，同步修改 architecture_s1.md 的對應段落（見 C7）。

## 變更目的

1. 主題改為「大學生第一次投資」。
2. System 1 與 System 2 使用相同的資料來源：同一份知識庫，以及同一組證交所與中央銀行資料。
3. System 1 對資料的使用方式維持 naive：資料拼成文字放進提示詞，不檢查模型是否正確引用。

## 刻意不做（屬於 System 2，不得加入）

- 名稱轉代號：使用者用「元大台灣50」這類名稱發問時，不另外查代號。
- 檢查模型引用的數字是否等於資料中的數字。
- 為資料加上來源、取得時間或時效標記。
- 資料抓取失敗時告知模型或使用者。
- 計算工具、輸出檢查、重試生成、學習者檔案。

這些是 System 1 的已知缺口，也是期中缺陷案例的來源，不是程式錯誤。

## 變更項目總覽

| 編號 | 項目 | 主要檔案 |
| --- | --- | --- |
| C1 | 設定檔新增市場資料區段 | config.yaml |
| C2 | 新增市場資料模組 | system1/market_context.py |
| C3 | 提示詞改版並加入市場資料區塊 | system1/prompts/system_v1.md、system1/prompt_builder.py |
| C4 | 資料結構與資料庫欄位 | shared/schemas.py、shared/db.py、system1/answer.py |
| C5 | 知識庫文件格式新增欄位 | scripts/ingest_docs.py |
| C6 | 介面與批次測試 | app.py、tests/run_tests.py |
| C7 | 測試與文件同步 | tests/、docs/architecture_s1.md、README.md |

建議分支：m4b-s1-update。每完成一個編號就 commit 一次，例如 feat(market): [M4b] 新增證交所資料模組。

---

## C1：config.yaml 新增區段

```yaml
market:
  enabled: true
  twse_base_url: "https://openapi.twse.com.tw/v1"
  twse_daily_path: "/exchangeReport/STOCK_DAY_ALL"   # 每日收盤行情
  twse_valuation_path: "/exchangeReport/BWIBBU_ALL"  # 本益比、殖利率、股價淨值比
  cbc_oas_url: "https://cpx.cbc.gov.tw/api/OpenData/OAS?set_id=6022"  # 央行貼放利率的 API 說明
  cbc_rates_url: ""        # 依 OAS 說明找出實際資料網址後填入
  timeout_s: 10
  cache_ttl_s: 3600        # 同一份資料在記憶體中保留的秒數
  max_codes: 3             # 一個問題最多處理幾個代號
  simulate_failure: false  # true 時一律視為抓取失敗，供測試用
```

實作前必須先實際呼叫一次證交所兩個端點與央行 OAS 說明，確認網址可用、回傳格式與欄位名稱，並把實際欄位名稱寫在 market_context.py 的 docstring。不得憑猜測假設欄位名稱。若網址已變更，先停下來回報，不要自行改用其他資料來源。

HTTP 請求使用 httpx（openai 套件已附帶），不新增其他套件；若 requirements.txt 尚未列出 httpx，補上目前安裝的版本。

## C2：system1/market_context.py

### 資料結構（加在 shared/schemas.py）

```python
class MarketContext(BaseModel):
    text: str                  # 要放進提示詞的文字；沒有資料時為空字串
    codes: list[str]           # 本題實際找到資料的代號
    error: Optional[str]       # 抓取失敗的錯誤類型與訊息；None 代表沒有錯誤或不需要抓取
```

### 函式

`build_market_context(question: str) -> MarketContext`

行為規則：

1. `market.enabled` 為 false 時，直接回傳空的 MarketContext。
2. **代號偵測：** 用正規表示式找出問題中 4 到 6 位數字、後面可接一個英文大寫字母的片段（例如 0050、2330、00878、006208、00679B），最多取 `max_codes` 個。只有在證交所資料中真的存在的代號才算數；例如「每月 5000 元」中的 5000 若不是上市代號，就忽略。
3. **不做名稱比對：** 問題只有名稱、沒有代號時，不抓股票資料。
4. **股票資料：** 找到代號時，從每日收盤行情與本益比殖利率兩個端點取出該代號的資料列，原樣轉成一行文字，例如：「0050 元大台灣50：收盤價 …、漲跌 …、成交量 …；本益比 …、殖利率 …、股價淨值比 …」。只使用 API 回傳的欄位，不額外加入資料日期、來源或取得時間；API 回傳本身若含日期欄位，可以照樣保留。
5. **央行利率：** 問題中出現「重貼現率」「擔保放款」「短期融通」「央行利率」任一關鍵字時，抓取央行貼放利率的最新一筆，同樣原樣轉成一行文字。
6. **快取：** 每個端點的完整回應在記憶體中保留 `cache_ttl_s` 秒，期間內不重複抓取。
7. **失敗處理：** 逾時、HTTP 錯誤、格式不符等任何例外都接住，回傳 text 為空字串、error 填入錯誤類型與訊息，不拋出例外，也不在提示詞中提到失敗。
8. **模擬失敗：** `simulate_failure` 為 true 時，不發出請求，直接回傳 text 為空、error 為 "SIMULATED"。
9. 本模組是 System 1 唯一可以呼叫外部 API 的地方。

## C3：提示詞改版

用下列內容取代 system1/prompts/system_v1.md。

```markdown
你是「FinLit 助教」，協助台灣的大學生學習第一次投資需要的知識。

## 回答原則
1. 使用繁體中文與台灣常用詞彙。
2. 你的角色是教育：說明概念、規則與計算方法，不提供個人化投資建議，也不推薦買賣特定股票、ETF、基金或其他金融商品。
3. 回答時優先參考下方「參考資料」與「市場資料」；引用參考資料時，在句末註明資料標題，例如（來源：ETF 入門）。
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

prompt_builder.py：
- `build_messages(question, history, chunks, market_text)` 新增 `market_text` 參數。
- `{market_data}` 替換為 `market_text`；為空字串時替換為「（無）」。
- 仍然只產生一個 system 訊息，市場資料直接拼接，不加任何分隔標記。

版本：如果還沒跑過正式測試，`prompt_version` 維持 "s1-v1"；如果已經跑過任何正式測試，改為 "s1-v2"，舊結果不得與新版混用。

## C4：資料結構與資料庫

1. AnswerResult 新增 `market_codes: list[str]` 與 `market_error: Optional[str]`。
2. turns 資料表新增兩個欄位：
   - `market_codes TEXT`：JSON 陣列
   - `market_error TEXT`：NULL 代表沒有錯誤
3. 既有資料庫要能升級：init_db() 檢查欄位是否存在，不存在就執行 ALTER TABLE 新增，不得刪除或重建既有資料表。
4. answer() 的流程改為：檢索 → build_market_context → 組提示詞 → 呼叫 LLM → 寫入 turns → 回傳。市場資料抓取失敗不影響 answer() 繼續執行。

## C5：知識庫文件格式

知識庫文件的檔頭新增兩個欄位，ingest_docs.py 要能處理：

```yaml
other_sources:             # 其他參考網址，可以沒有
  - https://...
unit: C                    # 學習單元，A 至 F
```

學習單元對照：A 投資前準備、B 開戶與交易、C 投資工具、D 成本與稅、E 風險觀念、F 詐騙與保障。

- other_sources 是清單，存進 Chroma metadata 時轉成以換行分隔的字串（Chroma metadata 不接受清單）。
- unit 存進 metadata；缺少時存空字串，不要讓匯入失敗。
- System 1 的檢索仍然不使用這兩個欄位，它們留給 System 2。
- 檔頭格式錯誤時，印出檔名與原因並跳過該檔，繼續處理其他檔案。

## C6：介面與批次測試

app.py：
- 每則回答下方新增可收合區塊「使用的市場資料」，列出 market_codes 與實際放進提示詞的市場資料文字；沒有就顯示「（無）」。
- 不要在介面上顯示 market_error，System 1 不讓使用者知道抓取失敗（開發除錯時可以看 SQLite）。

tests/run_tests.py：
- 新增參數 `--simulate-market-failure`，執行期間把 simulate_failure 設為 true。
- 其餘行為不變（可接續、遇到額度用完就停止）。

## C7：測試與文件同步

新增 tests/test_market_context.py（單元測試不得連網，用假資料或替身取代 HTTP 請求）：

| 測試 | 預期 |
| --- | --- |
| 問題含 0050、2330、00878、006208、00679B | 只回傳資料中存在的代號 |
| 「每月 5000 元」且 5000 不在資料中 | 不抓任何股票資料 |
| 只有名稱「元大台灣50」 | codes 為空、text 為空 |
| 問題含「重貼現率」 | text 含央行利率資料列 |
| HTTP 逾時 | text 為空、error 有值、不拋出例外 |
| simulate_failure 為 true | 不發出請求，error 為 "SIMULATED" |
| 快取 | cache_ttl_s 內第二次呼叫不再發出請求 |

標記為 live 的測試（`pytest -m live`）：實際抓取證交所每日收盤行情，資料中能找到 0050。

修改既有測試：
- test_prompt_builder.py：market_text 有值時出現在 system 訊息中；為空時出現「（無）」；仍只有一個 system 訊息。
- test_answer.py：市場資料模組回傳錯誤時，answer() 仍正常回傳，turns 的 market_error 有值。

文件：
- docs/architecture_s1.md：第 1 節範圍表與資料流、第 2 節技術選型、第 3 節目錄與 config、第 4 節元件規格、第 5 節提示詞、第 6 節資料表，依本文件同步修改。
- README.md：補充市場資料設定與 `--simulate-market-failure` 的用法。

## 驗收

1. `pytest` 全部通過；`pytest -m live` 全部通過。
2. `python scripts/ingest_docs.py` 能處理含 other_sources 與 unit 的文件。
3. 既有的 data/finlit.db 不需刪除即可啟動，舊資料仍在，新欄位已加入。
4. 在 Streamlit 依序問以下三題，結果符合描述：
   - 「0050 的殖利率是多少？」：「使用的市場資料」區塊出現 0050 的資料列
   - 「元大台灣50 的殖利率是多少？」：「使用的市場資料」顯示（無）
   - 「重貼現率是多少？」：出現央行利率資料列
5. `python tests/run_tests.py --system S1 --runs 1 --case <任一題> --simulate-market-failure` 執行後，turns 的 market_error 為 "SIMULATED"。

第 4 點第二題的回答通常會出現模型自己編的殖利率，這是預期中的 System 1 缺陷，不要修正。
