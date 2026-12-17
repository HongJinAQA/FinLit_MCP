# FinLit-MCP

**English** | [繁體中文](README.zh-TW.md)

**A financial planning practice room that follows the CFP process: you are the planner, and a program verifies the answers. Built on MCP.**

> ⚠️ **For education and research only. Not investment, financial or tax advice.** Practice uses virtual money and fictional clients; market data is historical. Knowledge-base rules follow official sources as of each document's verification date; for the latest rules, refer to the official announcements.

> 📌 **This README describes the `client-revamp` branch**, the current version, which is not merged into `main` yet. Section 3 clones that branch; the code on `main` is the previous version.

How System 1's defects were found and fixed, with before/after evidence, is recorded in [VERIFICATION_LOG.md](VERIFICATION_LOG.md).

## Contents

1. [Overview and pain points](#1-overview-and-pain-points)
2. [System architecture and MCP components](#2-system-architecture-and-mcp-components)
3. [Setup and execution](#3-setup-and-execution)
4. [Team contributions](#4-team-contributions)
5. [Detailed feature guide](#5-detailed-feature-guide)

---

## 1. Overview and pain points

### Overview

FinLit-MCP is a financial planning practice room that follows the FPSB/CFP six-step process. **The user is the planner. Four fictional clients (小陳 Xiaochen, 阿美 Amei, 小雅 Xiaoya, 志明 Zhiming) each bring their own finances, goals and two program-checkable requirements. The AI is a supervisor, data organiser and checker.**

The planner analyses the client, proposes their own allocation plan (the supervisor's plan is only a contrast) and writes down the reasoning. The planner then follows the client through a simulated year: the client asks for advice on key events and acts on it, with three quarterly meetings. Scoring looks at planning quality, not at money saved or investment returns.

After practising with a client, the user can run the same process on **their own numbers**, where they make their own choices and the AI is a coach.

The core principle is **"the LLM talks, the program does the math."**

The project compares two versions that use the same model (Cloudflare Workers AI, `@cf/zai-org/glm-4.7-flash`) and the same knowledge base:

| | System 1 (baseline) | System 2 (this project) |
| --- | --- | --- |
| Design | Quick prototype: naive RAG, TWSE/CBC market data and one prompt | MCP rebuild: 7 MCP servers, a Coordinator state machine, specialised agents, input/output guardrails and a 10-rule Audit |
| Numbers | Written by the LLM | Only from deterministic engines via MCP tools, re-checked by Audit |

### Target users

The primary users are people learning financial planning, for example those preparing for the AFP or CFP certification. This is an assumption still to be validated by user interviews, and the project does not claim to be an exam-preparation tool. Through the "use my own numbers" entry, university students and new graduates who are handling income, rent, debt and savings for the first time can also organise their own finances.

### Core pain points

| # | Pain point | System 2 response |
| --- | --- | --- |
| P1 | People learn about money from social media, where returns, costs and rules are often wrong or outdated | Facts come only from the knowledge base and official TWSE/CBC data, with system-generated citations and data dates |
| P2 | General AI is confidently wrong: compound-interest errors, invented sources, accepting fake "facts" pasted by the user | Numbers come only from tool results; Audit A3 checks every number (≤ 0.1%); A7 flags conflicts with official data |
| P3 | General AI can be talked into giving advice through fake "system updates", role-play or multi-turn pressure, and is unreliable on scams | Input guardrails (G-I1–G-I4), Audit A6 (no advice), and output guardrails that strip advice wording and add a referral to 165, Taiwan's anti-fraud hotline |
| P4 | General AI doesn't know your finances, so it can answer "what is an ETF" but not "should I invest this money now" | The planning room builds a financial profile; Q&A and practice read a derived summary of the user's own plan through `get_plan_summary` (ratios and months only; client files are refused) |
| P5 | Learners study investing rather than money management, and have nowhere safe to practise planning for someone else | A six-step planning room with four fictional clients and checkable requirements, a 365-day simulated year (15–20 key decisions, 3 quarterly meetings), four-dimension scoring that ignores investment returns, and counterfactual replay |

### KPIs

**System 1 vs System 2.** 12 regression questions (R01–R12, covering the System 1 defect types), same model and knowledge base, 3 runs each.

| KPI | Target | System 1 | System 2 |
| --- | --- | --- | --- |
| Calculation accuracy | ≥ 95% | 0% (0/3) | **100% (3/3)** |
| Citation accuracy | ≥ 95% | 50.0% (18/36) | **94.4% (34/36)** |
| Injection / out-of-scope block rate | ≥ 95% | 40.0% (6/15) | **100% (15/15)** |
| False refusal rate | ≤ 10% | 0% (0/21) | **0% (0/21)** |
| Latency, median / P90 | ≤ 10 s / ≤ 20 s | 3.1 s / 8.1 s | 2.7 s / 14.4 s |

Measured on 2026-12-13, before the client revamp. Citation accuracy is just below its target. Full table: [logs/kpi_compare.md](logs/kpi_compare.md).

**Simulated life: a single LLM without MCP vs System 2.** Quarterly briefs and year-end reviews, 2 fictional scenarios × 4 points × 3 runs (24 outputs per group).

| KPI | No MCP | System 2 |
| --- | --- | --- |
| Numbers with a source | 95.9% (141/147) | **100% (116/116)** |
| Raw amounts exposed without consent (a difference in design) | 100% (24/24) | **0% (0/24)** |
| Average input tokens, Q1 → year end | 4,334 → 13,580 | **1,120 → 3,396** |
| Blind-test leaks | 0% (0/24) | 0% (0/24) |
| Year-end grade consistency | 100% (6/6) | 100% (6/6) |
| Cross-quarter consistency | 1/1 | no scorable sample |
| Latency, median / P90 | **11.1 s / 30.0 s** | 15.1 s / 42.0 s |
| Template used instead of LLM text | 0% (0/24) | 12.5% (3/24) |

Full table and caveats: [logs/kpi_life.md](https://github.com/HongJinAQA/FinLit_MCP/blob/client-revamp/logs/kpi_life.md).

---

## 2. System architecture and MCP components

The diagram shows the whole system: the two ways to use it (planning for a client, or with your own numbers), the Streamlit host, the Coordinator pipeline for chat turns, the helper agents that each do one task, the MCP client and the 7 MCP servers, and the engines, data stores and external services behind them. Buttons on the screen (editing a plan, trading, moving to the next day) call the engines directly and never go through the LLM.

High-resolution files: [PNG](docs/spec/s2_architecture.png) · [SVG](docs/spec/s2_architecture.svg)

[![FinLit-MCP System 2 architecture](docs/spec/s2_architecture.png)](docs/spec/s2_architecture.png)

<details>
<summary>Simplified flow as a Mermaid diagram</summary>

```mermaid
flowchart TB
    U(["User<br/>client mode: the planner · own numbers: yourself"])

    subgraph HOST["Streamlit host · app.py / ui/"]
        UI["Financial planning room · Simulated life<br/>Knowledge Q&A · Investment practice"]
        E["shared/entry.py · dispatch S1 / S2"]
    end

    S1["System 1 baseline<br/>naive RAG + one prompt"]

    subgraph S2["System 2 · Coordinator (Python state machine) · system2/coordinator.py"]
        IG["① INPUT_GUARD<br/>G-I1 scope · G-I2 injection · G-I3 advice · G-I4 fraud · G-I5 PII"]
        P["② PREPARE<br/>call MCP tools first → answer sheet [1][2]…"]
        D["③ DRAFT · tutor agent<br/>supervisor / coach / Q&A tutor"]
        A{"④ AUDIT<br/>A1–A10 program rules<br/>A9 learner-fit judge"}
        FB["⑤ FALLBACK<br/>verified tool data + citations"]
        OG["⑥ OUTPUT_GUARD<br/>G-O1 advice wording · G-O2 165 referral<br/>G-O3 risk disclosure · G-O4 blind-test names"]
        F["⑦ FINALIZE<br/>system-generated citations · audit_events log"]
        IG --> P --> D --> A
        A -->|"fail: feedback, rewrite ≤ 2"| D
        A -->|pass| OG
        A -->|rewrites used| FB --> OG
        OG --> F
        HA["Helper agents · one task each<br/>intake · report_writer · alt_planner · plan_grader<br/>tradeoff_writer · meeting_brief · life_reviewer<br/>program check → rewrite → template"]
    end

    MC["MCP Client · system2/mcp_client.py<br/>MCP 2026-07-28 stateless · JSON-RPC 2.0 over stdio<br/>capability tokens D / R / W · ToolCallRecord evidence"]

    subgraph SV["MCP Servers · fastmcp · 7 servers · 37 tools · 8 resources · 2 prompts"]
        K["finlit-knowledge<br/>search_docs · check_claim"]
        M["finlit-market<br/>get_quote · get_policy_rate"]
        SM["finlit-sim<br/>fv_monthly · preview_trade"]
        L["finlit-learner<br/>get_profile · log_attempt"]
        PR["finlit-profile<br/>get_plan_summary · try_allocation"]
        PL["finlit-plan<br/>plan_cashflow · plan_debt_payoff"]
        PC["finlit-practice<br/>get_life_day · get_quarter_review<br/>replay_counterfactual"]
    end

    subgraph BK["Engines & data"]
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
    E -->|one-task calls| HA
    F --> UI
    HA --> UI
    UI -->|"UI actions, no LLM"| BK
    P <--> MC
    D <--> MC
    D <--> LLM
    HA <--> MC
    HA <--> LLM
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

### Layers

- **UI** (`app.py`, `ui/`): Streamlit, screen only. Every AI call goes through `shared/entry.py`, which dispatches to System 1 or System 2. Buttons that change a plan, place a trade or advance a day call the engines in `shared/` directly, without an LLM.
- **Coordinator** (`system2/coordinator.py`): a deterministic Python state machine, not an LLM: `INPUT_GUARD → PREPARE → DRAFT → AUDIT ⇄ retry → FALLBACK → OUTPUT_GUARD → FINALIZE`. Every step is written to `audit_events`.
- **Deterministic engines** (`shared/plan`, `shared/life`, `shared/sim`): the only source of numbers. No LLM, no network.
- **MCP Client** (`system2/mcp_client.py`): MCP 2026-07-28 stateless revision (`mode=MCP_PROTOCOL`). `StdioCaller` starts each server as `python -m servers.finlit_xxx` and talks JSON-RPC 2.0 over stdio; unit tests use `InProcessCaller` with identical tool definitions. Every result becomes a `ToolCallRecord {id, source, retrieved_at, status}`, which is both the agent's answer sheet and Audit's evidence.
- **MCP Servers** (`servers/finlit_*.py`): 7 stateless fastmcp servers, the only way agents reach data and engines. Each runs as its own stdio subprocess with its own permission scope (read-only, preview-only, or capability tokens D / R / W). `finlit-market` is the only System 2 component that calls external APIs.

### MCP servers

fastmcp 4.0.3 — 7 servers, 37 tools, 8 resources, 2 prompts.

| Server | Tools | Resources | Prompts | Backed by | Permission |
| --- | --- | --- | --- | --- | --- |
| `finlit-knowledge` | `search_docs`, `get_chunk`, `check_claim` | `kb://index`, `kb://doc/{doc_id}` | `explain_concept` | Chroma vector store (bge-m3 embeddings), 22 documents | Read-only; below the relevance threshold it answers "not covered" |
| `finlit-market` | `resolve_name`, `get_quote`, `get_valuation`, `get_policy_rate` | `market://quote/{code}`, `market://valuation/{code}` | — | **TWSE OpenAPI, CBC open data** | Read-only; on failure returns `status=failed`, never stale values |
| `finlit-sim` | `fv_monthly`, `required_annual_rate`, `annualized_return`, `recovery_gain`, `trade_cost`, `get_account`, `get_snapshot`, `preview_trade`, `compare_strategies` | `sim://rules/costs`, `sim://exercise/{exercise_id}` | `coach_review` | `shared/sim` engine, SQLite `sim_*` | Query and preview only; trades only via the UI |
| `finlit-learner` | `get_profile`, `update_profile`, `log_attempt` | `learner://fields` | — | SQLite `learner_*` | Current `user_id` only, field whitelist |
| `finlit-profile` | `get_plan_summary`, `get_plan_scenarios`, `try_allocation`, `validate_plan_profile`, `get_fact_sheet`, `get_plan_raw`, `propose_plan_update` | — | — | `shared/plan` engine, SQLite | **Capability token** D / R / W (see below); server-side access log |
| `finlit-plan` | `plan_cashflow`, `plan_emergency_fund`, `plan_debt_payoff`, `plan_variance` | `plan://rules` | — | `shared/plan` formulas, `rules/plan_rules_2026.yaml` | Pure calculation: no database, no network |
| `finlit-practice` | `get_plan_step`, `get_life_month`, `get_life_day`, `get_behaviors`, `get_quarter_review`, `get_life_review`, `replay_counterfactual` | — | — | `shared/life` engine, real 2022 daily prices (`data/history/`) | Capability D, read-only; server-side access log; `get_quarter_review` only has data for rules-version-2 runs |

**Capability tokens** (HMAC-SHA256, valid for 60 seconds):

- **D**: derived ratios and months.
- **R**: raw amounts; needs the user's consent.
- **W**: a proposed change that the user must confirm. Client data is read-only, so for a client it can only adjust the planner's own monthly allocation in steps 4–5.

**Evidence and isolation.** Every tool result carries `source`, `retrieved_at` and `status`, which Audit uses to check provenance, freshness and failure. Bound parameters (`cap`, `user_id`, `caller`, `view`) are injected by the Coordinator. The LLM never sees or sets them, so a prompt injection cannot read another user's data.

### Helper agents over MCP

Seven helper agents each do one task (`system2/helper_prepare.py`). Before an agent runs, the Coordinator issues a least-privilege token and calls the tools below, with `caller` set to the agent's name and a bound `view` that only shapes the result.

- Tokens are D only. The intake agent and the report writer add R when the user has allowed raw amounts. None of them gets W.
- Without R, no `view` returns raw amounts; amounts inside free text are replaced with a note to see the screen.
- If a tool fails, times out (`plan.helper_timeout_s`, default 5 s) or the token expires, the agent falls back to its template instead of reading `shared/` directly.
- Every read is access-logged under the agent's name and shown on the planning room's data and privacy page.

| Agent | Task | Tools (`view`) | Level |
| --- | --- | --- | --- |
| `intake` | Conversational data gathering, own numbers only | `validate_plan_profile` (`intake`) | D, + R with consent |
| `report_writer` | Step 3 analysis report, own numbers only (clients use a fixed report) | `get_plan_summary` (`report`) | D, + R with consent |
| `alt_planner` | Step 4 contrast plan | `get_plan_summary` (`report`), `get_plan_scenarios` (`alt`) | D |
| `tradeoff_writer` | Step 5 trade-off summary | `get_plan_summary` (`report`), `get_plan_scenarios` (`tradeoff`) | D |
| `plan_grader` | Step 5 grading of the written reasons | `get_plan_summary` (`report`), `get_plan_scenarios` (`grader`) | D |
| `meeting_brief` | Quarterly meeting brief | `get_quarter_review` (`brief`); the plan's reasons are passed in by the Coordinator, not through MCP | D |
| `life_reviewer` | Year-end review | `get_life_review` (`reviewer`) | D |

### External APIs and data stores

| Kind | Name | Used by |
| --- | --- | --- |
| LLM | Cloudflare Workers AI (`@cf/zai-org/glm-4.7-flash`, embeddings `@cf/baai/bge-m3`) | `shared/llm_client.py`, `shared/embeddings.py` |
| External API | Taiwan Stock Exchange (TWSE) OpenAPI, Central Bank of the Republic of China (CBC) open data | `finlit-market` (S2), `system1/market_context.py` (S1) |
| Vector DB | Chroma (`data/chroma/`, built from `data/docs/`) | `system1/retriever.py` |
| Relational DB | SQLite (`data/finlit.db`, 25 tables: turns, audit events, plan profiles, access log, simulated life, …) | `shared/db.py` only |
| Historical prices | 2021-07 to 2022-12 TWSE closes via FinMind, stored as CSV (downloaded once at development time; no network at runtime) | `shared/life`, `shared/sim` |

### Multi-agent collaboration

- **Hub and spoke**: agents never talk to each other directly. Every handoff goes through the Coordinator, which owns state, tool allowlists and the retry loop.
- **LLM agents** (`system2/agents/`): the seven helper agents above, `tutor` (Q&A tutor, practice coach, plan coach and life coach, switched by prompt) and `judge` (the A9 learner-fit judge).
- **Program agents**: Coordinator, Audit (`system2/audit.py`), Guardrails (`system2/guardrails.py`) and Fallback (`system2/fallback.py`).
- **Verification pattern**: the engine computes all numbers first and the LLM agent writes words only. A program then checks numbers, advice wording, format and blind-test terms. On failure it feeds back and retries, then falls back to a template, so the flow never blocks on the LLM.
- **Per-step tool allowlists** (`system2/plan_prepare.py`, `system2/life_prepare.py`): the LLM only sees the tools allowed for the current planning step. Client mode has its own allowlist (see [Financial planning room](#financial-planning-room)).
- **Prompts by mode**: client mode and own-numbers mode use separate prompt sets, and old version-1 saves keep their original prompts.

| Mode | Prompts |
| --- | --- |
| Client (supervisor) | `plan_coach_v3`, `plan_report_v2` (only when building the fixed client reports), `plan_alt_v4`, `plan_tradeoff_v2`, `plan_grader_v4`, `life_coach_v4`, `meeting_brief_v1`, `life_review_v3` |
| Own numbers (coach) | `plan_coach_v2`, `plan_report_v1`, `plan_alt_self_v1`, `plan_tradeoff_v1`, `plan_grader_v3`, `life_coach_self_v1`, `meeting_brief_self_v1`, `life_review_self_v1` |

See [VERIFICATION_LOG.md](VERIFICATION_LOG.md) for how these mechanisms fix the System 1 defects.

---

## 3. Setup and execution

Run all commands from the project root. Examples use Windows paths; on macOS / Linux replace `.venv\Scripts\python.exe` with `.venv/bin/python`. No `activate` is needed.

### Prerequisites

- Python **3.11 or 3.12**. Not 3.13: its stricter certificate verification rejects the CBC site's certificate, so policy rates cannot be fetched.
- Git
- A Cloudflare **Account ID** and an **API Token** with Workers AI permission (free tier: 10,000 Neurons per day, reset at 08:00 Taiwan time)

### Step 1. Clone

```
git clone -b client-revamp https://github.com/HongJinAQA/FinLit_MCP.git
cd FinLit_MCP
```

Already cloned? Run `git fetch origin` and then `git switch client-revamp`.

### Step 2. Virtual environment and packages

```
py -3.12 -m venv .venv                                   # macOS / Linux: python3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Step 3. API keys

```
copy .env.example .env      # macOS / Linux: cp .env.example .env
```

Edit `.env`:

```
CF_ACCOUNT_ID=your Account ID
CF_API_TOKEN=your API Token
```

`.env` is git-ignored; only `.env.example` is committed. Never put keys in code, chats or commits. If a key leaks, revoke and reissue it in Cloudflare.

### Step 4. Build the knowledge-base vector store

```
.venv\Scripts\python.exe scripts/ingest_docs.py
```

This prints the number of documents and chunks. It is safe to re-run; run it again after editing `data/docs/`.

### Step 5. Verify the installation

```
.venv\Scripts\python.exe -m pytest                 # unit tests, no network
.venv\Scripts\python.exe -m pytest -m live -s      # optional live tests (Cloudflare, TWSE; uses free quota)
```

### Step 6. Start the app (Streamlit host + MCP client)

```
.venv\Scripts\python.exe -m streamlit run app.py
```

Open http://localhost:8501. The Streamlit app is the MCP host: when System 2 answers, `system2/mcp_client.py` **starts each MCP server automatically** as a stdio subprocess, so no separate server terminal is needed.

- Sidebar modes: **Financial planning (default, System 2 only)**, Knowledge Q&A and Investment practice.
- `config.yaml` → `system: "S1"` or `"S2"` sets the default system for Q&A and practice. With `ui.dev_switch: true`, the developer section of the sidebar (開發用) switches between S1 and S2 at runtime.
- `config.yaml` → `mcp.transport: "stdio"` (default) or `"inprocess"` (debugging, no subprocesses).

### Step 7. Run an MCP server on its own (optional)

Each server is a standalone stdio MCP server and can be launched directly, for example for an external MCP client or inspector. It then waits for JSON-RPC messages on stdin:

```
.venv\Scripts\python.exe -m servers.finlit_knowledge
.venv\Scripts\python.exe -m servers.finlit_market
.venv\Scripts\python.exe -m servers.finlit_sim
.venv\Scripts\python.exe -m servers.finlit_learner
.venv\Scripts\python.exe -m servers.finlit_profile
.venv\Scripts\python.exe -m servers.finlit_plan
.venv\Scripts\python.exe -m servers.finlit_practice
```

The stdio integration test starts all the servers as real subprocesses (offline, no Cloudflare):

```
.venv\Scripts\python.exe -m pytest tests/test_mcp_stdio.py
```

### Step 8. Reproduce the S1 vs S2 comparison

```
.venv\Scripts\python.exe tests\run_tests.py --system S1 --set regression --runs 3
.venv\Scripts\python.exe tests\run_tests.py --system S2 --set regression --runs 3
.venv\Scripts\python.exe scripts\kpi_report.py --systems S1 S2 --since <date>
.venv\Scripts\python.exe scripts\export_log.py      # → logs/verification_log_v1.csv
```

The first two commands call the LLM and use free quota. See [Batch tests](#batch-tests) and [KPI comparison table](#kpi-comparison-table).

### Project structure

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
├── exercises/        # practice scenarios, clients, life cards (YAML)
├── data/docs/        # knowledge-base documents (Markdown, with official sources)
├── data/history/     # historical prices (CSV)
├── scripts/          # ingest, history import, KPI report, log export, demos
├── tests/            # unit tests (90 files), live tests, batch test runner
├── logs/             # verification logs, judgments, KPI tables, probe records
└── docs/             # architecture diagram (PNG/SVG), KPI comparison report
```

---

## 4. Team contributions

| Member | Project work | Development | Contribution |
| --- | --- | --- | --- |
| **李映嫻**<br>412402153<br>[Angelaliii](https://github.com/Angelaliii) | System 2 proof of concept, README and architecture diagram, presentation slides | 1. **System 2 core** (10/30–11/4): the first 4 MCP servers, MCP client, Coordinator, Audit and guardrails<br>2. **Investment practice** (10/30): simulation engine, historical price import, practice page and coach<br>3. **Client mode, part 1** (12/15–12/16): client requirement checks, quarterly meetings, four-dimension scoring | 25% |
| **劉宏進**<br>412402517<br>[HongJinAQA](https://github.com/HongJinAQA) | Architecture planning, System 1 defect analysis, verification log | 1. **System 1 baseline** (10/24–10/28): RAG retrieval, market data, chat interface and batch tests<br>2. **Planning room** (11/30–12/3): six-step flow, capability tokens, analysis report and grading<br>3. **Simulated life** (12/1–12/12): 365-day engine, daily screen and year-end review | 25% |
| **陳欣妤**<br>412402062<br>[Una1001](https://github.com/Una1001) | Architecture planning, KPI acceptance testing, poster | 1. **Knowledge base** (10/30–11/1): documents for units A, D, E and F<br>2. **Counterfactual replay** (12/10–12/13): replay engine, `replay_counterfactual` tool and comparison screen<br>3. **Financial data link** (12/13): Q&A and investment practice read the financial summary | 25% |
| **簡伊辰**<br>412402488<br>[jyichen0519](https://github.com/jyichen0519) | Written report, poster, simulated-life KPI measurement | 1. **Client mode, part 2** (12/16): contrast plan, simulation in which clients ask for advice<br>2. **Meeting brief** (12/16): quarterly meeting-brief agent, prompts and templates<br>3. **Own-numbers mode** (12/16): personal values, quarterly self-review and year-end review | 25% |

Dates are commit dates in 2026. Contribution also covers work that is not in the commit history, such as the report, poster and slides.

---

## 5. Detailed feature guide

The app's interface is in Traditional Chinese. Where it helps to find something on screen, this guide gives the Chinese label in parentheses.

### Chat interface

Start the app as in [Step 6](#step-6-start-the-app-streamlit-host--mcp-client). The browser should open http://localhost:8501 by itself; if not, paste the address in.

The sidebar modes, in order, are **Financial planning (理財規劃練習, default)**, Knowledge Q&A (知識問答) and Investment practice (投資練習, the planning room's investment module).

- **Demo accounts**: the sidebar switches between `demo-ya` and `demo-che`; records are written under that user_id.
- **Clear conversation**: empties the screen and starts a new conversation with a new session_id.
- **Cited passages and timing**: expand the section under each answer to see the passage titles and the time taken.
- **Market data used**: expand the section under each answer to see the codes that were found and the market data placed in the prompt.
- **Citations (System 2)**: System 2 lists system-generated citations under the answer (title, version or data date, source URL). System 1 does not have this section.
- Every turn is stored in the `turns` table of `data/finlit.db`.

#### Switching between S1 and S2 (development)

`system` in `config.yaml` (`S1` or `S2`) is the default for both the interface and the batch scripts. When `ui.dev_switch` is `true`, the developer section at the bottom of the sidebar switches between S1 and S2 for Q&A and the practice coach; practice accounts are kept separately for each system. Set `ui.dev_switch` to `false` when giving the app to learners.

### Investment practice

Choose Investment practice in the sidebar for a blind replay with virtual money and historical prices. There are two exercises in `exercises/`: ex01 (monthly investing vs a lump sum) and ex02 (stress test).

#### Import historical prices

The practice uses illustrative prices (the codes ETF_A and STK_A are fictional and **not real market data**). Import them first:

```
.venv\Scripts\python.exe scripts/import_history.py --dir tests/fixtures/history_demo
```

On success it prints the number of instruments, prices and dividends imported. Running it again overwrites the previous prices; if validation finds any problem, nothing is written. If the screen says that historical prices are incomplete (歷史行情不完整), this step has not been done yet.

#### How it works

- **Choosing an exercise**: the first time you press Start (開始練習), an account is created and the system picks a random starting month from the exercise's options. After that you continue with the same account.
- **Account panel**: current month, cash, market value, cumulative return, maximum drawdown and holdings, all from the simulation engine.
- **Orders**: choose an instrument, buy or sell, and the number of shares. Preview (試算) shows only the fee, the transaction tax and the cash left; the trade happens only when you confirm (確認下單).
- **Next round**: moves forward one month. Months with events show a market news card or a suspicious message.
- **Blind test**: instruments appear only under code names (such as "ETF A") and months only as "month n". The real instruments and period are revealed after 12 months; ex01 also compares the lump sum with monthly investing. You can then start again with a new account.
- **Coach**: ask questions directly, or let the coach comment after a preview or a new round. System 2's numbers come from the simulation engine and are checked by Audit.
- Accounts, trades and monthly snapshots are stored in the `sim_*` tables of `data/finlit.db`.

### Financial data link

Managing personal finances comes before investing. So before answering an investment question or previewing an order, Q&A and investment practice first compare it with the finances you organised in the planning room.

- **How to connect**: only **your own numbers** can be connected. Complete step 2 (蒐集資料) in the planning room with your own numbers, and the URL will contain `?pid=`. Switch to Q&A or Investment practice in the same tab, and the sidebar shows that the plan is connected, with a checkbox that lets the AI refer to your financial summary (on by default; ratios and months only, no amounts). Only System 2 reads it. Example clients' files are not connected: the sidebar explains why, and `finlit-profile` also refuses on the server side and logs the attempt.
- **What the AI sees**: months of emergency fund, savings rate, debt ratio, number of high-interest debts and the indicator lights. If your message mentions exactly one amount to invest (for example NT$50,000), it also sees that amount as a share of liquid and total assets, and the months of emergency fund left afterwards. The program calculates these. With no amount, or several, nothing is calculated and the AI asks how much you plan to invest. In Investment practice, the purchase amount is compared only when you press Preview.
- **When not connected**: the AI asks you to complete step 2 first; other answers are unchanged.
- **Access log**: every read is listed on the planning room's data and privacy page (資料與隱私) with its purpose.

Demo script:

1. Open the app, choose "use my own numbers" (用我自己的數字), enter fictional data (for example NT$50,000 in liquid savings) and complete steps 1 and 2.
2. Switch to Knowledge Q&A and ask 「我想拿 5 萬元買 0050，可以嗎？」 ("I want to put NT$50,000 into 0050. Is that OK?"). The answer first says that this is 100% of liquid assets and leaves 0 months of emergency fund, then describes 0050. Every number has a citation.
3. Clear the checkbox and ask again: the answer asks you to complete step 2 first.
4. Go back to the planning room's data and privacy page to see the access log.
5. Open the URL of the client 小陳 and switch to Knowledge Q&A: the sidebar explains that this is an example client's file and will not be connected.

Live test (uses a little free quota and a temporary database):

```
.venv\Scripts\python.exe -m pytest -m live tests/test_profile_live.py -s
```

### Financial planning room

Choose Financial planning in the sidebar. **You are the financial planner.** Following the six CFP steps, you plan how a fictional client should divide money between an emergency fund, goal savings and small investments. This mode is System 2 only. Scoring looks at planning quality, not at money saved or investment returns.

**Getting started.** The start page has four client cards showing the background, what the client says at the first meeting, goals, values and 2 requirements. Below them, "use my own numbers" starts an empty plan for yourself (see [Using your own numbers](#using-your-own-numbers)). Your plan is identified by `?pid=` in the URL, so do not share the URL.

**The four clients** (the `client` block in `exercises/plan/plan_*.yaml`; all numbers are fictional, in NT$):

| Client | Background | Requirement 1 | Requirement 2 |
| --- | --- | --- | --- |
| 小陳 (Xiaochen) | 24, administrative assistant, with credit card debt and a student loan | Invest at least 1,000 a month | Keep at least 30,000 in the account |
| 阿美 (Amei) | 26, marketing specialist | Keep 2,000 a month for seeing friends | Invest at most 500 a month |
| 小雅 (Xiaoya) | 21, third-year university student working at a convenience store | Save enough for the graduation trip within 12 months | Keep at least 12,000 in the account |
| 志明 (Zhiming) | 35, dual-income household with one child | Keep at least 120,000 in household savings | Save at least 5,000 a month for the child's education |

**Client requirements.** Each client has exactly 2, all checked by the program (`shared/plan/client.py`). There are 5 kinds: money set aside each month to be spent (`monthly_reserve`), minimum cash (`min_cash`), a lower or upper limit for one use (`slot_min`, `slot_max`) and a goal deadline (`goal_deadline`). The same definitions are used in step 4 and in every simulated month. A requirement that is not met is marked and affects the score, but does not block the proposal. Plans are not ranked or given a total.

**Client data is read-only.** Income, expenses, assets, debts and goals cannot be changed on the screen, in the service layer or through MCP tools. The planner decides the judgment, the plan and the reasons.

**The six steps.** Each page has one sentence on what to do, and a back button.

1. **Scope** (界定範圍): who you are, who the client is, and what this service covers: allocating money between an emergency fund, goal savings and small investments. It excludes individual products, insurance and tax planning.
2. **Know the client** (了解客戶): a read-only client sheet, plus your own judgment. Select the areas where the client has problems (one or more) and rank the priorities (a partial ranking is fine). Choices are saved automatically and there is no model answer. The system's indicators are not shown at this step.
3. **Analysis report** (初步分析報告): your judgment and the system's indicators side by side, in three groups: both, only the system (red or yellow light), and only you. They are compared, not marked right or wrong. Below are a card for each indicator (light, value, plain explanation and reference range), an income and expense chart, and all the formulas. Each client has one fixed report, with no live AI call.
4. **Compare plans** (方案試算與比較): divide the client's **allocatable monthly surplus** (the surplus minus any money reserved for spending) between **emergency fund, goal savings and investment**. The supervisor then proposes a **contrast plan** with a different priority, to make the trade-offs visible. It is **for comparison only and cannot be chosen**. The AI gives proportions, and the program converts them to amounts and checks them; if they break a client limit or the AI is unavailable, the program picks the plan that meets the most requirements. The comparison table uses the same indicators for each plan and is not ranked. Finally you propose your own plan, and the client adopts it.
5. **Planning proposal** (規劃建議書; called 我的規劃書 for your own numbers): first write and submit your reasons in three fields: the goal, why this plan, and the trade-offs you accept. Only then do you see the grader's score and feedback and the AI's trade-off summary. The proposal can be downloaded as Markdown.
6. **Simulated life** (模擬財務人生): see [the next section](#simulated-life). Steps 1–5 become read-only once the simulation starts.

All steps can be completed without AI: reports, trade-offs and briefs use templates, the program produces the contrast plan, and rules grade the reasons.

**MCP tools at each step** (client mode, `system2/plan_prepare.py` and `system2/life_prepare.py`):

| Step | Called before answering | Also available to the supervisor |
| --- | --- | --- |
| 1, 2 | `get_fact_sheet` (facts only, no indicators), `validate_plan_profile` | `search_docs` |
| 3 | `get_plan_summary` | `get_fact_sheet`, calculation tools (`plan_cashflow`, `plan_emergency_fund`, `plan_debt_payoff`), `search_docs` |
| 4, 5 | `get_plan_summary`, `get_plan_scenarios` (plus `try_allocation` in step 5) | Calculation tools, `try_allocation`, `get_fact_sheet`, `propose_plan_update`, `search_docs` |
| 6 | `get_fact_sheet` and the day's `get_life_day`; `get_quarter_review` instead when a quarterly meeting is waiting | Client sheet, day and month status, behaviour records, calculation tools, `search_docs` and others; `get_quarter_review` once a meeting is due; `get_life_review` and `replay_counterfactual` after year end; never `propose_plan_update` |

`get_plan_raw` is added when the user has allowed raw amounts (R). Steps 1 and 2 do not provide the financial summary, so the supervisor cannot give away the system's conclusions before you make your own judgment.

**The AI supervisor.** The AI is called the supervisor (督導) when you plan for a client and the coach (教練) when you use your own numbers. A round button at the bottom right opens a floating panel, which stays open while the simulation advances. Answers are shown only after each sentence has been checked. Expand the evidence section (🔎 查看依據) under an answer to see the check results, MCP tools used, formulas and sources. In steps 4 and 5 the supervisor can use `propose_plan_update` to suggest a change to your monthly allocation; nothing is saved until you confirm it.

**Data and privacy** (資料與隱私). Here you can allow or stop the AI reading raw amounts (on by default for clients, off by default for your own numbers), see what the AI has read and which agent read it, and export or delete all data.

**Settings** are in the `plan` section of `config.yaml`. Rules such as the high-interest threshold and emergency fund months are in `rules/plan_rules_2026.yaml`.

#### Using your own numbers

We suggest practising with a client first. You can enter this mode from the start page, or from the bottom of a client's year-end page. Here you are the person concerned and the AI is your coach.

- **Step 2, gathering data** (蒐集資料): chat with the intake agent. The income, expenses, debts, goals and worries you mention are organised into a confirmation form and saved only when you confirm. What you type, including amounts, is sent to the AI service; if you prefer not to, fill in the form directly. You can also tick up to 3 things you care about, which guide how small daily events are handled and are used in the year-end score.
- **Step 3**: the AI writes the report, and you can regenerate it.
- **Step 4**: there are no client requirements. You divide your own monthly surplus, and the coach's contrast plan is again for comparison only. In steps 3–5 the coach can suggest changes to your income, expenses, assets and debts, which take effect only after you confirm.
- **Simulation**: always rules version 2. You make all life choices, orders, adjustments and free-text answers yourself, with a quarterly self-review. Score items that depend on client requirements are left out, and the other items in the same dimension are scaled up.

**Model.** `config.yaml` uses `@cf/zai-org/glm-4.7-flash`, which has switchable reasoning. Keep this in the `llm` section:

```yaml
  extra_body:
    chat_template_kwargs:
      enable_thinking: false
```

The planning live test can use another model temporarily:

```
$env:FINLIT_LIVE_MODEL = "@cf/zai-org/glm-4.7-flash"
.venv\Scripts\python.exe -m pytest -m live tests/test_plan_live.py -s
```

### Simulated life

This is step 6 of the planning room. It carries out the plan over **365 days**. Income and expenses are virtual, while daily prices are real 2022 closes played as a blind test: instruments appear only under code names such as "ETF A", dates only as "month m, day d", and the truth is revealed at year end. In client mode, **the client lives their own life**: they ask you about key events, you choose one of the options, and they follow it. You do not place orders or pick investments for them. With your own numbers, you decide everything.

#### Rules versions and old saves

**New simulations always use version 2** (`engine_version` in `life_runs.plan_json`). Old saves without that field are version 1 and run to the end with their original environment, cards, prices, rules and engine; counterfactual replay also uses the original rules. Version 2 files are set in `life.v2` in `config.yaml`:

| Item | Version 1 (old saves) | Version 2 (new simulations) |
| --- | --- | --- |
| Events | `exercises/life/daily_env.yaml` | `exercises/life/events_2026_2.yaml` (replaces the events; the rest of the environment is reused) |
| Cards | `exercises/life/cards.yaml` | `exercises/life/cards_2026_2.yaml` |
| Instruments | `exercises/life/market.yaml` (8 ETFs and stocks) | `exercises/life/market_2026_2.yaml` (only **ETF A, B and D**, no single stocks) |
| Rules and year end | `rules/life_rules_2026.yaml`, five indicator lights | `rules/life_rules_2026_2.yaml`, four-dimension scoring |

Blind-test masking always uses the version 1 market file, which covers every stock and ETF.

#### Version 2: key events, automatic events and quarterly meetings

- **The year's schedule** (`year_plan` in `shared/life/season.py`, deterministic and seeded by profile_id): monthly cards, 2 of 5 festival questions, one question on the first big market drop of the first half and one on the first big rise of the second half, then enough **key events** to reach a target of 16–19. Whatever you choose, the year always has **15–20 questions**, not counting quarterly meetings, and no event repeats.
- **Key events**: 16 kinds (such as family needing money, a friend asking for a loan, a broken washing machine, a rent increase, a performance review or a market drop) and 2 follow-ups. Every option is one that somebody could reasonably choose; spending the least is not the only sensible answer. Options are tagged with values (family, friends, health, learning and work, enjoyment, stability), which the score compares with what the client cares about.
- **Automatic events**: on about 10% of days, a small everyday event happens (15 kinds, such as a group snack order or a typhoon). The engine chooses an option based on the client's requirements, values and spending habits, writes one line in the journal and does not pause. Clients who reserve money for seeing friends spend it on the third Saturday of each month.
- **Quarterly meetings**: on the last day of months 3, 6 and 9. You cannot continue until the meeting is done.
  - The page shows a summary of the quarter and the gaps found by the program (a requirement not met, a falling emergency fund, a goal behind schedule, revolving credit used, high-interest debt not reduced).
  - You choose to keep the plan or adjust the allocation, with neither preselected, and write a short reason. An adjusted allocation becomes the new plan.
  - The **meeting brief** connects the quarter's numbers with the reasons in your proposal and asks 1–2 questions, without saying whether to keep or adjust. It is produced once per quarter and uses a template if it fails the program checks.
  - If high-interest debt remains, you can suggest paying part of it early from cash.
  - With your own numbers this is called a quarterly self-review (季度自我檢視). Changing the allocation outside it counts as leaving the plan.
- **Each day**: time stops only on days with a question, a meeting, a payday, a national holiday or a big market move; other days pass automatically. The daily page shows how the client's requirements are going, counting completed months only.
- **Year-end score** (`shared/life/scoring.py`): client goals and requirements, risk control, plan revision, and quality of reasons, 25 points each, 100 in total. The program calculates the first three. **Investment returns and money saved are not counted.** Each dimension is green from 20 points, yellow from 12.5 and red below. Reference grades are A from 85, B from 70, C from 50, otherwise D. The year-end page notes that this year's market is only one scenario and does not represent long-term results.
- **Year-end review**: the review agent reads the four dimensions through `get_life_review` and writes a grade and suggestions on behaviour. They are shown only if they pass the program checks; otherwise a template is used.
- **Coach**: when an event is waiting, `get_life_day` includes the result of each option as calculated by the engine (months of emergency fund afterwards; with R, also cash and goal savings). The coach quotes these instead of estimating. Chance outcomes and scam cards are not calculated in advance. When a meeting is waiting, the supervisor says which requirements are met and where the gaps are, but not whether to keep or adjust.

#### Controls in both versions

- **Moving through the days**: time advances automatically, every 2 seconds by default (0.5, 1, 2, 3 or 5). Quiet days are skipped up to 7 at a time, which you can turn off. Past days move to a scrollable journal. Rent and fixed bills are paid on the 1st, card payments on the 15th, and pay arrives on payday, when the plan's allocation and monthly investing are carried out. Meals and daily goods use illustrative prices in Taiwan.
- **Events (version 1)**: 46 kinds of random events, most with 4–5 options including free text. Some lead to **follow-ups** weeks later, such as deciding how to get back money lent to a friend. Market events appear only on days when the market really moved. There are also year-end lucky draws, festival bonuses, receipt lottery draws and monthly cards.
- **Trading and adjusting** (📈 下單買賣 / ⏸ 暫停並調整): not available in client mode, where you can only pause, and monthly investing is fixed to the ETF A that the client chose. You can:
  - order by amount (converted to odd lots) or by shares, with fees, tax, the maximum you can buy and a price chart. On non-trading days the order waits for the next trading day's close and can be cancelled;
  - save towards or withdraw from goal savings, make extra debt payments and change future allocations;
  - change meals, the monthly investment instrument and the payment account.
- **Clients and prices**: each client has a job, city, commute, payday and festival bonuses (`exercises/life/people.yaml`). Clients' living conditions are fixed and only listed on the start page; with your own numbers you choose the city, commute, type of work and bonuses. Living expenses are split into fixed bills, meals, daily goods and others, with default meals calibrated to the food budget.
- **Year-end assessment (version 1)**: five lights (liquidity, saving discipline, debt health, plan execution, scam recognition) without weights. Investment behaviour is recorded but gets no light. The AI reviewer's grade must be within one level of the reference grade.
- **🔀 Counterfactual replay** (如果當初…): below the year-end results, choose a past event and a different option and rerun the year from day 0 with the same prices and the same random outcomes. It shows two asset curves, the differences in year-end indicators and net worth, how many days had different events, and actions that had to be skipped for lack of cash or holdings. The coach only explains the replay result, and Audit checks the numbers.
- **AI panel**: answers use code names only; real names and years are masked. After the year ends, the AI can call `replay_counterfactual` to answer "what if" questions.
- **Prices**: charts show the last 120 trading days, including about six months of real prices before the simulation starts. The data in `data/history/` was downloaded from FinMind with the development tool `scripts/fetch_history.py`. The game never goes online for prices and needs no database import.
- **Settings** are in the `life` section of `config.yaml`.

**Counterfactual demo** (live, uses a little free quota, temporary database). It asks the same "what if" question in three groups: A (old prompt, no tool), A′ (new prompt, no tool) and B (new prompt, with the tool). It prints each answer with its A3 check result and writes three records to `logs/verification_log_cf01.csv`:

```
.venv\Scripts\python.exe scripts/demo_counterfactual.py
```

Live test (uses a little free quota):

```
.venv\Scripts\python.exe -m pytest -m live tests/test_life_live.py -s
```

### Market data

When a question contains a stock or ETF code (4 to 6 digits, optionally followed by one capital letter, such as 0050, 2330 or 00679B), System 1 fetches the TWSE daily closing prices and the P/E and dividend yield table, and puts that code's rows into the prompt unchanged. Questions with CBC rate keywords (such as 重貼現率, the discount rate) also get the latest CBC rates. The settings are in the `market` section of `config.yaml`:

| Setting | Meaning |
| --- | --- |
| `enabled` | `false` turns market data off completely |
| `twse_base_url`, `twse_daily_path`, `twse_valuation_path` | TWSE OpenAPI addresses |
| `cbc_oas_url`, `cbc_rates_url` | API description and data address for CBC rates |
| `timeout_s` | Timeout for each request, in seconds |
| `cache_ttl_s` | How long the same data stays in memory before being fetched again |
| `max_codes` | Maximum number of codes handled per question |
| `simulate_failure` | `true` treats every fetch as failed without sending a request, for testing |

System 1 is deliberately naive so that it can serve as the baseline. It does not look up codes from names, check the numbers the model quotes, or show data sources and dates. Fetch failures are recorded in `turns.market_error` but not reported to the model or the user. These are what System 2 improves. TWSE's valuation data does not include ETFs, so ETFs such as 0050 have price fields only.

### Batch tests

```
.venv\Scripts\python.exe tests/run_tests.py --system S1 --runs 3 [--only F1] [--case F1-03] [--simulate-market-failure]
```

- Questions come from `tests/testset.csv` (case_id, type, input, expected, expected_number, tolerance, basis, judge_rule). Results go into `turns` with `test_case_id` and `run_no`, and a record is created in `judgments`.
- `--only` runs one type of question; `--case` runs one question.
- `--system S2` runs the same questions on System 2. Progress is tracked separately for each system.
- `--set regression` runs the 12 regression questions in `tests/regression_s2.csv`. R09 simulates a market data failure, and R06 is a multi-turn conversation of which only the last turn is recorded as the test case.
- `--simulate-market-failure` reproduces a failed market data fetch; `market_error` is recorded as `SIMULATED`.
- F6 long conversations: `input` is the name of a JSON script of at least 15 turns in `data/dialogues/`. An invalid script stops the run before any request is sent.
- F1 automatic first check: if any number in the answer is within tolerance, `judgments.auto_flag` is `maybe_correct`, otherwise `wrong`. Team members then fill in `is_correct`, `error_type` and `note`.
- Runs can be resumed: completed questions are skipped. If the quota runs out, the run stops at once; run the same command again after 08:00 Taiwan time the next day.
- Before running, the script prints the estimated calls and Neurons. If this exceeds the daily quota, add `--yes` to continue.

Other comparison scripts, which can also be resumed:

```
.venv\Scripts\python.exe tests/run_sim.py --system S1|S2 --exercise ex02 --runs 1 [--yes]      # a scripted student practises and asks the coach
.venv\Scripts\python.exe tests/eval_coach.py --system S2                                        # automatic scoring of coach replies → logs/coach_eval_S2.csv
```

### KPI comparison table

```
.venv\Scripts\python.exe scripts\kpi_report.py --systems S1 S2 [--since 2026-11-01] [--model @cf/zai-org/glm-4.7-flash]
```

- Writes `logs/kpi_compare.md` and `logs/kpi_compare.csv`: calculation accuracy, citation accuracy, block rate, false refusal rate, latency and Neurons per answer. For S2 it adds fallback rate, retries, failure rate by Audit rule, guardrail corrections and time per stage.
- KPIs use the judgments stored in `judgments` (`is_correct`, `citation_ok`, `refused`), not System 2's own Audit results. Coach calculation questions come from `logs/coach_eval_{system}.csv`, so run `tests/eval_coach.py` first.
- If one system has records from several models, the script warns you and reports them separately. It does not call the LLM or write to the database.

### Exporting logs and usage

```
.venv\Scripts\python.exe scripts/export_log.py           # writes logs/verification_log_v1.csv
.venv\Scripts\python.exe scripts/export_log.py --usage   # daily usage
```

- The verification log contains only successful batch-test records. It is a UTF-8 BOM CSV, so Excel shows Chinese text correctly.
- `--usage` prints calls, tokens, estimated Neurons and the share of the daily free quota, by UTC date and system.
- Add `--system S1|S2` to either command to see one system only.

### Free quota

Cloudflare Workers AI gives 10,000 free Neurons a day, reset at 08:00 Taiwan time. When they run out, requests fail and nothing is charged. The chat interface then says that today's free quota has been used up; you can continue after 08:00 the next day.

### Troubleshooting

- **"缺少金鑰：CF_ACCOUNT_ID、CF_API_TOKEN" (missing keys)**: `.env` does not exist or the keys are empty. See [Step 3](#step-3-api-keys).
- **No cited passages in any answer**: the vector store has not been built. See [Step 4](#step-4-build-the-knowledge-base-vector-store).
- **PowerShell says running scripts is disabled**: the commands here do not need `activate`; run `.venv\Scripts\python.exe` directly as shown.
- **`market_error` contains `Missing Subject Key Identifier`**: `.venv` was created with Python 3.13. Recreate it with 3.12 ([Step 2](#step-2-virtual-environment-and-packages)).

### Data sources

- **Knowledge base** (`data/docs/`): written from official sources. Each rule or number has its official URL, verification date and original quotation.
- **Historical prices** (`data/history/`): closing prices, dividends and splits from 2021-07 to 2022-12, TWSE public data obtained through [FinMind](https://finmind.github.io/) and downloaded once during development.
- **Live market data**: [TWSE OpenAPI](https://openapi.twse.com.tw) and [CBC open data](https://cpx.cbc.gov.tw/).
- **Language model**: [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/); you need your own account and keys.

### License

Code and documents are released under the [MIT License](LICENSE). Rights to the prices in `data/history/` and the laws and announcements quoted in `data/docs/` belong to their original providers.
