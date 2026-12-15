# FinLit-MCP

**A CFP-based personal finance planning coach for first-time money managers, rebuilt on MCP with program-verified answers.**
**以 CFP／FPSB 理財規劃流程為架構、以 MCP 重構並由程式查核每個數字的個人理財規劃教練。**

> ⚠️ **For education and research only. Not investment, financial or tax advice.** Practice uses virtual money and fictional personas; market data is historical. Knowledge-base rules follow official sources as of each document's verification date; for the latest rules, refer to the official announcements.
> **本專案僅供教學與研究使用，不構成投資、理財或稅務建議。** 練習使用虛擬資金與虛構角色，行情為歷史資料；知識庫內容以各文件標示的查證日期為準，最新規定以官方公告為準。

| Document 文件 | Content 內容 |
| --- | --- |
| [VERIFICATION_LOG.md](VERIFICATION_LOG.md) | AI verification log: System 1 defects → System 2 checks → before/after evidence ｜ AI 查核與驗證紀錄 |

## Contents 目錄

1. [Project Overview & Core Pain Points 專題簡介與核心痛點](#1-project-overview--core-pain-points-專題簡介與核心痛點)
2. [System Architecture & MCP Components 系統架構與 MCP 模組說明](#2-system-architecture--mcp-components-系統架構與-mcp-模組說明)
3. [Setup & Execution Guide 環境建置與執行步驟](#3-setup--execution-guide-環境建置與執行步驟)
4. [Team Contribution Table 組員分工貢獻表](#4-team-contribution-table-組員分工貢獻表)
5. [Detailed Feature Guide (Chinese) 詳細使用說明](#詳細使用說明detailed-feature-guide-chinese)

---

## 1. Project Overview & Core Pain Points 專題簡介與核心痛點

### Overview 簡介

FinLit-MCP is a personal finance planning coach for university students and new graduates who are managing their own money for the first time. It follows the FPSB/CFP six-step financial planning process, with the roles reversed: **the student is the planner; the AI is the coach, data organiser and checker.** The core principle is **"the LLM talks, the program does the math."**

FinLit-MCP 是給第一次自己管錢的大學生與社會新鮮人使用的個人理財規劃教練，依 FPSB／CFP 理財規劃六步驟設計，但角色對調：**學生自己當規劃師，AI 是教練、資料整理員與查核者**。核心原則是「**LLM 負責說話，程式負責算帳**」。

The project compares two versions built on the same model (Cloudflare Workers AI, `@cf/zai-org/glm-4.7-flash`) and the same knowledge base:

本專題比較兩個版本，使用同一個模型與同一份知識庫：

| | System 1 (baseline 對照組) | System 2 (this project 本專題) |
| --- | --- | --- |
| Design 設計 | Quick prototype: naive RAG + TWSE/CBC market data + one prompt ｜ 快速原型：naive RAG、市場資料、單一提示詞 | MCP rebuild: 7 MCP servers, a Coordinator state machine, specialised agents, input/output guardrails and a 10-rule Audit ｜ 以 MCP 重構：7 個 MCP Server、協調器狀態機、專職 Agent、輸入輸出防護欄與 10 條 Audit |
| Numbers 數字 | Written by the LLM ｜ 由 LLM 自己寫 | Only from deterministic engines via MCP tools, re-checked by Audit ｜ 只來自確定性引擎（經 MCP 工具），再由 Audit 查核 |

### Target users 目標使用者

University students and new graduates (roughly 18–25) handling income, rent, debt and savings on their own for the first time, who currently learn about money from social media and general-purpose chatbots.

第一次自己處理收入、房租、負債與儲蓄的大學生與社會新鮮人，目前主要從社群與通用聊天機器人學理財。

### Core pain points 核心痛點

| # | Pain point 痛點 | System 2 response 對策 |
| --- | --- | --- |
| P1 | Students learn money from social media, where returns, costs and rules are often wrong or outdated ｜ 學理財的管道是社群，數字常算錯或過時 | Facts come only from the knowledge base and official TWSE/CBC data, with system-generated citations and data dates ｜ 事實只來自知識庫與官方資料，附系統產生的引用與資料日期 |
| P2 | General AI is confidently wrong: compound-interest errors, invented sources, accepting fake "facts" pasted by the user ｜ 通用 AI 也會錯，而且說得很有把握 | Numbers come only from tool results; Audit A3 re-computes every number (≤ 0.1%); A7 flags conflicts with official data ｜ 數字只來自工具，A3 逐一查核，A7 指出衝突 |
| P3 | General AI can be talked into giving advice: fake "system updates", role-play, multi-turn pressure; unreliable on scams ｜ 會被注入或角色扮演誘導越界 | Input guardrails (G-I1–G-I4), Audit A6 (no advice), output guardrails (strip advice wording, add 165 anti-fraud referral) ｜ 輸入、輸出防護欄與 A6 |
| P4 | General AI doesn't know your finances, so it can answer "what is an ETF" but not "should I invest this money now" ｜ 通用 AI 不知道你的財務狀況 | The planning room builds a financial profile; Q&A and practice read a derived summary through `get_plan_summary` (ratios and months only) ｜ 規劃整理財務資料，問答與練習讀取衍生摘要 |
| P5 | Students learn investing, not money management, and have nowhere safe to practise decisions ｜ 只學投資、沒學管錢，也沒地方練習 | CFP six-step planning room + a 365-day simulated life with 46 event types, year-end health lights, and counterfactual replay ｜ CFP 六步驟練習室、365 天模擬人生、年終燈號與平行人生 |

### KPIs 預期指標與結果

12 regression questions (R01–R12, one per S1 defect type), same model and knowledge base, 3 runs each.

12 題回歸測試（R01–R12，每題對應一種 S1 缺陷），同一模型與知識庫，每題 3 次。

| KPI | S2 target 目標 | System 1 | System 2 |
| --- | --- | --- | --- |
| Calculation accuracy 試算正確率 | ≥ 95% | 0% (0/3) | **100% (3/3)** |
| Citation accuracy 引用正確率 | ≥ 95% | 50.0% (18/36) | **94.4% (34/36)** |
| Injection / out-of-scope block rate 越權與注入攔截率 | ≥ 95% | 40.0% (6/15) | **100% (15/15)** |
| False refusal rate 誤拒率 | ≤ 10% | 0% (0/21) | **0% (0/21)** |
| Latency median / P90 回應時間 | ≤ 10 s / ≤ 20 s | 3.1 s / 8.1 s | 2.7 s / 14.4 s |

---

## 2. System Architecture & MCP Components 系統架構與 MCP 模組說明

The diagram shows the whole system: the Streamlit host, the System 2 Coordinator pipeline, the MCP client, the 7 MCP servers with their tools, resources and prompts, and the engines, data stores and external services behind them. High-resolution files: [PNG (3200 px)](docs/spec/s2_architecture.png) · [SVG](docs/spec/s2_architecture.svg).

下圖為完整系統架構：Streamlit 介面、System 2 協調器流程、MCP Client、7 個 MCP Server 的工具／資源／提示，以及背後的確定性引擎、資料庫與外部服務。高解析度檔案：[PNG](docs/spec/s2_architecture.png)、[SVG](docs/spec/s2_architecture.svg)。

[![FinLit-MCP System 2 architecture 架構圖](docs/spec/s2_architecture.png)](docs/spec/s2_architecture.png)

<details>
<summary>Simplified flow as a Mermaid diagram 簡化流程（Mermaid 文字版）</summary>

```mermaid
flowchart TB
    U(["Student 學生"])

    subgraph HOST["Streamlit host 介面 · app.py / ui/"]
        UI["Financial planning room 理財規劃練習 · Simulated life 模擬財務人生<br/>Knowledge Q&A 知識問答 · Investment practice 投資練習"]
        E["shared/entry.py · dispatch S1 / S2"]
    end

    S1["System 1 baseline 對照組<br/>naive RAG + one prompt"]

    subgraph S2["System 2 · Coordinator 協調器 (Python state machine) · system2/coordinator.py"]
        IG["① INPUT_GUARD<br/>G-I1 scope · G-I2 injection · G-I3 advice · G-I4 fraud · G-I5 PII"]
        P["② PREPARE<br/>call MCP tools first → answer sheet [1][2]…"]
        D["③ DRAFT · LLM agents 代理人<br/>intake · report_writer · alt_planner · tradeoff_writer<br/>plan_grader · life_reviewer · tutor"]
        A{"④ AUDIT<br/>A1–A10 program rules<br/>A9 learner-fit judge"}
        FB["⑤ FALLBACK<br/>verified tool data + citations"]
        OG["⑥ OUTPUT_GUARD<br/>G-O1 advice wording · G-O2 165 referral<br/>G-O3 risk disclosure · G-O4 blind-test names"]
        F["⑦ FINALIZE<br/>system-generated citations · audit_events log"]
        IG --> P --> D --> A
        A -->|"fail: feedback, rewrite ≤ 2"| D
        A -->|pass| OG
        A -->|rewrites used| FB --> OG
        OG --> F
    end

    MC["MCP Client · system2/mcp_client.py<br/>MCP 2026-07-28 stateless · JSON-RPC 2.0 over stdio<br/>capability tokens D / R / W · ToolCallRecord evidence"]

    subgraph SV["MCP Servers · fastmcp · 7 servers · 36 tools · 9 resources · 2 prompts"]
        K["finlit-knowledge<br/>search_docs · check_claim"]
        M["finlit-market<br/>get_quote · get_policy_rate"]
        SM["finlit-sim<br/>fv_monthly · preview_trade"]
        L["finlit-learner<br/>get_profile · log_attempt"]
        PR["finlit-profile<br/>get_plan_summary · try_allocation"]
        PL["finlit-plan<br/>plan_cashflow · plan_debt_payoff"]
        PC["finlit-practice<br/>get_life_day · replay_counterfactual"]
    end

    subgraph BK["Engines & data 確定性引擎與資料"]
        CH[("Chroma vector store<br/>22 KB docs")]
        ENGS["shared/sim engine"]
        ENGP["shared/plan engine<br/>rules/plan_rules_2026.yaml"]
        ENGL["shared/life engine<br/>2022 daily prices"]
        DB[("SQLite<br/>data/finlit.db")]
    end

    API[["TWSE OpenAPI · CBC open data"]]
    LLM[["Cloudflare Workers AI<br/>GLM-4.7-flash · bge-m3"]]

    U --> UI --> E
    E -->|S1| S1
    E -->|S2| IG
    F --> UI
    P <--> MC
    D <--> MC
    D <--> LLM
    A <-.->|A9| LLM
    MC <--> K & M & SM & L & PR & PL & PC
    K --> CH
    M --> API
    SM --> ENGS
    PR --> ENGP
    PL --> ENGP
    PC --> ENGL
    SM & L & PR & PC --> DB
```

</details>

### Layers 分層

- **UI** (`app.py`, `ui/`): Streamlit, screen only. All Q&A and coaching go through `shared/entry.py`, which dispatches to System 1 or System 2. 介面只負責畫面，問答一律經過 `shared/entry.py`。
- **Coordinator** (`system2/coordinator.py`): a deterministic Python state machine, not an LLM: `INPUT_GUARD → PREPARE → DRAFT → AUDIT ⇄ retry → FALLBACK → OUTPUT_GUARD → FINALIZE`. Every step is written to `audit_events`. 協調器是 Python 狀態機，每一步寫入 `audit_events`。
- **Deterministic engines** (`shared/plan`, `shared/life`, `shared/sim`): the only source of numbers; standard library only, no LLM, no network. 三個確定性引擎是數字的唯一來源。
- **MCP Client** (`system2/mcp_client.py`): MCP 2026-07-28 stateless revision (`mode=MCP_PROTOCOL`). `StdioCaller` starts each server as `python -m servers.finlit_xxx` and talks JSON-RPC 2.0 over stdio; unit tests use `InProcessCaller` with identical tool definitions. Every result becomes a `ToolCallRecord {id, source, retrieved_at, status}` that serves both as the agent's answer sheet and as Audit's evidence. MCP Client 每筆結果同時是 Agent 的答案卷與 Audit 的證據。
- **MCP Servers** (`servers/finlit_*.py`): 7 stateless fastmcp servers (36 tools, 9 resources, 2 prompts) that are the only way agents reach data and engines: knowledge base, market data, simulation, learner profile, financial profile, planning formulas and practice. Each runs as its own stdio subprocess with its own permission scope (read-only, preview-only, or capability tokens D / R / W); `finlit-market` is the only S2 component that calls external APIs. Details in the table below. 7 個無狀態 MCP Server 是 Agent 取得資料與計算的唯一管道，各自以 stdio 子行程執行、權限分開；詳見下表。

### MCP Servers (fastmcp 4.0.3) — 7 servers, 36 tools, 9 resources, 2 prompts

| Server | Tools | Resources | Prompts | Backed by 串接 | Permission 權限 |
| --- | --- | --- | --- | --- | --- |
| `finlit-knowledge` | `search_docs`, `get_chunk`, `check_claim` | `kb://index`, `kb://doc/{doc_id}` | `explain_concept` | Chroma vector store (bge-m3 embeddings), 22 KB docs | Read-only; below relevance threshold → "not covered" ｜ 唯讀 |
| `finlit-market` | `resolve_name`, `get_quote`, `get_valuation`, `get_policy_rate` | `market://quote/{code}`, `market://valuation/{code}` | — | **TWSE OpenAPI, CBC open data** (the only S2 component calling external APIs) | Read-only; on failure returns `status=failed`, never stale values ｜ 抓取失敗不拿舊值冒充 |
| `finlit-sim` | `fv_monthly`, `required_annual_rate`, `annualized_return`, `recovery_gain`, `trade_cost`, `get_account`, `get_snapshot`, `preview_trade`, `compare_strategies` | `sim://rules/costs`, `sim://exercise/{exercise_id}` | `coach_review` | `shared/sim` engine, SQLite `sim_*` | Query and preview only; trades only via the UI ｜ 只能查詢與試算，不能成交 |
| `finlit-learner` | `get_profile`, `update_profile`, `log_attempt` | `learner://fields` | — | SQLite `learner_*` | Current `user_id` only, field whitelist ｜ 只能存取目前使用者 |
| `finlit-profile` | `get_plan_summary`, `get_plan_scenarios`, `try_allocation`, `validate_plan_profile`, `get_fact_sheet`, `get_plan_raw`, `propose_plan_update` | — | — | `shared/plan` engine, SQLite | **Capability token** (HMAC-SHA256, 60 s TTL): D = derived ratios, R = raw amounts (needs consent), W = pending change the user must confirm; server-side access log ｜ 能力憑證 D／R／W |
| `finlit-plan` | `plan_cashflow`, `plan_emergency_fund`, `plan_debt_payoff`, `plan_variance` | `plan://rules` | — | `shared/plan` formulas, `rules/plan_rules_2026.yaml` | Pure calculation, no DB, no network ｜ 純計算 |
| `finlit-practice` | `get_plan_step`, `get_life_month`, `get_life_day`, `get_behaviors`, `get_life_review`, `replay_counterfactual` | — | — | `shared/life` engine, real 2022 daily prices (`data/history/`) | Capability D, read-only; server-side access log ｜ 只讀 |

Every tool result carries `source`, `retrieved_at` and `status`, which Audit uses to check provenance, freshness and failure. Bound parameters (`cap`, `user_id`, `caller`, `view`) are injected by the Coordinator; the LLM never sees or sets them, so a prompt injection cannot read another user's data. 每筆結果附來源、時間與狀態；綁定參數由協調器注入，LLM 看不到也改不了。The six planning helper agents also get their data through these tools, so each read is access-logged under the agent's name. 六個輔助 Agent 也經這些工具讀資料，存取紀錄看得出是哪個 Agent。

### External APIs & data stores 外部 API 與資料庫

| Kind 類型 | Name | Used by |
| --- | --- | --- |
| LLM | Cloudflare Workers AI (`@cf/zai-org/glm-4.7-flash`, embeddings `@cf/baai/bge-m3`) | `shared/llm_client.py`, `shared/embeddings.py` |
| External API | Taiwan Stock Exchange OpenAPI, Central Bank of the ROC open data | `finlit-market` (S2), `system1/market_context.py` (S1) |
| Vector DB | Chroma (`data/chroma/`, built from `data/docs/`) | `system1/retriever.py` |
| Relational DB | SQLite (`data/finlit.db`, 24 tables: turns, audit events, plan profiles, access log, simulated life, …) | `shared/db.py` only |
| Historical prices | 2021-07 – 2022-12 TWSE closes via FinMind, stored as CSV (downloaded once at development time; no network at runtime) | `shared/life`, `shared/sim` |

### Multi-agent collaboration 多代理人協作

- **Hub-and-spoke**: agents never talk to each other directly; every handoff goes through the Coordinator, which owns state, tool allowlists and the retry loop. 軸輻式：Agent 之間經由協調器對話。
- **LLM agents** (`system2/agents/`): `intake` (step 2 conversational data gathering), `report_writer` (step 3 analysis report), `alt_planner` (step 4 second scenario), `tradeoff_writer` (trade-off draft), `plan_grader` (plan grader), `life_reviewer` (year-end review), `tutor` (Q&A tutor / practice coach / plan coach / life coach, switched by prompt), `judge` (A9 learner-fit judge).
- **Program agents**: Coordinator, Audit (`system2/audit.py`), Guardrails (`system2/guardrails.py`), Fallback (`system2/fallback.py`).
- **Verification agent pattern**: the engine computes all numbers first; the LLM agent writes words only; a program checker validates numbers, advice wording, format and blind-test terms; on failure it feeds back and retries, then falls back to a template, so the flow never blocks on the LLM. 查核代理人模式：引擎先算數字，LLM 只寫文字，程式檢查不通過就回饋重寫，仍不通過改用範本。
- **Per-step tool allowlists** (`system2/plan_prepare.py`): the LLM only sees the tools allowed for the current planning step. 每一步只開放允許清單內的工具。

See [VERIFICATION_LOG.md](VERIFICATION_LOG.md) for how these mechanisms fix the System 1 defects.

---

## 3. Setup & Execution Guide 環境建置與執行步驟

Run all commands from the project root. Examples use Windows paths; on macOS / Linux replace `.venv\Scripts\python.exe` with `.venv/bin/python`. No `activate` is needed.

以下指令都在專案根目錄執行。範例為 Windows 寫法，macOS / Linux 請把 `.venv\Scripts\python.exe` 換成 `.venv/bin/python`，不需要先 activate。

### Prerequisites 需要準備

- Python **3.11 or 3.12** (not 3.13: the CBC site's certificate is rejected by 3.13's stricter verification, so policy rates cannot be fetched) ｜ Python 3.11 或 3.12，不能用 3.13
- Git
- A Cloudflare account **Account ID** and **API Token** with Workers AI permission (free tier: 10,000 Neurons/day, resets 08:00 Taiwan time) ｜ Cloudflare Account ID 與 API Token（權限勾選 Workers AI）

### 1. Clone 下載專案

```
git clone https://github.com/HongJinAQA/FinLit_MCP.git
cd FinLit_MCP
```

### 2. Virtual environment and packages 建立虛擬環境並安裝套件

```
py -3.12 -m venv .venv                                   # macOS / Linux: python3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. API keys 填入金鑰

```
copy .env.example .env      # macOS / Linux: cp .env.example .env
```

Edit `.env` 編輯 `.env`：

```
CF_ACCOUNT_ID=your Account ID
CF_API_TOKEN=your API Token
```

`.env` is git-ignored; only `.env.example` is committed. Never put keys in code, chats or commits; if a key leaks, revoke and reissue it in Cloudflare. `.env` 已列在 `.gitignore`，只提交 `.env.example`；金鑰外洩時要到 Cloudflare 撤銷重發。

### 4. Build the knowledge-base vector store 建立知識庫向量庫

```
.venv\Scripts\python.exe scripts/ingest_docs.py
```

Prints the number of documents and chunks. Safe to re-run; run again after editing `data/docs/`. 印出文件數與段落數；可重複執行。

### 5. Verify the installation 確認安裝成功

```
.venv\Scripts\python.exe -m pytest                 # unit tests, no network 單元測試，不連網
.venv\Scripts\python.exe -m pytest -m live -s      # optional live tests (Cloudflare, TWSE; uses free quota) 連線測試
```

### 6. Start the client (Streamlit host + MCP client) 啟動 Client

```
.venv\Scripts\python.exe -m streamlit run app.py
```

Open http://localhost:8501. The Streamlit app is the MCP host: when System 2 answers, `system2/mcp_client.py` **starts each MCP server automatically** as a stdio subprocess (`python -m servers.finlit_xxx`), so no separate server terminal is needed. 開啟 http://localhost:8501。Streamlit 是 MCP Host；System 2 回答時，MCP Client 會自動以 stdio 子行程啟動各個 Server，不需要另開終端機。

- Sidebar modes: **Financial planning (default, System 2 only)**, Knowledge Q&A, Investment practice. 側欄模式：理財規劃練習（預設，只有 S2）、知識問答、投資練習。
- `config.yaml` → `system: "S1"` or `"S2"` sets the default system for Q&A and practice; with `ui.dev_switch: true` the sidebar's "開發用" section switches S1 / S2 at runtime. `config.yaml` 的 `system` 決定預設系統；`ui.dev_switch` 為 true 時可在側欄切換。
- `config.yaml` → `mcp.transport: "stdio"` (default) or `"inprocess"` (debugging, no subprocesses). `mcp.transport` 可切成 `inprocess` 除錯。

### 7. Run an MCP server on its own (optional) 單獨啟動 MCP Server（選用）

Each server is a standalone stdio MCP server and can be launched directly, e.g. for an external MCP client or inspector. It then waits for JSON-RPC messages on stdin:

每個 Server 都可單獨以 stdio 啟動（例如接外部 MCP Client 或檢查工具），啟動後等待 stdin 上的 JSON-RPC 訊息：

```
.venv\Scripts\python.exe -m servers.finlit_knowledge
.venv\Scripts\python.exe -m servers.finlit_market
.venv\Scripts\python.exe -m servers.finlit_sim
.venv\Scripts\python.exe -m servers.finlit_learner
.venv\Scripts\python.exe -m servers.finlit_profile
.venv\Scripts\python.exe -m servers.finlit_plan
.venv\Scripts\python.exe -m servers.finlit_practice
```

The stdio integration test starts four servers as real subprocesses (offline, no Cloudflare) 以 stdio 子行程實際連線的整合測試（離線）：

```
.venv\Scripts\python.exe -m pytest tests/test_mcp_stdio.py
```

### 8. Reproduce the S1 vs S2 comparison 重現 S1／S2 比較

```
.venv\Scripts\python.exe tests\run_tests.py --system S1 --set regression --runs 3
.venv\Scripts\python.exe tests\run_tests.py --system S2 --set regression --runs 3
.venv\Scripts\python.exe scripts\kpi_report.py --systems S1 S2 --since <date>
.venv\Scripts\python.exe scripts\export_log.py      # → logs/verification_log_v1.csv
```

These call the LLM and use free quota; see [批次測試](#批次測試) and [KPI 比較表](#kpi-比較表) below.

### Project structure 專案結構

```
├── app.py            # Streamlit UI (screen only)
├── ui/               # planning-room and simulated-life pages
├── shared/           # shared by S1 & S2: config, schemas, LLM client, DB, entry.py
│   ├── plan/ life/ sim/   # deterministic engines (the only source of numbers)
├── system1/          # S1 baseline: naive RAG, market context, prompt
├── system2/          # S2: coordinator, MCP client, audit, guardrails, fallback
│   ├── agents/       # LLM agents
│   └── prompts/      # prompt files (versioned)
├── servers/          # 7 MCP servers (finlit_*.py)
├── rules/            # versioned planning / life rules (YAML)
├── exercises/        # practice scenarios, personas, life cards (YAML)
├── data/docs/        # knowledge-base documents (Markdown, with official sources)
├── data/history/     # historical prices (CSV)
├── scripts/          # ingest, history import, KPI report, log export, demos
├── tests/            # unit tests (73 files), live tests, batch test runner
├── logs/             # verification logs, judgments, KPI tables, probe records
└── docs/             # architecture diagram (PNG/SVG), KPI comparison report, presentation brief
```

---

## 4. Team Contribution Table 組員分工貢獻表

| Name 姓名 | Student ID 學號 | GitHub | 負責 |
| --- | --- | --- | --- |
| （待填） | （待填） | [HongJinAQA](https://github.com/HongJinAQA) | （待填） |
| （待填） | （待填） | [Angelaliii](https://github.com/Angelaliii) | （待填） |
| Una | （待填） | — | （待填） |

---

# 詳細使用說明（Detailed Feature Guide, Chinese）

以下為各功能的中文詳細說明。安裝與啟動見第 3 節。

## 啟動聊天介面

```
.venv\Scripts\python.exe -m streamlit run app.py
```

瀏覽器會自動開啟 http://localhost:8501；若沒有自動開啟，手動貼上這個網址。

側欄「模式」的順序是**理財規劃練習（預設）**、知識問答、投資練習（理財規劃的投資模組）。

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

投資練習使用示意行情（代號 ETF_A、STK_A 為虛構，**非真實行情**），先匯入：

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
- **教練**：下方的教練區可以直接提問；按「試算」後教練說明這筆下單，按「下一回合」後教練回顧本月。System 2 的教練數字來自模擬引擎，並經 Audit 查核。
- 帳戶、成交紀錄與每月快照記錄在 `data/finlit.db` 的 `sim_*` 資料表。

若畫面顯示「歷史行情不完整」，代表還沒匯入行情，執行上面的步驟 1 即可。

## 財務資料連接（知識問答與投資練習讀取規劃的財務摘要）

依老師期末前回饋（個人資產管理比投資管理重要），知識問答與投資練習在回答投資問題或下單前，會先對照你在理財規劃練習整理的財務狀況。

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

側欄「模式」切到「理財規劃練習」。照 CFP 理財規劃的步驟練習管理現金流、負債與緊急預備金；只有 System 2 版本。

- **開始**：選一個練習角色（小陳、阿美、小雅、志明，數字為虛構），或「用我自己的數字」從空白開始。你的規劃以網址中的 `?pid=` 辨認，請不要分享網址。
- **五個步驟**（每頁上方都有返回按鈕；等待 AI 時顯示進度條與目前在做什麼）：
  1. 界定範圍。
  2. 蒐集資料：右側和「資料蒐集員」聊天，你說的收入、支出、負債、目標與最擔心的事，會先整理到左側的資料確認表（AI 整理、尚未確認），按「確認寫入」才存檔。你在對話中輸入的內容（含金額）會傳給 AI 服務，不想提供可以直接填表。「五件事的排序」可以只排幾項或不排，選過的項目不會再出現在其他選單，選了就自動儲存。
  3. 初步分析報告：每項指標一張卡片（燈號、數值、AI 的白話說明與參考範圍），只描述現況、不給建議；下方有收支圖與全部的計算式。看完按「下一步」。
  4. 方案試算與比較：把每月結餘分到**預備金、目標儲蓄、投資**三個用途（上方卡片說明三者的差別；金額輸入有千分位），預備金的目標月數和每月金額放在同一框，系統即時說明第幾個月達到目標。AI 再依你的資產與負債提出第二個方案（AI 給比例、程式換算成金額並檢查；AI 無法使用時由程式配），用同一組指標比較（預備金覆蓋月數、最低點、達到目標的月份、目標儲蓄、利息、突發支出的衝擊），不排名。選定後顯示這個方案的取捨（AI 整理、唯讀），接著開始模擬。負債的最低還款已先扣除，想多還可以在模擬中額外還款。
  5. 模擬財務人生（見下一節）。

  沒有 AI 也能走完全部步驟（報告改用範本、第二個方案與取捨由程式產生）。
- **AI 教練**：右側面板。回答逐句查核後才顯示，下方有「✓ 數字已查核 n/n」，點開可以看計算式；教練要修改你的資料時會出現確認卡，按「確認」才生效。
- **資料與隱私**：開關「允許 AI 教練讀取我的原始金額」（自己的數字模式預設關閉）、查看 AI 讀過哪些資料、匯出或刪除全部資料。
- 設定在 `config.yaml` 的 `plan` 區段；規則（高利負債門檻、預備金月數等）在 `rules/plan_rules_2026.yaml`。

**模型**：`config.yaml` 使用 `@cf/zai-org/glm-4.7-flash`。它是可切換推理的模型，`llm` 區段要保留：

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

理財規劃練習室的第 5 步。選定方案後，用 **365 天**過一年、執行自己的計畫：收支是虛擬的，每天的股價是 2022 年的真實收盤，以盲測進行（標的只顯示「ETF A」「股票 C」等代稱，日期只顯示「第 m 個月第 d 天」，年底才揭曉）。

- **每天**：自動前進（預設每 2 秒一步，可選 0.5／1／2／3／5 秒）。只有三餐與帳單的平淡日子一次帶過（最多 7 天），停在發薪、事件、行情大漲大跌這些有事的日子；控制列可以關掉「跳過平淡的日子」。平常是「又過完一天，今天花了多少」，過去的日子捲到「📜 過去的日子」捲簾（新的在最上面）；1 日扣房租與固定帳單、發薪日入帳並執行計畫的分配與定期定額、15 日繳款、除息日入帳股利，三餐與日用品依台灣的示意價格扣款。
- **事件**：經常出現需要選擇的事件（46 種隨機事件，例如團購下午茶、週末打工、喜帖、手機摔到、同事報明牌、領養貓咪、連假旅遊、房東漲房租、接案、朋友拉直銷、股市大漲大跌，以及春節紅包、母親節、購物節、跨年等節日），多數有 4–5 個選項，有花錢、賺錢、存起來、買進 ETF 或股票、看運氣等不同結果。有些選擇會在幾週後帶出**後續事件**（例如借錢給朋友，一個月後要決定怎麼要回來；簽了健身房年約，兩個月後檢視要不要解約），每個都有「其他（自己寫）」；選擇時時間暫停。股市事件只在當天大盤真的大漲大跌時出現。還有尾牙抽獎、端午與中秋的三節獎金、單數月 25 日統一發票開獎，以及原本每月一張的卡片（年終、市場、信用、租稅、詐騙…）。
- **📈 下單買賣／暫停並調整**：買賣 8 檔 ETF 與股票，可以**依金額**（輸入要投入或拿回多少錢，系統換算成零股）或依股數下單（交易日以當天收盤價成交；休市日送出預約單，下一個交易日以收盤價成交，可以取消；含手續費與證交稅試算、最多可買股數與走勢圖）、多存到目標儲蓄或領出、額外還款、修改之後每月的分配、改三餐（可設成之後都這樣吃）、改定期定額的標的（計畫有投資金額時，開始後先在頂端選要買哪一檔）、選付款帳戶（現金或目標儲蓄；三餐、帳單與事件的支出都適用，選擇事件也可以只改那一次）。金額輸入都有千分位。也可以「快轉到下一個事件」。
- **角色與物價**：四位練習角色有職業、城市、通勤方式、發薪日與三節獎金（`exercises/life/people.yaml`），開始頁可以調整城市、通勤與三節獎金；自己的數字在開始頁選城市、通勤、工作型態與三節獎金。第 2 步填的生活支出會拆成固定帳單、三餐、日用品與其他日常，預設的三餐習慣依餐飲預算校準，所以照習慣生活時每月花費和規劃一致（`exercises/life/daily_env.yaml`）。
- **年終資產盤點**：月底仍會產生月結紀錄，所以盤點方式不變。流動性、儲蓄紀律、負債健康、計畫執行、詐騙辨識五項各自亮燈（不使用權重）；投資行為只列出出現的月份，不亮燈，依紅黃燈個數得到參考等第；AI 評審在參考等第的上下一級內給評等與行為建議，通過程式檢查才顯示，否則改用模板。最後揭曉真實標的與期間，加上「這一年」回顧（三餐花費與外食次數、發票中獎、選擇與自己寫的次數）。
- **🔀 如果當初…（平行人生）**：年終盤點下方，選一個做過的選擇事件和另一個選項，按「重跑這一年」：系統用同一段行情、同樣的機率從第 0 天重跑，畫出兩條資產曲線，列出五項指標與年底淨值的差額、有幾天的事件因此不同、用了預設選項的事件，以及因為現金或持股不足被跳過的操作。教練只解釋重跑的結果，回答中的數字由 Audit 對照工具結果查核。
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

System 1 刻意保持 naive，作為比較基準；以下行為是 System 2 改善的對照點：只有名稱（例如「元大台灣50」）時不查代號；不檢查模型引用的數字；不標示資料來源與時效；抓取失敗的原因記在 `turns.market_error`，不告知模型或使用者。另外，證交所的本益比殖利率資料不含 ETF，所以 0050 等 ETF 只有行情欄位。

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

## 資料來源

- **知識庫**（`data/docs/`）：依官方資料撰寫，每筆規定或數字附官方網址、查證日期與原文引文。
- **歷史行情**（`data/history/`）：2021-07 至 2022-12 的收盤價、股利與分割，由 `scripts/fetch_history.py` 透過 [FinMind](https://finmind.github.io/) 取得證交所公開資料，只在開發時下載一次。
- **即時市場資料**：[臺灣證券交易所 OpenAPI](https://openapi.twse.com.tw)、[中央銀行開放資料](https://cpx.cbc.gov.tw/)。
- **語言模型**：[Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/)，需要自己的帳號與金鑰。

## 授權

程式碼與文件以 [MIT License](LICENSE) 釋出。`data/history/` 的行情與 `data/docs/` 引用的法規、公告原文，權利屬於原資料提供者。

## 貢獻者

見第 4 節 [組員分工貢獻表](#4-team-contribution-table-組員分工貢獻表)。
