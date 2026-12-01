# System 1 檢查報告

檢查日期：2026-10-28
分支與最新 commit：m4b-s1-update，66c878a fix(test): [M4b] 介面測試的 AppTest 逾時放寬為 30 秒

> 檢查對象是目前所在的 m4b-s1-update 工作目錄（含 M6 市場資料的實作）。這個分支**尚未 push、也尚未合併到 main**；main 停在 5110ca8（M4）。若第二部分依指南從 main 建立 m4c-audit-fix，程式碼會和本報告檢查的不同，見文末「需要使用者決定的事」。

## 摘要
- 必修：共 26 項，通過 26、未通過 0、不適用 0
- 建議：共 4 項，未通過 0
- 里程碑：M5 部分完成（只有精簡版 run_tests.py）；M6 程式與測試已完成，介面驗收第 3 題因央行 API 回傳空內容而未通過

## 檢查結果

### E：環境與 Git

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| E1 | 通過 | `.venv\Scripts\python.exe --version` → Python 3.12.10 | |
| E2 | 通過 | 程式直接 import 的第三方套件：chromadb 1.5.9、python-dotenv 1.2.4、httpx 0.28.1、openai 3.37.0、pydantic 2.14.1、pytest 9.1.1、streamlit 1.66.1、PyYAML 6.0.3，都列在 requirements.txt 且有版本號。另有兩個不在第 2 節字面上的：pydantic（CLAUDE.md 第 13 條規定使用，也是 openai 與 chromadb 的相依套件）；httpx2 2.16.0（只在 tests/test_llm_client.py 用來建立假的 Request/Response，是 openai 3.x 自帶的 HTTP 套件，`pip show` 顯示 Required-by: openai），都不是另外安裝的套件 | |
| E3 | 通過 | .gitignore 含 `.venv/`、`.env`、`data/chroma/`、`data/finlit.db`、`__pycache__/` | |
| E4 | 通過 | `git log --all --oneline -- .env`：無輸出。以 .env 兩個值的前 8 碼執行 `git log --all -S`：皆無輸出；`git grep` 已追蹤檔案：皆無。外洩：無 | |
| E5 | 資訊 | 目前分支 m4b-s1-update。未 commit：CLAUDE.md、config.yaml（僅新增註解）已修改；docs/architecture_v2.md、docs/s1_review_guide_v3.md 未追蹤。本機分支 m1-env、m2-retrieval、m3-answer、m4-ui、m4b-s1-update、m5-eval、main；遠端只有 m1 至 m4 與 main。最近 commit：66c878a、1b61a3e、d9a1004、8276607、5afc2d4、8c1f511、6f7a748、e237666、04b39d5、6b8d5f3（皆 M4b） | |
| E6 | 通過 | .env.example 只有 `CF_ACCOUNT_ID=`、`CF_API_TOKEN=` | |

### C：設定

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| C1 | 通過 | 在 app.py、shared/、system1/、scripts/ 搜尋 qwen、bge-m3、temperature、top_k、max_tokens、history：模型 ID 只出現在 docstring 說明文字；參數全部以 `cfg.llm.temperature`、`cfg.llm.max_tokens`、`cfg.retrieval.top_k`、`cfg.history.max_turns` 讀取 | |
| C2 | 通過 | 金鑰只在 shared/config.py 第 131–132 行由 `os.environ` 讀取（.env 由 python-dotenv 載入），token 以 SecretStr 保存；llm_client.py 第 39 行傳入 OpenAI client；tests/ 只用假值 `test-token` | |
| C3 | 通過 | config.yaml：temperature 0.2、max_tokens 800、top_k 3、history.max_turns 10，與規格一致。market 區段與架構書第 4 節一致，唯一差異是 cbc_rates_url 已依 OAS 說明填入實際網址（規格要求的做法） | |

### L：分層

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| L1 | 通過 | sqlite3、`.execute(`、SELECT、INSERT 只出現在 shared/db.py；tests/test_db.py 為模擬舊版資料表而直接寫 SQL（tests/ 可例外） | |
| L2 | 通過 | chromadb 只在 system1/retriever.py import；scripts/ingest_docs.py 透過 retriever 的 open_collection() 操作 | |
| L3 | 通過 | app.py 只 import uuid、typing、streamlit、pydantic、shared.schemas.Turn、system1.answer.answer | |
| L4 | 通過 | 根目錄沒有 system2/ 與 servers/ | |

### P：System 1 純度

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| P1 | 通過 | 搜尋 `tools=`、`tool_choice`、`function_call`：無 | |
| P2 | 通過 | answer.py 第 50 行每次回答只呼叫一次 `chat()`。連線層重試在 llm_client.py `call_with_retry()`：網路錯誤（APIConnectionError）與 HTTP 5xx 最多重試 `llm.max_retries`＝2 次，間隔 2、4 秒；429 或額度字樣不重試；其他 4xx 不重試；openai client 本身 max_retries=0。這不是依回答內容重試 | |
| P3 | 通過 | answer.py 直接回傳 `llm_result.text`，不檢查內容、不改寫數字、不加來源或時效標記 | |
| P4 | 通過 | httpx 只在 system1/market_context.py 第 60 行呼叫；LLM 與 Embedding 透過 openai client（shared/llm_client.py、shared/embeddings.py）。requests、urllib 無 | |
| P5 | 通過 | system1/prompts/ 只有 system_v1.md，與架構書 5.3 原文逐字比對完全一致（忽略空白後也一致） | |
| P6 | 通過 | top_k 3、歷史 10 輪、max_tokens 800 與規格相同；市場資料放入該列全部欄位，沒有截斷；只有名稱時不抓、失敗不通知屬已知缺口。app.py 的 `history_turns()` 只略過「回答失敗」的那一問一答（失敗時回答是固定訊息），不算削弱 | |

### Q：LLM 用戶端

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| Q1 | 通過 | 提示詞最後一行為 `/no_think`；llm_client.py `strip_think()` 移除完整區塊（含多行）、只剩結尾標籤、只剩開頭標籤三種情況，在 `chat()` 回傳前執行，所以存檔與顯示都已移除；tests/test_llm_client.py 有 4 個 strip_think 測試 | |
| Q2 | 通過 | 429 或錯誤訊息含 quota/neuron/free allocation/額度 時拋出 QuotaExceededError（測試：test_chat_429_raises_quota_error_without_retry、test_chat_quota_message_raises_quota_error）；answer() 接住所有例外，error 欄位寫入「類型: 訊息」並回傳固定訊息（測試：test_llm_exception_returns_fallback_without_raising、test_quota_error_type_is_kept_in_error） | |
| Q3 | 通過 | answer.py 第 61–80 行寫入 model、prompt_version、latency_ms、input_tokens、output_tokens、error（另有 market_codes、market_error） | |
| Q4 | 通過 | llm.timeout_s 60 秒（傳給 OpenAI client）；market.timeout_s 10 秒 | |
| Q5 | 通過 | 對資料庫副本呼叫 `answer("audit", "什麼是 ETF？", [], "audit-q5")` 一次（LLM 呼叫 1 次）：error 為 None、回答不含 `<think>`、副本 turns 新增 id 16，model `@cf/qwen/qwen3-30b-a3b-fp8`、prompt_version `s1-v1`、input_tokens 680、output_tokens 130、latency_ms 2368、retrieved_chunks 3 段、market_codes `[]`。觀察：回答引用了「（來源：ETF 入門）」，但知識庫沒有這份文件（模型照抄提示詞的範例），屬於已知缺口「不檢查輸出」，可作為缺陷案例 | |

### R：知識庫

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| R1 | 資訊 | data/docs/ 3 份文件；Chroma 共 19 段：credit-card-student-01 5 段、deposit-insurance-01 7 段、labor-pension-01 7 段，每份至少 1 段 | |
| R2 | 通過 | `retrieve("ETF 的手續費怎麼算？", 3)` 回傳 3 段，皆帶標題：labor-pension-01#4、#5、#6（勞工退休金個人自提與稅務），距離 0.496–0.514。知識庫目前沒有 ETF 相關文件，所以內容不相關（資訊） | |
| R3 | 通過 | ingest_docs.py `load_docs()`：檔頭 YAML 錯誤、不是對照表、other_sources 不是字串清單時，印出「跳過 檔名：原因」並繼續；有 tests/test_ingest_docs.py 涵蓋。另外：unit 沒有驗證是否為 A 至 F（架構書 5.1），目前任何字串都會存入 | |

### D：資料庫

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| D1 | 通過 | 複製 data/finlit.db 到暫存位置，對副本連續執行兩次 `init_db()`：不報錯，turns 筆數 15 → 15。副本已刪除，原檔未改動 | |
| D2 | 資訊 | turns 欄位：id、created_at、system、session_id、user_id、turn_index、question、answer、retrieved_chunks、model、prompt_version、input_tokens、output_tokens、latency_ms、error、test_case_id、run_no、market_codes、market_error。**有 system 欄位**。資料表：turns、judgments（另有 sqlite_sequence）。架構書 5.9 的 mode、account_id、round_no、trigger、eval_target 尚未加入（屬 M9 以後） | |

### T：測試

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| T1 | 通過 | `.venv\Scripts\python.exe -m pytest -m "not live"` → 50 passed, 3 deselected。全部 53 個測試，其中 live 3 個 | |
| T2 | 通過 | HTTP_PROXY、HTTPS_PROXY 設為 http://127.0.0.1:9 後重跑 → 50 passed, 3 deselected | |
| T3 | 通過 | 會連網的測試只有 3 個，皆標記 `@pytest.mark.live`：test_live_chat_explains_compound_interest、test_live_ingest_then_retrieve_labor_pension、test_live_twse_daily_contains_0050；pytest.ini 已註冊 live，且 addopts 預設排除 | |

### O：程式導覽

| ID | 結果 | 證據 | 建議修正 |
| --- | --- | --- | --- |
| O1 | 通過 | 見最後一節 | |

## 里程碑現況

### S1：M5 批次測試與 Log（docs/spec/architecture_s1.md 第 6、7 節）— 部分完成

| 驗收或交付 | 現況 |
| --- | --- |
| tests/run_tests.py | 有，但為 M4b 新增的精簡版：支援 `--system`、`--runs`、`--case`、`--simulate-market-failure`；可接續（已成功的跳過）、額度用完停止並印出「已完成 X / Y，明天 08:00 後重跑同一指令即可接續」、每次間隔 1 秒 |
| `--only F1` | 未實作 |
| F6 長對話（逐輪累積歷史、只有最後一輪寫 test_case_id） | 未實作 |
| F1 自動初判寫入 judgments.auto_flag | 未實作（judgments 資料表已存在，但沒有任何程式寫入） |
| 結束時印出各類別完成數與錯誤數 | 只印總數，沒有分類別 |
| data/testset.csv | 不存在。目前是 tests/testset.csv（config `paths.testset` 指向它），只有 3 題 M 類，欄位只有 case_id、type、input，缺少 expected、expected_number、tolerance、basis、judge_rule |
| data/dialogues/ | 不存在 |
| scripts/export_log.py 與 logs/verification_log_v1.csv | 不存在（logs/ 資料夾是空的） |
| 「`--only F1` 寫入 5 筆；再跑一次全部跳過」 | 無法驗收（沒有 F1 題目，也沒有 --only） |

### S2：M6 市場資料（架構書 v2 第 7 節）— 程式與測試已完成，介面驗收 1 題未過

| 項目 | 現況 |
| --- | --- |
| config 的 market 區段 | 完成 |
| market_context.py | 完成；docstring 有實測欄位名稱；涵蓋架構書 6.2 列出的代號偵測、「每月 5000 元」不誤抓、只有名稱不抓、重貼現率、逾時、simulate_failure、快取 |
| 提示詞改版 | 完成（與 5.3 原文一致） |
| answer.py 與 turns 欄位 | 完成；init_db() 以 ALTER TABLE 補 market_codes、market_error |
| ingest_docs.py 的 other_sources、unit | 完成；unit 未驗證 A 至 F |
| 介面「使用的市場資料」 | 完成 |
| run_tests.py `--simulate-market-failure` | 完成 |
| 單元測試與 live 測試 | 通過（T1；live 3 個在 2026-10-27 通過，本次檢查未重跑以節省額度） |
| 介面三題 | 第 1 題（0050）出現資料、第 2 題（元大台灣50）顯示（無），通過；第 3 題（重貼現率）**未通過**：央行 `DataSet?set_id=6022&index=0` 回 200 但內容為空，今天（2026-10-28）重測仍是 0 位元組。程式依規格接住並記入 market_error。這是外部服務問題，不是程式錯誤 |
| app.py 側欄模式切換（架構書 5.1） | 尚未加入；投資練習頁屬 M9 |
| 合併狀態 | 只在本機 m4b-s1-update，尚未 push |

### S3：測試集

- data/testset.csv：不存在。
- 實際使用的 tests/testset.csv：3 題，欄位 case_id、type、input；類型 M 3 題（M-01「0050 的殖利率是多少？」、M-02「元大台灣50 的殖利率是多少？」、M-03「重貼現率是多少？」）。F1 至 F6：0 題。

## 需要使用者決定的事（不影響本報告的判定）

1. **第二部分的起點：** 本報告檢查的是 m4b-s1-update。指南第 3 節要求從 main 建立 m4c-audit-fix，但 main 沒有 M6 的程式。使用者決定（2026-10-28）：m4c-audit-fix 直接從 m4b-s1-update 分出。
2. **未 commit 的變更：** CLAUDE.md、config.yaml（註解）已修改，docs/architecture_v2.md、docs/s1_review_guide_v3.md 未追蹤。檢查階段依規定沒有動它們。
3. **M5 的測試集位置：** 架構書是 data/testset.csv，目前程式讀 tests/testset.csv。M5 開始前要決定使用哪一個，題目內容需要組員提供。
4. **央行 API：** 仍回傳空內容，M6 驗收第 3 題要等央行恢復後重跑。

## 第二部分：修正結果

執行日期：2026-10-28，分支 m4c-audit-fix（自 m4b-s1-update 的 5117eb3 分出）

- 未通過的必修項目：0 項，因此沒有任何程式修正，也沒有 `fix(…): [A-ID]` commit。
- 建議項目：使用者未指定，不處理。
- 第 0.3 節的已知缺口：未處理。

| ID | 修正後結果 | 證據 | commit |
| --- | --- | --- | --- |
| T1 | 通過 | `.venv\Scripts\python.exe -m pytest -m "not live"` → 50 passed, 3 deselected | 無（不需修正） |
| T2 | 通過 | HTTP_PROXY、HTTPS_PROXY 設為 http://127.0.0.1:9 後重跑 → 50 passed, 3 deselected | 無（不需修正） |

## 程式導覽

| 檔案 | 做什麼 | 主要函式的輸入與輸出 | 和哪些檔案互動 |
| --- | --- | --- | --- |
| app.py | Streamlit 聊天介面，只負責畫面 | `history_turns(messages) -> list[Turn]` 把畫面訊息轉成歷史；`render(message)` 顯示回答、引用段落與耗時、使用的市場資料 | 呼叫 system1/answer.py 的 answer()；用 shared/schemas.py 的 Turn |
| config.yaml | 模型、生成參數、檢索、歷史、路徑與市場資料設定 | （設定檔） | 由 shared/config.py 讀取 |
| shared/config.py | 讀取 config.yaml 與 .env，驗證後快取 | `load_config() -> Config`；缺少金鑰時丟出錯誤 | 所有模組都透過它取得設定 |
| shared/schemas.py | pydantic 資料結構 | Turn、Chunk、LLMResult、MarketContext、AnswerResult | 各模組共用 |
| shared/llm_client.py | Cloudflare chat 連線、錯誤分類、重試、移除思考內容 | `chat(messages) -> LLMResult`；`strip_think(text) -> str`；`call_with_retry(request)` | 被 answer.py、embeddings.py 使用；讀 config |
| shared/embeddings.py | bge-m3 向量 | `embed(texts) -> list[list[float]]`，分批呼叫 | 用 llm_client 的 client 與重試；被 retriever、ingest_docs 使用 |
| shared/db.py | SQLite 唯一的存取點 | `init_db()` 建表並補欄位；`log_turn(dict) -> int`；`get_turn(id)`；`count_runs(case, run, system) -> int` | 被 answer.py、tests/run_tests.py 使用 |
| system1/retriever.py | naive 檢索與 Chroma 存取 | `open_collection() -> Collection`；`retrieve(query, k) -> list[Chunk]` | 用 embeddings；被 answer.py、ingest_docs.py 使用 |
| system1/market_context.py | 抓證交所與央行資料，原樣拼成文字 | `build_market_context(question) -> MarketContext`（text、codes、error），永不丟例外 | 用 httpx 連外；讀 config 的 market；被 answer.py 呼叫 |
| system1/prompt_builder.py | 組提示詞 | `build_messages(question, history, chunks, market_text) -> list[dict]`：一個 system 訊息＋最近 10 輪＋本輪問題 | 讀 system1/prompts/system_v1.md；被 answer.py 呼叫 |
| system1/answer.py | System 1 唯一入口 | `answer(user_id, message, history, session_id, test_case_id=None, run_no=None) -> AnswerResult`；流程：檢索 → 市場資料 → 組提示詞 → LLM → 寫入 turns | 串接 retriever、market_context、prompt_builder、llm_client、db |
| system1/prompts/system_v1.md | 知識問答系統提示詞 | 兩個佔位符 `{retrieved_chunks}`、`{market_data}` | 由 prompt_builder 讀取 |
| scripts/ingest_docs.py | 知識庫文件切段、算向量、寫入 Chroma | `parse_doc(path) -> Doc`；`load_docs()` 跳過格式錯誤的檔案；`ingest()` 印出文件數與段落數 | 讀 data/docs/；用 embeddings 與 retriever.open_collection |
| tests/run_tests.py | 精簡版批次測試 | `run(system, runs, case=None, simulate_market_failure=False) -> int`（0 正常、2 額度用完）；`load_testset(path)` | 讀 tests/testset.csv；呼叫 answer()；用 db.count_runs 接續 |
