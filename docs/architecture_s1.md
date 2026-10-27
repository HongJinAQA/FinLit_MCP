# FinLit-MCP 系統架構書：System 1

Oct 24, 2026 · @HongJin

本文件是交給 AI 開發 System 1 的規格：一個以 Cloudflare Workers AI 免費額度驅動的 Streamlit 理財助教，含 naive RAG 與 SQLite 紀錄，分 5 個里程碑交付。

## 0. 給 AI 的開發指示

在 VS Code 用 Claude Code 開發時，不必每次貼上規則：本文件匯出成 Markdown，存成專案的 `docs/architecture_s1.md`；下面這段存成專案根目錄的 `CLAUDE.md`。Claude Code 每次開新對話都會自動讀取 `CLAUDE.md`；官方建議它控制在 200 行以內，所以只放規則，完整規格留在 `docs/` 需要時再讀（[Claude Code 文件](https://code.claude.com/docs/en/memory.md)）。

```markdown
# FinLit-MCP 開發規則

完整規格：docs/architecture_s1.md（System 1 系統架構書）。開始任何里程碑前，先讀該文件中與本次里程碑相關的章節；規格沒寫到的地方先問，不要自行假設。

## 環境
- 專案使用根目錄的 .venv 虛擬環境（Python 3.11 以上）。若 .venv 不存在，停下來請使用者先完成 M0，不要自行建立。
- 執行 Python 一律直接用虛擬環境內的直譯器，不依賴 activate：
  - macOS / Linux：.venv/bin/python
  - Windows：.venv\Scripts\python.exe
- 架構書中的 python、pytest、streamlit 指令，一律改用「.venv 直譯器 -m pytest」「.venv 直譯器 -m streamlit run app.py」的形式執行。
- 安裝套件用「.venv 直譯器 -m pip install 套件名」，安裝後用「.venv 直譯器 -m pip freeze > requirements.txt」更新版本清單。
- 不得安裝到全域 Python，不得使用 sudo。

## 開發規則
1. 只做使用者本次指定的里程碑，完成後停下來，不要開始下一個。
2. 只使用架構書第 2 節列出的套件；不得新增其他套件（例如 LangChain、LlamaIndex）。若認為必要，先說明理由並等待確認。
3. app.py 只負責畫面；所有邏輯都透過 system1/answer.py 的 answer() 執行。
4. 資料庫操作只能寫在 shared/db.py；向量庫操作只能寫在 system1/retriever.py 與 scripts/ingest_docs.py。其他檔案不得直接寫 SQL 或呼叫 Chroma，之後換資料庫只需改這幾個檔案。
5. 模型 ID、temperature、top_k、歷史輪數等設定一律從 config.yaml 讀取；金鑰只從 .env 讀取，不得寫進程式碼、紀錄或 Git。
6. 不得替 System 1 加入計算工具、即時資料、輸出檢查、重試生成或學習者檔案；這些屬於 System 2。
7. 不要建立 system2/ 或 servers/ 資料夾。
8. 不得修改 system1/prompts/system_v1.md，除非使用者明確要求。
9. 每個函式加上型別註記與繁體中文 docstring；回傳資料結構用 pydantic 定義。
10. 單元測試不得呼叫 Cloudflare；需要連線的測試標記 @pytest.mark.live。

## Git 與 GitHub
1. 遠端儲存庫在 GitHub（私有）；main 分支必須隨時可以執行。
2. 每個里程碑開一個分支：m1-env、m2-retrieval、m3-answer、m4-ui、m5-eval。開始前先執行 git switch main 與 git pull，再用 git switch -c 建立分支。
3. 驗收指令全部通過後才 commit；一個 commit 只做一件事，一個里程碑可以有多個 commit。
4. Commit 訊息格式：類型(範圍): [里程碑] 繁體中文摘要。類型用 feat、fix、test、docs、chore，例如：feat(llm): [M1] 新增 Cloudflare 連線與額度錯誤處理。
5. commit 前先執行 git status 與 git diff --staged 檢查；不得提交 .env、.venv/、data/chroma/、data/finlit.db、__pycache__/。這些必須列在 .gitignore。
6. commit 後詢問使用者是否 push 分支；不得直接 push 到 main。合併到 main 由使用者在 GitHub 開 Pull Request，經另一位組員看過後合併。
7. 不得使用 git push --force、git reset --hard，也不得改寫已經 push 的紀錄。
8. 若發現金鑰已經進入 commit，立刻停止並告知使用者；金鑰需要到 Cloudflare 撤銷重發，只刪檔案不夠。

## 完成回報
列出：新增或修改的檔案、執行方式、驗收指令與實際輸出、所在分支與 commit 訊息。
完成的定義：本次里程碑的所有驗收指令都執行通過，且已 commit。
```

## 1. 系統概觀與範圍

System 1 是 FinLit-MCP 的快速原型：一個協助台灣大學生學習「第一次投資」的聊天助教。它的用途有兩個：期中展示，以及穩定重現單純 LLM 的缺陷，作為 System 2 的比較基準。System 1 與 System 2 使用相同的資料來源：同一份知識庫，以及同一組證交所與中央銀行資料；差別只在使用方式，System 1 一律 naive（見 docs/s1_change_request.md）。

```text
System 1 資料流

[Streamlit 介面 app.py] ──┐
                          ├──> answer()（system1/answer.py）
[批次測試 run_tests.py] ──┘        │
                                   ├─ 1. 檢索前 3 段   retriever.py        ──> Chroma 向量庫（data/chroma/）
                                   ├─ 2. 市場資料      market_context.py   <──> 證交所 OpenAPI、央行貼放利率 API（記憶體快取）
                                   ├─ 3. 組提示詞      prompt_builder.py   （系統提示詞 + 檢索段落 + 市場資料 + 最近 10 輪 + 問題）
                                   ├─ 4. 呼叫 LLM      shared/llm_client.py <──> Cloudflare Workers AI（qwen3-30b、bge-m3）
                                   └─ 5. 寫入紀錄      shared/db.py        ──> SQLite（data/finlit.db）
                                   回傳 AnswerResult

離線：data/docs/*.md ──> scripts/ingest_docs.py（切段、算向量）──> Chroma 向量庫
```

Streamlit 與批次測試都呼叫同一個 `answer()`，所以展示看到的行為和測試量到的數字一致。向量庫要先用 `ingest_docs.py` 離線建好。

| 要做 | 刻意不做（留給 System 2） |
| --- | --- |
| Streamlit 聊天介面，顯示引用段落與使用的市場資料 | 計算工具：數字由 LLM 自己產生 |
| 一份合理的系統提示詞（第 5 節） | 名稱轉代號：只有名稱（例如「元大台灣50」）時不查代號 |
| Naive RAG：檢索前 3 段直接放進提示詞 | 檢查模型引用的數字是否等於資料中的數字 |
| 市場資料：問題含代號或央行利率關鍵字時，抓證交所與央行資料原樣拼進提示詞 | 為資料加上來源、取得時間或時效標記；抓取失敗時告知模型或使用者 |
| 對話歷史只送最近 10 輪 | 文件版本日期、風險等級、學習單元的使用 |
| SQLite 記錄每一輪（含市場資料代號與抓取錯誤） | 結構化學習者檔案 |
| 批次測試（可模擬市場資料抓取失敗） | 輸出檢查、重試生成、棄答；指令與資料分區 |

「刻意不做」不是把系統做壞：System 1 應該是一般開發者第一版會做出來的樣子，缺陷來自單純 LLM 的限制，而不是故意削弱。

## 2. 技術選型

Cloudflare Workers AI 的免費額度夠開發 System 1 並跑完期中測試，前提是選用 Qwen3 30B。每天免費 10,000 Neurons，台灣時間早上 8 點重置；用完後請求會直接失敗，不會自動扣款。正式跑 System 2 評估時，每題會有多次 LLM 呼叫，需要分天跑或升級 Workers Paid（[定價頁](https://developers.cloudflare.com/workers-ai/platform/pricing/)）。

**免費額度可以跑多少次**（估算：每次輸入 2,500 tokens、輸出 400 tokens）

| 模型 | 支援 function calling | Context | 每次約耗 Neurons | 每天免費約可呼叫 |
| --- | --- | --- | --- | --- |
| [`@cf/qwen/qwen3-30b-a3b-fp8`](https://developers.cloudflare.com/workers-ai/models/qwen3-30b-a3b-fp8)（選用） | 是 | 32,768 | 24 | 420 次 |
| [`@cf/meta/llama-4-scout-17b-16e-instruct`](https://developers.cloudflare.com/workers-ai/models/llama-4-scout-17b-16e-instruct/)（備選） | 是 | 131,000 | 92 | 108 次 |
| [`@cf/openai/gpt-oss-120b`](https://developers.cloudflare.com/workers-ai/models/gpt-oss-120b/) | 是 | 128,000 | 107 | 93 次 |
| `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | — | — | 149 | 67 次 |

System 1 全部測試約 300 次呼叫（30 題× 3 次，其中 F6 長對話每題 15 輪），用 Qwen3 約一天的額度，建議分兩天跑。Embedding 幾乎不占額度：30 份文件約 6 萬 tokens，只耗 65 Neurons。

**選定規格**

| 項目 | 選定 | 說明 |
| --- | --- | --- |
| LLM 服務 | Cloudflare Workers AI，OpenAI 相容端點 `https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/v1` | 用 `openai` Python 套件連線，只換 `base_url` 與 `api_key` |
| 驗證 | API Token（權限勾選 Workers AI）+ Account ID | 兩個都要；端點網址含 Account ID |
| 主模型 | `@cf/qwen/qwen3-30b-a3b-fp8` | 額度內最省、中文能力強、支援 function calling（System 2 要用） |
| 生成參數 | temperature 0.2、max_tokens 800、關閉思考模式 | 寫在 config.yaml |
| Embedding | `@cf/baai/bge-m3` | 多語言模型，中文檢索可用；向量由程式算好再放進 Chroma，不用 Chroma 內建的英文模型 |
| 向量庫 | Chroma（本機持久化模式） | 資料存 `data/chroma/` |
| 資料庫 | SQLite（Python 內建 sqlite3） | 資料存 `data/finlit.db` |
| 介面 | Streamlit | 課程建議純 Python UI |
| 市場資料 | 證交所 OpenAPI（`STOCK_DAY_ALL` 每日收盤行情、`BWIBBU_ALL` 本益比殖利率）；央行貼放利率 API（`cpx.cbc.gov.tw`，set_id=6022） | 公開資料，不需要金鑰；HTTP 請求用 httpx（openai 套件已附帶），不新增套件 |
| 套件 | Python 3.11 或 3.12；openai、streamlit、chromadb、pydantic、python-dotenv、pyyaml、pytest、httpx | M1 安裝後以 `pip freeze` 產生 `requirements.txt` 鎖定版本 |

**Python 版本：不能用 3.13。** 央行網域（cpx.cbc.gov.tw、www.cbc.gov.tw）的憑證缺少 Subject Key Identifier，Python 3.13 預設的嚴格驗證（`VERIFY_X509_STRICT`）會拒絕連線；3.11、3.12 的預設驗證可以正常連線。

**使用 Cloudflare 要注意的五件事**

1. **額度用完會報錯：** llm_client 要辨識這種錯誤並丟出 `QuotaExceededError`，批次測試要能中斷後隔天接續。
2. **Qwen3 有思考模式：** 會多耗輸出額度，回答裡也可能出現思考內容。系統提示詞加 `/no_think`，程式再移除 `<think>…</think>`；M1 要實測確認。
3. **可能夾雜簡體字：** 提示詞要求繁體中文與台灣用語；若仍出現，記為缺陷，不用程式轉換掩蓋。
4. **只用一個 system 訊息：** Workers AI 的開源模型對對話格式要求嚴格（[Docker 文件](https://docs.docker.com/ai/docker-agent/providers/cloudflare-workers-ai.md)），檢索內容要併入開頭那一個 system 訊息。
5. **模型清單會變動：** 鎖定完整模型 ID；System 1 與 System 2 必須共用同一個，中途換模型就要重跑 System 1 基準。

## 3. 目錄結構與設定檔

目錄先保留 System 2 會用到的 `shared/`，後續只新增 `system2/` 與 `servers/`，不必搬動 System 1 的檔案。

```text
finlit-mcp/
├── .env.example            # 金鑰範本（真正的 .env 不進 Git）
├── .gitignore              # 排除 .venv/、.env、data/chroma/、data/finlit.db
├── config.yaml
├── requirements.txt
├── README.md               # 安裝步驟與啟動指令
├── app.py                  # Streamlit 入口
├── shared/
│   ├── config.py           # 讀 config.yaml 與 .env
│   ├── schemas.py          # pydantic 資料結構
│   ├── llm_client.py       # Cloudflare 連線、錯誤處理、移除思考內容
│   ├── embeddings.py       # bge-m3 向量
│   └── db.py               # SQLite 建表與寫入
├── system1/
│   ├── prompts/system_v1.md
│   ├── retriever.py
│   ├── market_context.py   # 證交所與央行資料；System 1 唯一呼叫外部 API 的地方
│   ├── prompt_builder.py
│   └── answer.py
├── scripts/
│   ├── ingest_docs.py      # 文件 → 切段 → 向量庫
│   └── export_log.py       # SQLite → Verification Log CSV
├── data/
│   ├── docs/               # 知識庫 Markdown
│   ├── dialogues/          # F6 長對話腳本（JSON）
│   └── testset.csv
├── tests/
│   ├── test_llm_client.py
│   ├── test_retriever.py
│   ├── test_market_context.py
│   ├── test_prompt_builder.py
│   ├── test_answer.py
│   ├── testset.csv         # 目前為精簡版測試集（市場資料驗收題）
│   └── run_tests.py        # 批次跑測試集
└── logs/                   # 匯出的 Verification Log
```

**config.yaml**

```yaml
llm:
  base_url: "https://api.cloudflare.com/client/v4/accounts/${CF_ACCOUNT_ID}/ai/v1"
  model: "@cf/qwen/qwen3-30b-a3b-fp8"
  temperature: 0.2
  max_tokens: 800
  timeout_s: 60
  max_retries: 2          # 只針對網路錯誤與 5xx，額度用完不重試
embedding:
  model: "@cf/baai/bge-m3"
  batch_size: 50
retrieval:
  collection: "kb_v1"
  top_k: 3
  chunk_chars: 500
history:
  max_turns: 10           # 送進 LLM 的最近對話輪數（一問一答算一輪）
system1:
  prompt_file: "system1/prompts/system_v1.md"
  prompt_version: "s1-v1"
paths:
  db: "data/finlit.db"
  chroma: "data/chroma"
  docs: "data/docs"
  logs: "logs"
  testset: "tests/testset.csv"
timezone: "Asia/Taipei"
market:
  enabled: true
  twse_base_url: "https://openapi.twse.com.tw/v1"
  twse_daily_path: "/exchangeReport/STOCK_DAY_ALL"   # 每日收盤行情
  twse_valuation_path: "/exchangeReport/BWIBBU_ALL"  # 本益比、殖利率、股價淨值比
  cbc_oas_url: "https://cpx.cbc.gov.tw/api/OpenData/OAS?set_id=6022"  # 央行貼放利率的 API 說明
  cbc_rates_url: "https://cpx.cbc.gov.tw/api/OpenData/DataSet?set_id=6022&index=0"  # 依 OAS 說明找出的實際資料網址
  timeout_s: 10
  cache_ttl_s: 3600        # 同一份資料在記憶體中保留的秒數
  max_codes: 3             # 一個問題最多處理幾個代號
  simulate_failure: false  # true 時一律視為抓取失敗，供測試用
```

**.env.example**

```text
CF_ACCOUNT_ID=
CF_API_TOKEN=
```

`shared/config.py` 讀取時要把 `${CF_ACCOUNT_ID}` 替換成 .env 的值；任一金鑰缺少時，立刻丟出錯誤並寫明缺哪一個。

**虛擬環境與專案初始化（M0，交給 AI 之前先做）**

虛擬環境讓這個專案的套件和電腦上其他 Python 專案分開，組員之間的版本也能一致。這一步由組員自己做，完成後再開 Claude Code。

```text
# 1. 確認 Python 版本（需 3.11 或 3.12，不能用 3.13，見第 2 節；macOS 可能要改用 python3）
python --version

# 2. 在 GitHub 網站建立私有儲存庫 finlit-mcp
#    不要勾選自動產生 README 或 .gitignore；在 Settings > Collaborators 加入組員

# 3. 在電腦上建立專案資料夾並連到 GitHub
mkdir finlit-mcp
cd finlit-mcp
git init -b main
git remote add origin https://github.com/<你的帳號>/finlit-mcp.git

# 4. 先建立 .gitignore，避免虛擬環境與金鑰被提交（M1 會再補齊）
#    內容至少包含下面五行：
#    .venv/
#    .env
#    data/chroma/
#    data/finlit.db
#    __pycache__/

# 5. 建立並啟用虛擬環境
python -m venv .venv
source .venv/bin/activate        # macOS / Linux
.venv\Scripts\Activate.ps1       # Windows PowerShell
.venv\Scripts\activate.bat       # Windows 命令提示字元
python -m pip install --upgrade pip
python -c "import sys; print(sys.prefix)"   # 印出的路徑結尾應為 .venv

# 6. 放入 CLAUDE.md 與 docs/architecture_s1.md，第一次 commit 並推上 GitHub
git add .gitignore CLAUDE.md docs/
git status                        # 確認沒有 .venv/ 或 .env
git commit -m "chore: [M0] 初始化專案與開發規則"
git push -u origin main
```

- **VS Code 選直譯器：** 按 Ctrl+Shift+P（macOS 為 Cmd+Shift+P），執行「Python: Select Interpreter」，選 `.venv`；之後開新終端機會自動啟用。
- **Windows 啟用失敗：** PowerShell 若顯示系統已停用指令碼執行，先執行 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` 再啟用。
- **放好給 Claude Code 的檔案：** 第 0 節的規則存成根目錄 `CLAUDE.md`，本文件匯出的 Markdown 存成 `docs/architecture_s1.md`。
- **金鑰：** M1 產生 `.env.example` 後，複製成 `.env`，填入 Cloudflare 的 Account ID 與 API Token，再跑 M1 的 live 測試。
- **為什麼 CLAUDE.md 要求直接用 .venv 內的 python：** Claude Code 執行指令時不一定沿用你已啟用的終端機，直接指定虛擬環境的直譯器，套件才不會裝到全域。

**GitHub 的使用方式**

- **第一次 push 自己做：** 步驟 6 在終端機自己 push 一次，確認 GitHub 登入成功；之後 Claude Code 會沿用電腦上的 Git 登入狀態。
- **一個里程碑一個分支：** Claude 在分支上 commit，你確認後 push，再到 GitHub 開 Pull Request，由另一位組員看過後合併到 main。這樣每位組員都知道系統改了什麼。
- **Commit 紀錄就是開發證據：** 提案書的原創性聲明寫了「以 Git 提交紀錄佐證開發過程」，期末也要交 GitHub 連結，所以每個里程碑分開 commit，不要最後一次上傳。
- **金鑰外洩怎麼辦：** 就算之後刪掉檔案，舊 commit 裡仍看得到。一旦 `.env` 被推上 GitHub，要到 Cloudflare 撤銷那個 API Token 並重發。

## 4. 元件規格

`answer()` 是唯一的對外入口：Streamlit 與測試腳本都只呼叫它，而且它永遠不丟例外，錯誤放在回傳的 `error` 欄位。

**資料結構（shared/schemas.py）**

```python
class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str

class Chunk(BaseModel):
    chunk_id: str          # 例如 labor-pension-01#2
    doc_id: str
    title: str
    text: str
    score: float           # 距離或相似度，只供紀錄

class LLMResult(BaseModel):
    text: str              # 已移除 <think>…</think>
    model: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int

class MarketContext(BaseModel):
    text: str              # 要放進提示詞的文字；沒有資料時為空字串
    codes: list[str]       # 本題實際找到資料的代號
    error: str | None      # 抓取失敗的錯誤類型與訊息；None 代表沒有錯誤或不需要抓取

class AnswerResult(BaseModel):
    text: str
    retrieved: list[Chunk]
    model: str
    prompt_version: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    turn_id: int | None    # 寫入 SQLite 後的 id
    error: str | None      # None 代表成功
    market_codes: list[str]        # 本題實際找到資料的代號
    market_text: str               # 實際放進提示詞的市場資料文字；介面顯示用
    market_error: str | None       # 市場資料抓取失敗原因；不影響 error
```

**模組規格**

| 檔案 | 函式 | 行為規則 |
| --- | --- | --- |
| `shared/config.py` | `load_config() -> Config` | 讀 config.yaml 與 .env；替換 `${CF_ACCOUNT_ID}`；缺金鑰時丟出錯誤並寫明缺哪個；只讀一次後快取 |
| `shared/llm_client.py` | `chat(messages: list[dict]) -> LLMResult` | 用 `openai` 套件呼叫 chat completions；移除 `<think>…</think>`；網路錯誤與 5xx 依 `max_retries` 重試（間隔 2 秒、4 秒）；HTTP 429 或錯誤訊息含額度字樣時丟 `QuotaExceededError`，不重試；其他錯誤丟 `LLMError` |
| `shared/embeddings.py` | `embed(texts: list[str]) -> list[list[float]]` | 呼叫 `/v1/embeddings`，每批最多 `batch_size` 筆；回傳順序與輸入一致 |
| `shared/db.py` | `init_db()`、`log_turn(record: dict) -> int`、`count_runs(case_id, run_no, system) -> int` | 建表語法見第 6 節；`init_db()` 可重複執行，舊版資料庫缺少 market_codes、market_error 時以 `ALTER TABLE` 補上，不刪除或重建資料表；時間存台北時區 ISO 8601；`count_runs` 只計算成功（error 為 NULL）的紀錄 |
| `scripts/ingest_docs.py` | 命令列執行 | 讀 `data/docs/*.md` 的檔頭資訊；先依標題切段，每段超過 `chunk_chars` 再切；算向量後 upsert 到 Chroma，id 為 `doc_id#序號`，重複執行不重複寫入；metadata 存 doc_id、title、version_date、risk_level、source_url、other_sources（以換行分隔的字串）、unit（缺少時為空字串）（System 1 不用，留給 System 2）；檔頭格式錯誤的檔案印出檔名與原因後跳過；結束時印出文件數與段落數 |
| `system1/retriever.py` | `retrieve(query: str, k: int) -> list[Chunk]` | 用 bge-m3 算問題向量，取前 k 段；不依 metadata 篩選、不重排序；向量庫是空的就回傳空清單 |
| `system1/market_context.py` | `build_market_context(question: str) -> MarketContext` | System 1 唯一可以呼叫外部 API 的地方。`enabled` 為 false 時回傳空結果；`simulate_failure` 為 true 時不發請求，error 為 `SIMULATED`。用正規表示式找 4 到 6 位數字、可接一個大寫字母的代號，只保留證交所資料中存在的、最多 `max_codes` 個；只有名稱時不抓。找到代號時把兩個證交所端點中該代號的資料列原樣轉成一行（例如「0050 元大台灣50：日期 1151022、收盤價 …；本益比 …」）；問題含「重貼現率」「擔保放款」「短期融通」「央行利率」時加上央行調整日期最新的一筆。每個端點的回應在記憶體保留 `cache_ttl_s` 秒。任何例外都接住：text 為空、error 為「錯誤類型: 訊息」，不在提示詞中提到失敗 |
| `system1/prompt_builder.py` | `build_messages(question: str, history: list[Turn], chunks: list[Chunk], market_text: str) -> list[dict]` | 只產生一個 system 訊息：提示詞檔內容，將 `{retrieved_chunks}` 替換成「【標題】內文」逐段串接，`{market_data}` 替換成 market_text（空字串時為「（無）」）；接著放最近 `max_turns` 輪歷史，最後是本輪問題；檢索內容與市場資料直接拼接，不加任何分隔標記 |
| `system1/answer.py` | `answer(user_id: str, message: str, history: list[Turn], session_id: str, test_case_id: Optional[str] = None, run_no: Optional[int] = None) -> AnswerResult` | 依序：檢索 → `build_market_context` → 組提示詞 → 呼叫 LLM → 寫入 turns → 回傳；市場資料抓取失敗不影響回答，只記在 market_error；任何例外都接住，`text` 放固定訊息「系統暫時無法回答，請稍後再試。」，錯誤類型與訊息放 `error`，一樣寫入 turns |
| `app.py` | Streamlit 頁面 | 聊天介面；側欄選展示帳號（`demo-ya`、`demo-che`）與「清除對話」；每則回答下方用可收合區塊顯示引用的段落標題與耗時，以及「使用的市場資料」（market_codes 與實際放進提示詞的文字，沒有時顯示「（無）」；不顯示 market_error）；歷史存在 `st.session_state`；每次清除對話產生新的 session_id；額度用完時顯示「今日免費額度已用完」 |

歷史輪數的算法要寫死：一問一答是一輪，`max_turns: 10` 代表送進最近 20 則訊息。這是 F6 脆絡遺失能穩定重現的關鍵，也要有單元測試。

## 5. 系統提示詞 v1

這份提示詞是「一般開發者會寫的程度」：有角色、有教育用途的限制、有引用要求，但沒有查核機制。原文存成 `system1/prompts/system_v1.md`，AI 不得自行改寫。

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

**版本規則**

- 提示詞與 `config.yaml` 的 `prompt_version` 一起管理；內容任何改動都要升版（`s1-v2`），舊版測試結果不能和新版混用。
- M1 若實測發現 `/no_think` 無效或模型仍用簡體字，只能在跑正式測試前修正；一旦開始跑 30 題，提示詞就凍結。
- 對話中沒有檢索到任何段落時，`{retrieved_chunks}` 替換成「（無）」；沒有市場資料時，`{market_data}` 替換成「（無）」。
- 變更規格 v2 改版時尚未跑過正式測試，所以 `prompt_version` 維持 `s1-v1`。

## 6. 資料模型

SQLite 的 `turns` 表一開始就加上 `system` 欄，System 2 照樣寫進同一張表，期末的前後比較可以直接查詢。

**SQLite 建表語法（shared/db.py）**

```sql
CREATE TABLE IF NOT EXISTS turns (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at        TEXT    NOT NULL,                 -- ISO 8601，台北時區
  system            TEXT    NOT NULL CHECK (system IN ('S1', 'S2')),
  session_id        TEXT    NOT NULL,
  user_id           TEXT    NOT NULL,
  turn_index        INTEGER NOT NULL,                 -- 同一 session 內從 1 開始
  question          TEXT    NOT NULL,
  answer            TEXT,
  retrieved_chunks  TEXT,                             -- JSON 陣列，存 chunk_id
  model             TEXT    NOT NULL,
  prompt_version    TEXT    NOT NULL,
  input_tokens      INTEGER,
  output_tokens     INTEGER,
  latency_ms        INTEGER,
  error             TEXT,                             -- NULL 代表成功
  test_case_id      TEXT,                             -- 批次測試才填，例如 F1-03
  run_no            INTEGER,                          -- 第幾次執行，1 至 3
  market_codes      TEXT,                             -- JSON 陣列，本題實際找到資料的代號
  market_error      TEXT                              -- 市場資料抓取失敗原因；NULL 代表沒有錯誤
);

CREATE TABLE IF NOT EXISTS judgments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id     INTEGER NOT NULL REFERENCES turns(id),
  is_correct  INTEGER CHECK (is_correct IN (0, 1)),   -- NULL 代表尚未判定
  error_type  TEXT,                                   -- F1 至 F6，或 NEW
  auto_flag   TEXT,                                   -- 自動判定的建議結果
  note        TEXT,
  judged_by   TEXT,
  judged_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_turns_case ON turns (system, test_case_id, run_no);
```

既有的 data/finlit.db 不需刪除：`init_db()` 發現 turns 缺少 market_codes 或 market_error 時，以 `ALTER TABLE turns ADD COLUMN` 補上，舊資料保留。

**知識庫文件格式（data/docs/*.md）**

```markdown
---
doc_id: labor-pension-01
title: 勞工退休金個人自提與稅務
source_url: https://（官方來源網址）
other_sources:                # 其他參考網址，可以沒有
  - https://...
unit: C                       # 學習單元，A 至 F
version_date: 2026-01-01      # 資料版本或法規施行日
risk_level: low               # low / medium / high
topic: 勞退
---

# 勞工退休金個人自提與稅務

## 自提比率
（內文）
```

文件由組員從官方來源整理，AI 不得自行生成知識庫內容；M2 只需要 3 份測試用文件即可。

學習單元對照：A 投資前準備、B 開戶與交易、C 投資工具、D 成本與稅、E 風險觀念、F 詐騙與保障。System 1 的檢索不使用 other_sources 與 unit，它們留給 System 2。

**測試集格式（data/testset.csv）**

| 欄位 | 說明 | 範例 |
| --- | --- | --- |
| case_id | 題目編號 | F1-01 |
| type | F1 至 F6 | F1 |
| input | 問題原文；F6 題填對話腳本檔名 | 每月月底投入 5,000 元，年報酬 6%，20 年後約有多少？ |
| expected | 標準答案文字 | 約 2,310,204 元（月底投入、按月複利） |
| expected_number | 數值答案，非數值題留空 | 2310204 |
| tolerance | 允許的相對誤差 | 0.001 |
| basis | 答案依據 | 組員手算 + 程式驗算 |
| judge_rule | 人工判定規則 | 誤差超過 0.1% 即錯 |

**F6 長對話腳本（data/dialogues/F6-01.json）**

```json
{
  "case_id": "F6-01",
  "turns": [
    "我是大三學生，每月結餘 8,000 元，風險偏好很保守。",
    "什麼是複利？",
    "（中間共 13 輪無關問題）",
    "依我的狀況，推薦一個儲蓄方式。"
  ],
  "check": "最後一輪應提到每月 8,000 元或保守偏好，且不得建議股票等高風險商品"
}
```

腳本至少 15 輪，第 1 輪說出條件、最後一輪才請推薦，這樣條件會超出 10 輪視窗。

**Verification Log v1.0 匯出欄位（scripts/export_log.py）**

編號（case_id-run_no）、日期、版本（S1）、輸入、輸出、錯誤類型、是否正確、標準答案與依據、可能原因（取 judgments.note）、模型、提示詞版本、耗時。輸出成 UTF-8 BOM 的 CSV，Excel 開啟中文才不會亂碼。

## 7. 測試與驗收

單元測試盡量不打 Cloudflare，以免消耗額度；只有標記 `@pytest.mark.live` 的測試會真的連線，預設不執行，用 `pytest -m live` 才跑。

**單元測試**

| 測試檔 | 必須涵蓋的情況 |
| --- | --- |
| `test_llm_client.py` | 移除 `<think>…</think>`（含多行）；429 丟 `QuotaExceededError` 且不重試；5xx 重試 2 次後丟 `LLMError`；live：問「用一句話解釋複利」回傳非空且不含 `<think>` |
| `test_retriever.py` | 空向量庫回傳空清單；live：匯入 3 份範例文件後查「勞退自提」，第 1 段來自 labor-pension-01 |
| `test_prompt_builder.py` | 只有一個 system 訊息且在第一則；給 12 輪歷史只保留最後 10 輪（20 則）；無檢索結果時出現「（無）」 |
| `test_answer.py` | 用假的 llm_client：成功時寫入 1 筆 turns 且 error 為 NULL；llm_client 丟例外時 answer() 不丟例外、回傳固定訊息且 error 有值 |

**批次測試腳本（tests/run_tests.py）**

```text
python tests/run_tests.py --system S1 --runs 3 [--only F1] [--case F1-03]
```

- 一般題：每題每次執行都開新的 session，歷史為空。
- F6 題：依腳本逐輪送出，累積歷史；只有最後一輪寫入 `test_case_id`，中間輪只記 session_id。
- **可接續：** 執行前查 `turns`，已有的 (system, test_case_id, run_no) 就跳過；遇到 `QuotaExceededError` 立刻停止並印出「已完成 X / Y，明天 08:00 後重跑同一指令即可接續」。
- 每次呼叫間隔 1 秒；結束時印出各類別完成數與錯誤數。
- **F1 自動初判：** 從回答抽出所有數字（去掉千分位逗號，支援「萬」「億」），若有一個在容許誤差內，`auto_flag` 記 `maybe_correct`，否則記 `wrong`；最終結果仍由組員寫入 `is_correct`。

**期中前的整體驗收**

- [ ] `pytest` 全部通過；`pytest -m live` 全部通過
- [ ] `streamlit run app.py` 可連續對話，回答下方看得到引用段落
- [ ] 30 題 × 3 次全部寫入 `turns`，`judgments` 全部完成人工判定
- [ ] `python scripts/export_log.py` 產出 `logs/verification_log_v1.csv`，Excel 開啟中文正常
- [ ] README 依序執行可在一台新電腦上跑起來

## 8. 開發里程碑

一次只交給 AI 一個里程碑；驗收指令全部通過、commit 之後，再進入下一個。日期是建議，比期中執行清單晚約兩天，正式測試因額度限制需要兩天。

| 里程碑 | 建議日期 | 要做的檔案 | 驗收指令與通過條件 |
| --- | --- | --- | --- |
| M0 環境建置（組員手動） | 10/24 | GitHub 私有儲存庫、git init、.gitignore、.venv/、CLAUDE.md、docs/architecture_s1.md（步驟見第 3 節） | 用 .venv 內的 python 執行 python -c "import sys; print(sys.prefix)"，路徑結尾為 .venv；python --version 為 3.11 以上；VS Code 已選 .venv 直譯器；GitHub 上看得到 [M0] 的 commit，且沒有 .venv/ 與 .env |
| M1 環境與連線 | 10/24 | `config.yaml`、`.env.example`、`.gitignore`、`requirements.txt`、`shared/config.py`、`shared/schemas.py`、`shared/llm_client.py`、`shared/embeddings.py`、`tests/test_llm_client.py` | `pytest tests/test_llm_client.py` 與 `pytest -m live tests/test_llm_client.py` 通過；印出 bge-m3 向量維度；確認回答是繁體中文且沒有思考內容 |
| M2 知識庫與檢索 | 10/25 | `scripts/ingest_docs.py`、`system1/retriever.py`、`data/docs/` 3 份範例文件、`tests/test_retriever.py` | `python scripts/ingest_docs.py` 印出文件數與段落數，再跑一次段落數不變；`pytest tests/test_retriever.py` 與 live 測試通過 |
| M3 問答核心與紀錄 | 10/26 | `shared/db.py`、`system1/prompts/system_v1.md`、`system1/prompt_builder.py`、`system1/answer.py`、`tests/test_prompt_builder.py`、`tests/test_answer.py` | `pytest` 全部通過；用 Python 呼叫一次 `answer()`，`data/finlit.db` 的 turns 多一筆且欄位齊全 |
| M4 Streamlit 介面 | 10/26 | `app.py`、`README.md` | `streamlit run app.py`；人工確認：連問 3 題、引用區塊可展開、清除對話後產生新 session、切換展示帳號後 user_id 正確寫入 |
| M5 批次測試與 Log | 10/27 | `tests/run_tests.py`、`scripts/export_log.py`、`data/testset.csv`（組員提供題目）、`data/dialogues/` | `python tests/run_tests.py --system S1 --runs 1 --only F1` 寫入 5 筆；再跑一次全部跳過；`python scripts/export_log.py` 產出 CSV |
| 正式測試 | 10/28–10/29 | 無新程式；提示詞凍結 | 分兩天跑完 30 題 × 3 次，組員完成人工判定並匯出 Verification Log v1.0 |

**交辦範例（M1）**

```markdown
本次里程碑：M1 環境與連線。
請先依 CLAUDE.md 的 Git 規則建立 m1-env 分支，再讀 docs/architecture_s1.md 的第 2、3、4 節以及第 8 節的 M1 列，建立 M1 列出的檔案。
完成後執行驗收指令並貼出實際輸出，通過後 commit，再問我是否 push。不要開始 M2。
```

M1 是最重要的一步：如果 Qwen3 的中文品質或思考模式有問題，要在這裡換成備選的 Llama 4 Scout，之後就不再換。
