# FinLit-MCP 開發規則

規格文件（依優先順序）：
1. docs/spec/project_master.md（專題主文件）
2. docs/spec/architecture_s1.md（System 1 與共用元件）
3. docs/spec/architecture_s2.md（System 2：知識問答與投資練習教練）
4. docs/spec/architecture_plan.md（理財規劃練習室，System 2 的 plan 模式；與前三份重疊的部分以前三份為準）
5. docs/spec/architecture_life.md（模擬財務人生，System 2 改版 L0 建立；改版範圍內以它與 docs/design/s2_revamp_plan.md 為準）
6. docs/spec/architecture_flow.md（規劃流程修訂，F0 建立；第 1–5 步的流程、評分、提示詞與允許清單以它與 docs/design/plan_flow_revision.md 為準）
7. docs/spec/architecture_daily.md（每日人生，Y0 建立；模擬財務人生改為 365 天的範圍內以它為準）
8. docs/spec/architecture_profile.md（財務資料連接，P0 建立；知識問答與投資練習讀取規劃的財務摘要、tutor／coach 提示詞 v2、側欄模式順序的範圍內以它為準）

docs/design/s2_revamp_plan.md 是 System 2 改版計畫（理財規劃練習室 × 模擬財務人生），docs/design/product_design_proposal.md 是理財規劃練習室的產品設計，docs/design/s2_decisions.md 是開發中自行做的決定。開始任何階段或里程碑前，先讀相關章節；規格沒寫到的地方先問，不要自行假設（改版的例外見「S2 改版連續開發」）。

System 1 已凍結（使用者於 2026-12-01 決定只開發 System 2）：S1 的程式與測試保留，維持可執行，但不再新增功能；第 6、15 條只在修改 S1 時適用。

## 環境
- 專案使用根目錄的 .venv 虛擬環境（Python 3.11 以上）。若 .venv 不存在，停下來請使用者先完成 M0，不要自行建立。
- 執行 Python 一律直接用虛擬環境內的直譯器，不依賴 activate：
  - macOS / Linux：.venv/bin/python
  - Windows：.venv\Scripts\python.exe
- 規格中的 python、pytest、streamlit 指令，一律改用「.venv 直譯器 -m pytest」「.venv 直譯器 -m streamlit run app.py」的形式執行。
- 安裝套件用「.venv 直譯器 -m pip install 套件名」，安裝後用「.venv 直譯器 -m pip freeze > requirements.txt」更新版本清單。
- 不得安裝到全域 Python，不得使用 sudo。

## 開發規則
1. 只做使用者本次指定的階段或里程碑，完成後停下來，不要開始下一個。
2. 只使用 architecture_s1.md 第 2 節與 architecture_s2.md 第 2 節列出的套件（architecture_plan.md 不新增套件）；不得新增其他套件（例如 LangChain、LlamaIndex）。若認為必要，先說明理由並等待確認。
3. app.py 只負責畫面；知識問答與練習教練一律透過 shared/entry.py 執行（由 entry 依系統分派到 System 1 或 System 2），練習的引擎操作透過 shared/sim/ 執行。
4. 資料庫操作只能寫在 shared/db.py；向量庫操作只能寫在 system1/retriever.py 與 scripts/ingest_docs.py。其他檔案不得直接寫 SQL 或呼叫 Chroma；servers/finlit_knowledge.py 只能透過 system1/retriever.py 的函式存取向量庫。
5. 模型 ID、temperature、top_k、歷史輪數等設定一律從 config.yaml 讀取；金鑰只從 .env 讀取，不得寫進程式碼、紀錄、報告或 Git。
6. 不得替 System 1 加入計算工具、輸出檢查、因回答內容而重試、學習者檔案、資料來源與時效標記、抓取失敗通知或 Guardrail；這些屬於 System 2。指南第 0.3 節列出的已知缺口不得「順手修正」。
7. （已刪除：原為 System 1+（S1+）的例外規則；S1+ 已於 2026-10-30 刪除，只比較 S1 與 S2，見 docs/spec/project_master.md 第 4.2 節。）
8. 市場資料只能透過 system1/market_context.py 接入，且這是 System 1 知識問答中唯一可以呼叫外部 API 的地方。System 2 中只有 servers/finlit_market.py 可以呼叫外部 API。例外：scripts/fetch_history.py 是開發用的歷史行情下載工具（使用者於 2026-12-01 允許），只在開發時手動執行，結果存成 data/history/ 的 CSV；System 1、System 2 與測試執行時都不得呼叫它。
9. （已刪除：原為「不要建立 system2/ 或 servers/ 資料夾」，System 2 依架構書 v3 建立。）
10. 模擬引擎（shared/sim/）是練習中所有數字的唯一標準答案來源：只用 Python 標準函式庫，不呼叫 LLM、不連網。S1 教練的提示詞只能包含帳戶狀態、價格表與事件的文字，不得放入引擎算出的任何指標或試算結果。
11. 盲測練習中，介面與教練提示詞一律使用代稱與「第 n 個月」，不得出現真實代號、名稱或年月；揭曉只在帳戶結束後於介面顯示。
12. system1/prompts/ 與 system2/prompts/ 底下的提示詞檔（含 plan_*.md），只能照規格文件提供的原文建立或替換，不得自行改寫；規格以外的修改要使用者明確要求。
13. 每個函式加上型別註記與繁體中文 docstring；回傳資料結構用 pydantic 定義（shared/sim/ 可用 dataclasses）。
14. 單元測試不得呼叫 Cloudflare 或任何外部網站；需要連線的測試標記 @pytest.mark.live。
15. 指南的第一部分（檢查）是唯讀的：除了建立 docs/reports/s1_audit_report.md，不得修改任何檔案，也不得 commit。
16. MCP 一律使用 2026-07-28 修訂版（無狀態），依架構書 v3 第 2 節：建立 Client 時都傳入 `mode=MCP_PROTOCOL`（system2/mcp_client.py 的常數），不得使用 `"auto"` 或 `"legacy"`；Server 不得保存跨請求的狀態；不得使用 `ping`、logging capability 等 2026-07-28 已移除或棄用的功能。測試中直接建立的 `fastmcp.Client` 也一樣。

## S2 改版連續開發（使用者於 2026-12-01 授權）
適用於模擬財務人生的里程碑 L0 至 L5（docs/design/s2_revamp_plan.md 第 10 節；L0 為施工規格 docs/spec/architecture_life.md）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| L0 | 施工規格：資料結構、燈號門檻、卡片格式、MCP 工具、提示詞原文 | life-l0-spec |
| L1 | shared/life/ 引擎整合、匯入 2022 年行情 | life-l1-engine |
| L2 | 卡片、行為紀錄、模擬財務人生畫面 | life-l2-cards-ui |
| L3 | 客戶資料表、MCP 工具、教練角色、盲測查核 | life-l3-coach |
| L4 | 年終燈號、參考等第、AI 評等與行為建議 | life-l4-review |
| L5 | 單元測試、連線測試、試玩準備 | life-l5-polish |
1. 開發規則第 1 條的例外：每個里程碑驗收通過、合併到 main 後，直接進入下一個，不停下來。
2. 規格沒寫到的地方自行決定，寫進 docs/design/s2_decisions.md（接續編號）；只有牽涉費用、隱私或法規時才停下來詢問。
3. 提示詞檔（開發規則第 12 條）的原文寫在 L0 的施工規格中，之後照規格原文建立。
4. 允許執行 @pytest.mark.live 的連線測試（消耗 Cloudflare 免費額度）。
5. 同一個驗收項目修正 3 次仍不通過時，停下來回報，不得跳過。
6. Commit 訊息的里程碑代號為 [L0] 至 [L5]，例如 feat(life): [L1] add monthly life engine。

## 規劃流程修訂連續開發（使用者於 2026-12-03 授權）
適用於規劃流程修訂的里程碑 F0 至 F5（docs/spec/architecture_flow.md 第 0.2 節；設計輸入為 docs/design/plan_flow_revision.md）。規則同「S2 改版連續開發」第 1–5 條；決策接續寫在 docs/design/s2_decisions.md（D-33 起）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| F0 | 施工規格、決策、提示詞原文 | flow-f0-spec |
| F1 | 資料結構、計算、6 步狀態機、方案槽、報告範本、結構化理由、畫面 | flow-f1-core |
| F2 | 第 2 步對話式蒐集 | flow-f2-intake |
| F3 | 第 3 步 AI 初步分析報告 | flow-f3-report |
| F4 | 評分員 v2、教練 v2、MCP 工具與允許清單 | flow-f4-coach |
| F5 | 連線測試、README、程式導覽、總報告 | flow-f5-polish |
Commit 訊息的里程碑代號為 [F0] 至 [F5]，例如 feat(plan): [F1] add scenario slots。

## 方案試算修訂連續開發（使用者於 2026-12-03 授權）
適用於存款動用與預備金參考線的里程碑 W0 至 W2（docs/spec/architecture_flow.md 第 18 節；設計輸入為 docs/design/plan_flow_revision.md 第 9 節）。規則同「S2 改版連續開發」第 1–5 條；決策接續寫在 docs/design/s2_decisions.md（D-54 起）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| W0 | 施工規格、決策 | flow-w0-spec |
| W1 | 資料結構、計算、方案與目標月數、比較表、規劃書與取捨、第 6 步銜接、畫面 | flow-w1-core |
| W2 | MCP 工具、評分員輸入、連線測試、README、程式導覽、報告 | flow-w2-tools |
Commit 訊息的里程碑代號為 [W0] 至 [W2]，例如 feat(plan): [W1] add one-time savings withdrawal。

## 每日人生改版連續開發（使用者於 2026-12-04 授權：「自行評估與開發，等我早上睡醒的測試後再修改」）
適用於模擬財務人生改為 365 天的里程碑 Y0 至 Y4（docs/spec/architecture_daily.md 第 0.3 節；Y4 為第 15 節）。規則同「S2 改版連續開發」第 1–5 條；決策接續寫在 docs/design/s2_decisions.md（D-70 起）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| Y0 | 施工規格、決策 | life-y0-spec |
| Y1 | 每日行情、台灣生活環境與角色細節、每日引擎、事件 | life-y1-engine |
| Y2 | 資料表、服務、每日畫面、年終一年回顧 | life-y2-daily-ui |
| Y3 | MCP 工具與教練銜接、連線測試、README、程式導覽、總報告 | life-y3-polish |
| Y4 | 試玩回饋修正：下單入口與預約單、每天 3 秒與捲簾、事件多樣化、含前導行情的走勢圖（使用者 2026-12-10 試玩後提出） | life-y4-feedback |
| Y5 | 第二輪試玩回饋：計算式結果、千分位、AI 的第二個方案、三欄理由與 AI 草擬取捨、付款帳戶、角色的生活條件（使用者 2026-12-10 提出；architecture_daily.md 第 16 節） | life-y5-feedback |
| Y6 | 第三輪試玩回饋：指標卡完整顯示數字、有選項時也能下單、隨時的總結、持股的目前報酬（使用者 2026-12-12 提出；architecture_daily.md 第 18 節） | life-y6-feedback |
Commit 訊息的里程碑代號為 [Y0] 至 [Y4]，例如 feat(life): [Y1] add daily engine。

## 平行人生連續開發（使用者於 2026-12-10 授權）
適用於「如果當初…」的里程碑 C0 至 C2（docs/spec/architecture_daily.md 第 17 節）。C0 完成後停下來給使用者看；C1–C2 依「S2 改版連續開發」第 1–5 條連續開發；決策接續寫在 docs/design/s2_decisions.md（D-98 起）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| C0 | 施工規格、決策、提示詞原文 | life-c0-spec |
| C1 | 資料結構與重跑函式、單元測試 | life-c1-replay |
| C2 | MCP 工具、教練與允許清單、畫面、連線測試、README、程式導覽、報告 | life-c2-tool |
Commit 訊息的里程碑代號為 [C0] 至 [C2]，例如 feat(life): [C1] add counterfactual replay。

## 財務資料連接連續開發（使用者於 2026-12-13 授權）
適用於知識問答與投資練習讀取規劃財務摘要的里程碑 P0 至 P1（docs/spec/architecture_profile.md 第 0.2 節；依老師期末前回饋）。P0 完成後停下來給使用者看；P1 依「S2 改版連續開發」第 1–5 條連續開發；決策接續寫在 docs/design/s2_decisions.md（D-126 起）。
| 代號 | 內容 | 分支 |
| --- | --- | --- |
| P0 | 施工規格、決策、提示詞原文、主文件改定位 | profile-p0-spec |
| P1 | 實作與測試、連線測試、README、程式導覽、報告 | profile-p1-link |
Commit 訊息的里程碑代號為 [P0]、[P1]，例如 feat(profile): [P1] link plan summary to qa and coach。

## Git 與 GitHub
1. 遠端儲存庫在 GitHub：開發用的 HongJinAQA/FinLit_MCP（私有），另有公開版 HongJinAQA/FinLit-MCP（只有一個初始 commit、不含 docs/course/，由私有 main 匯出）；main 分支必須隨時可以執行。
2. 每個里程碑開一個短分支（名稱見「S2 改版連續開發」；臨時修正用 fix-簡述）。開始前先執行 git switch main 與 git pull，再用 git switch -c 建立分支；合併後刪除該分支（本機與遠端）。
3. 驗收指令全部通過後才 commit；一個 commit 只做一件事，一個里程碑可以有多個 commit。
4. Commit 訊息格式：類型(範圍): [里程碑] 英文摘要。類型用 feat、fix、test、docs、chore，例如：feat(sim): [M8] add stock split handling；修正檢查項目用 fix(db): [A-L1] summary。
5. commit 前先執行 git status 與 git diff --staged 檢查；不得提交 .env、.venv/、data/chroma/、data/finlit.db、__pycache__/。這些必須列在 .gitignore。
6. 分支可以直接 push。里程碑驗收通過後由 Claude 自行合併到 main，不需要組員審查（使用者於 2026-12-01 授權）：有 gh CLI 時開 Pull Request 並以 merge commit 合併；沒有時在本機執行 git switch main、git pull、git merge --no-ff 分支名，跑完全部單元測試通過後再 push main。不得直接在 main 上 commit。
7. 不得使用 git push --force、git reset --hard，也不得改寫已經 push 的紀錄。
8. 若發現金鑰已經進入 commit，立刻停止並告知使用者；金鑰需要到 Cloudflare 撤銷重發，只刪檔案不夠。

## 完成回報
列出：
- 新增或修改的檔案
- 執行方式
- 驗收指令與實際輸出
- 所在分支與 commit 訊息
- 程式導覽（指南第 7 節），並累積寫入 docs/reports/code_tour.md
- 連續開發時，每個里程碑完成後在對話中簡短回報，全部完成後再給一份總報告（docs/reports/）

完成的定義：本次階段或里程碑的所有驗收指令都執行通過，且已 commit 並合併到 main（第一部分檢查除外，它只產出報告、不 commit）。
