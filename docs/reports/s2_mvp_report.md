# 理財規劃練習室 MVP 開發報告（P0–P6）

2026-11-30 · 分支 `s2-mvp`

> **更新（2026-11-30）**：依使用者指示，config.yaml 已改用 `@cf/zai-org/glm-4.7-flash` 並關閉推理（決策 D-19）；連線測試 10 項中 9 項通過，唯一失敗的是央行利率 API 的欄位變動（`KeyError: 'adjust_date'`），與模型無關。已刪除被取代的舊檔案：docs/kb_drafts/、docs/perposal.md、logs/coach_eval_S1+.csv。下方第 6 節保留當時的比較紀錄。

## 1. 摘要

依 docs/design/product_design_proposal.md 完成「理財規劃練習室」MVP 的 P0 到 P6。主軸是 CFP 服務項目「現金流與負債管理（含緊急預備金）」，以練習與教育為目的。

- **流程**：使用者可以照 CFP 步驟走完：界定範圍、蒐集資料、財務健檢、排優先順序、方案試算、規劃書、每月追蹤。沒有 AI 也能走完全部步驟。
- **AI 教練**：在旁邊解釋與追問；回答中的每個數字都經過查核，逐句通過才顯示。
- **權限與隱私**：AI 只能透過 MCP 工具取得資料，可用的權限依步驟與使用者的同意決定。

**有兩件事需要你處理：**

1. **專案設定的模型已被 Cloudflare 停用**：`@cf/qwen/qwen3-30b-a3b-fp8` 回應 HTTP 410，S1、S2 所有呼叫 LLM 的功能目前都會失敗。換模型牽涉費用，也影響全組的比較實驗，所以我沒有修改 config.yaml（第 6 節）。
2. **合併方式**：s2-mvp 是以組員的 m7-onward 分支為基礎開發的，m7-onward 還沒有 PR（第 8 節）。

## 2. 開始時的重要發現

規劃開發順序時，我只看了 main，誤以為模擬引擎和 System 2 都還沒做。實際開發前檢查遠端分支，才發現 `origin/m7-onward` 已經有完整的 System 2（MCP Client、Coordinator、Audit A1–A9、Guardrail、四個 MCP Server）和模擬引擎，只是還沒合併。

因此 s2-mvp 以 m7-onward 為基礎（決策 D-01），把理財規劃做成既有 System 2 的第三種模式 `plan`（D-02）。既有的 Coordinator、Audit、Guardrail、引用產生全部沿用，只新增 plan 需要的部分，原本的 502 個測試全部維持通過。

## 3. 各階段完成項目

| 階段 | 完成項目 | 驗收測試 |
| --- | --- | --- |
| P0 | 施工規格 docs/spec/architecture_plan.md、決策紀錄 docs/design/s2_decisions.md、CLAUDE.md 加入 s2-mvp 連續開發規則 | — |
| P1 | 計算核心 shared/plan/calc.py：健檢摘要、預備金、還款試算（先還高利率或先還小額）、優先順序、每月模擬、方案比較、差異、資料檢查；規則檔附版本號 | test_plan_calc.py（17） |
| P2 | 7 張資料表（樂觀鎖、冪等、刪除、保存期限）、三個練習角色與可重現的事件卡、檔案服務（快取、同意項目、待確認變更、匯出匯入） | test_plan_db.py（14） |
| P3 | 步驟狀態機與規則評分、規劃書、月份推進、徽章、解鎖條件、學習角落、Streamlit 畫面 | test_plan_flow.py（12）、test_plan_app.py（4） |
| P4 | 三個 MCP Server、能力憑證、Coordinator 的 plan 模式、A10、個資遮罩、規劃書 AI 評分、教練面板 | test_plan_coordinator.py（14） |
| P5 | 權限與隱私分層、同意項目即時生效、stdio 子行程整合、保存期限自動清理 | test_plan_servers.py（13） |
| P6 | 逐句查核串流、並行預先呼叫與時間預算、斷路器、速率限制、同一使用者只採用最新一輪、開場評語預先產生 | test_plan_stream.py（14） |

全部單元測試：**590 個通過**（`.venv\Scripts\python.exe -m pytest`，不連網）。

## 4. 對應教授回饋

| 教授的回饋 | 系統中的對應 |
| --- | --- |
| AI 驗證與回饋效果好 | 延續並強化：每則回答經過 Audit（A1、A2、A3、A5、A6、A10），畫面顯示「✓ 數字已查核 n/n」，點開可以看到計算式 |
| 說明 MCP 架構的優勢 | 計算與語言分離、權限控管到工具層級、隱私分層、可以並行、規則有版本（第 5 節） |
| 年薪、總資產作為背景資訊 | 第 2 步蒐集收入、支出、資產、負債、保險；教練預設只拿到衍生數值，使用者同意後才拿到原始金額 |
| 先講清楚目的；以教育為主時個人資產管理比投資重要 | 定位為教育練習；投資排在優先順序最後，預備金滿 3 個月且高利負債還清才解鎖投資練習 |
| 參考 CFP、AFP 的服務方式 | 七個步驟對應 CFP 六步驟加每月追蹤；AI 扮演追問與查核的教練，不替使用者做決定 |

## 5. MCP 架構重點

```text
畫面（ui/plan_page.py）→ shared/entry.py → Coordinator（plan 模式）
  INPUT_GUARD（個資遮罩）→ PREPARE（並行預先呼叫）→ DRAFT ⇄ AUDIT → FALLBACK → OUTPUT_GUARD → FINALIZE
        │ 每輪簽發短效能力憑證 cap（綁定參數，LLM 看不到）
        ▼
  finlit-profile（D／R／W）  finlit-plan（C）  finlit-practice（D）  finlit-knowledge（既有）
```

- **權限等級**：C 純計算；D 衍生數值；R 原始金額（需要使用者同意）；W 只能提出變更，使用者按確認才生效。送出答案、推進月份不是 MCP 工具，LLM 無從呼叫。
- **能力憑證**：以 HMAC-SHA256 簽章，綁定 profile_id、權限、步驟與 60 秒效期。工具沒有 profile_id 參數，所以提示詞注入也讀不到別人的資料（已有測試）。
- **隱私分層**：沒有 R 時，摘要不含收入、資產等金額，公式也不帶代入的數字。每次讀取都記錄下來，「資料與隱私」頁看得到。
- **依步驟開放工具**：例如第 4 步送出排序前，教練拿不到建議順序。

## 6. 實測與需要你決定的事

**模型被停用。** 我查詢了帳號可用、支援工具呼叫的模型，結果如下（只用免費額度）：

| 模型 | 價格（每百萬 token，輸入／輸出） | 實測 |
| --- | --- | --- |
| `@cf/qwen/qwen3-30b-a3b-fp8`（原本） | — | HTTP 410，已停用 |
| `@cf/zai-org/glm-4.7-flash` | 0.0605／0.4 美元 | 可用；要關閉推理（`llm.extra_body`），否則字數全用在推理上 |
| `@cf/google/gemma-4-26b-a4b-it` | 0.1／0.3 美元 | 草稿常為空白，只能降級成模板 |
| `@cf/qwen/qwen3.8-27b` | 0.45／3.2 美元 | 未測（約貴 9 倍） |

建議改用 `@cf/zai-org/glm-4.7-flash`，在 config.yaml 的 `llm` 區段設定：

```yaml
  model: "@cf/zai-org/glm-4.7-flash"
  extra_body:
    chat_template_kwargs:
      enable_thinking: false
```

但這會影響組員的 S1／S2 比較實驗（兩邊要用同一個模型），請和組員確認後再改。

**用 GLM-4.7-flash 實測的結果：**

- 教練回答多數一版就通過查核。發現 A2 會擋下「想投資 1 萬元，結餘 8,000 元，還差 2,000 元」這種用使用者數字算出的數字，已經在 plan 模式放寬（D-15），並保留「錯的數字不會碰巧過關」的測試。
- 規劃書評分可以正常回傳。
- **回應速度沒有達到目標**：串流第一句約 6.9 秒，目標是 2 秒。拆開來看，知識檢索約 1.7 秒（Cloudflare embedding），模型第一個字 0.4–2 秒，再加上要等第一句寫完整才能查核。改善方向寫在 architecture_plan.md 第 11.4 節。

## 7. 執行方式

```
.venv\Scripts\python.exe -m pip install -r requirements.txt   # m7-onward 需要 fastmcp
.venv\Scripts\python.exe -m streamlit run app.py
```

- **開啟功能**：側欄「模式」選「理財規劃練習」，再選一個練習角色。
- **測試**：`.venv\Scripts\python.exe -m pytest`。
- **連線測試**：先設定 `$env:FINLIT_LIVE_MODEL = "@cf/zai-org/glm-4.7-flash"`，再執行 `.venv\Scripts\python.exe -m pytest -m live tests/test_plan_live.py -s`。

## 8. 合併建議

s2-mvp 包含 m7-onward 的 63 個 commit，加上本次的 15 個 commit（P0–P6、換模型、清理舊檔）。兩段合併都已用 `git merge-tree` 確認沒有衝突。建議順序：

1. 先開 `m7-onward → main` 的 PR（組員的 System 2 與模擬引擎）：https://github.com/HongJinAQA/FinLit_MCP/compare/main...m7-onward ，審查後以「Create a merge commit」合併（不要用 Squash 或 Rebase，否則第 2 個 PR 會重複列出這些 commit）。
2. 再開 `s2-mvp → main` 的 PR，這時的差異就只剩本次的工作：https://github.com/HongJinAQA/FinLit_MCP/compare/main...s2-mvp ，同樣以「Create a merge commit」合併。

如果想一次合併，也可以直接開 s2-mvp 的 PR，但審查範圍會包含組員的全部工作。

## 9. 不在這次範圍內

- **P7**：投資練習依解鎖狀態限制進入。解鎖條件已完成，模擬引擎也已經在 m7-onward，剩下的是畫面串接，工作量小。
- **P8 正式版**：響應式網頁、API 層、PostgreSQL、Redis、Streamable HTTP、欄位與匯出檔加密、正式身分機制。需要先決定部署環境與費用。
- **知識庫**：沒有新增文件。知識庫文件需要可查證的官方來源，應由組員撰寫（D-10）。

## 10. 開發中的決定

共 18 項，完整理由見 docs/design/s2_decisions.md。最重要的幾項：

- **D-01**：以 m7-onward 為基礎。
- **D-03**：匿名 profile 放在網址。
- **D-04、D-09**：MVP 不加密。
- **D-07**：試算中的投資以本金計算，不假設報酬。
- **D-14**：模型停用，交由你決定。
- **D-15**：plan 模式的 A2 放寬。
