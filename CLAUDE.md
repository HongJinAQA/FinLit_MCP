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
9. docs/spec/architecture_client.md（規劃師與客戶改版，K0 建立；理財規劃練習的角色、客戶要求、重要事件、季度會議、評分，以及輔助 Agent 經 MCP 讀資料的範圍內以它為準。K7 新增第 9–18 節「角色分離」：客戶模式與 self 模式、會議摘要員、self 模式、K14 KPI；和同一份文件第 1–8 節衝突時以第 9 節起為準）

docs/design/s2_revamp_plan.md 是 System 2 改版計畫（理財規劃練習室 × 模擬財務人生），docs/design/product_design_proposal.md 是理財規劃練習室的產品設計，docs/design/s2_decisions.md 是開發中自行做的決定。開始任何階段或里程碑前，先讀相關章節；規格沒寫到的地方先問，不要自行假設。

System 1 已凍結（使用者於 2026-12-01 決定只開發 System 2）：S1 的程式與測試保留，維持可執行，但不再新增功能；第 6、15 條只在修改 S1 時適用。
例外（使用者於 2026-12-16 同意，docs/design/role_separation_plan.md 第 3.10 節第 2 點）：K14 的「沒有 MCP 的基準組」（單一 LLM，architecture_client.md 第 16 節）可以新增，只放在 scripts/kpi_life.py 與 scripts/kpi_life_baseline.py，只在評估時手動執行（需要連線），app 不呼叫；單元測試只能用假的 LLM 測它的情境與計分函式（第 14 條）。不加入 system1/。它不是 System 1 的功能；比照第 10 條，基準組的提示詞只放原始狀態文字，不放引擎算出的指標或試算結果。

## 環境
- 專案使用根目錄的 .venv 虛擬環境（Python 3.11 以上）。若 .venv 不存在，停下來請使用者先完成 M0，不要自行建立。
- 執行 Python 一律直接用虛擬環境內的直譯器，不依賴 activate：
  - macOS / Linux：.venv/bin/python
  - Windows：.venv\Scripts\python.exe
- 規格中的 python、pytest、streamlit 指令，一律改用「.venv 直譯器 -m pytest」「.venv 直譯器 -m streamlit run app.py」的形式執行。
- 安裝套件用「.venv 直譯器 -m pip install 套件名」，安裝後用「.venv 直譯器 -m pip freeze > requirements.txt」更新版本清單。
- 不得安裝到全域 Python，不得使用 sudo。

## 開發規則
條號沿用舊編號（其他文件以「開發規則第 n 條」引用），刪除的條號不重用。

2. 只使用 architecture_s1.md 第 2 節與 architecture_s2.md 第 2 節列出的套件（architecture_plan.md 不新增套件）；不得新增其他套件（例如 LangChain、LlamaIndex）。若認為必要，先說明理由並等待確認。
3. app.py 只負責畫面；知識問答與練習教練一律透過 shared/entry.py 執行（由 entry 依系統分派到 System 1 或 System 2），練習的引擎操作透過 shared/sim/ 執行。
4. 資料庫操作只能寫在 shared/db.py；向量庫操作只能寫在 system1/retriever.py 與 scripts/ingest_docs.py。其他檔案不得直接寫 SQL 或呼叫 Chroma；servers/finlit_knowledge.py 只能透過 system1/retriever.py 的函式存取向量庫。
5. 模型 ID、temperature、top_k、歷史輪數等設定一律從 config.yaml 讀取；金鑰只從 .env 讀取，不得寫進程式碼、紀錄、報告或 Git。
6. 不得替 System 1 加入計算工具、輸出檢查、因回答內容而重試、學習者檔案、資料來源與時效標記、抓取失敗通知或 Guardrail；這些屬於 System 2。指南第 0.3 節列出的已知缺口不得「順手修正」。
8. 市場資料只能透過 system1/market_context.py 接入，且這是 System 1 知識問答中唯一可以呼叫外部 API 的地方。System 2 中只有 servers/finlit_market.py 可以呼叫外部 API。例外：scripts/fetch_history.py 是開發用的歷史行情下載工具（使用者於 2026-12-01 允許），只在開發時手動執行，結果存成 data/history/ 的 CSV；System 1、System 2 與測試執行時都不得呼叫它。
10. 模擬引擎（shared/sim/）是練習中所有數字的唯一標準答案來源：只用 Python 標準函式庫，不呼叫 LLM、不連網。S1 教練的提示詞只能包含帳戶狀態、價格表與事件的文字，不得放入引擎算出的任何指標或試算結果。
11. 盲測練習中，介面與教練提示詞一律使用代稱與「第 n 個月」，不得出現真實代號、名稱或年月；揭曉只在帳戶結束後於介面顯示。
12. system1/prompts/ 與 system2/prompts/ 底下的提示詞檔（含 plan_*.md），只能照規格文件提供的原文建立或替換，不得自行改寫；規格以外的修改要使用者明確要求。
13. 每個函式加上型別註記與繁體中文 docstring；回傳資料結構用 pydantic 定義（shared/sim/ 可用 dataclasses）。
14. 單元測試不得呼叫 Cloudflare 或任何外部網站；需要連線的測試標記 @pytest.mark.live。
15. 指南的第一部分（檢查）是唯讀的：除了建立 docs/reports/s1_audit_report.md，不得修改任何檔案，也不得 commit。
16. MCP 一律使用 2026-07-28 修訂版（無狀態），依架構書 v3 第 2 節：建立 Client 時都傳入 `mode=MCP_PROTOCOL`（system2/mcp_client.py 的常數），不得使用 `"auto"` 或 `"legacy"`；Server 不得保存跨請求的狀態；不得使用 `ping`、logging capability 等 2026-07-28 已移除或棄用的功能。測試中直接建立的 `fastmcp.Client` 也一樣。

## 規劃師與客戶改版連續開發（使用者於 2026-12-15 授權）
適用於里程碑 K0 至 K6（docs/spec/architecture_client.md 第 0.3 節）。規則同「S2 改版連續開發」第 2–5 條；決策接續寫在 docs/design/s2_decisions.md（D-147 起）。
全部留在 client-revamp 分支：不合併到 main、不 push、不開 PR，由使用者之後決定。
| 代號 | 內容 |
| --- | --- |
| K0 | 施工規格、決策、提示詞原文、主文件改定位 |
| K1 | 6 個輔助 Agent 改經 MCP 讀資料 |
| K2 | 教練圓形按鈕、查看依據、步驟說明、捲動、付款方式 |
| K3 | 客戶資料唯讀與第 1–3 步 |
| K4 | 方案的客戶要求檢查、恢復規劃書 |
| K5 | 重要事件、自動事件、季度會議、規則版本 |
| K6 | 四面向評分、新版提示詞、README 與報告 |
Commit 訊息的里程碑代號為 [K0] 至 [K6]，例如 feat(life): [K5] add quarterly client meeting。

## 角色分離（使用者於 2026-12-16 規劃）
適用於里程碑 K7 至 K14，計畫見 docs/design/role_separation_plan.md（交接要讀的檔案見其第 11 節）。規則同「規劃師與客戶改版連續開發」；決策接續寫在 docs/design/s2_decisions.md（D-190 起；D-171 至 D-189 是規劃時的決定）。
程式留在 client-revamp 分支，不合併到 main；程式碼可以推到公開 origin 的分支（使用者於 2026-12-16 同意），docs/ 不推。K7 寫規格時更新 docs/spec/architecture_client.md 的新章節。
| 代號 | 內容 |
| --- | --- |
| K7 | 規格新章節、提示詞原文、決策、主文件 |
| K8 | 小修正：預備金目標的計算錯誤、「每月支出」改名、服務範圍、阿美學習目標、模擬頁的 AI 稱呼 |
| K9 | 第 4、5 步：對照方案不能選、提出／採用、規劃建議書 |
| K10 | 客戶模式第 6 步：客戶來問、規劃師建議；拿掉下單與暫停並調整 |
| K11 | 季度會議摘要員、self 季度自我檢視 |
| K12 | self 模式：我在意的事、評分標籤、年終評等、換你自己試試看 |
| K13 | MCP：get_plan_summary 只對 self 檔案 |
| K14 | 模擬財務人生的有／無 MCP KPI 比較 |
Commit 訊息的里程碑代號為 [K7] 至 [K14]，例如 feat(life): [K11] add quarterly meeting brief。

## Git 與 GitHub
1. 遠端儲存庫在 GitHub（HongJinAQA/FinLit_MCP，2026-12-13 起公開）；main 分支必須隨時可以執行。不得提交課程講義等第三方著作或個人資料。
2. 每個里程碑開一個短分支（名稱用「範圍-代號-英文簡述」，例如 life-y4-feedback；臨時修正用 fix-簡述）。開始前先執行 git switch main 與 git pull，再用 git switch -c 建立分支；合併後刪除該分支（本機與遠端）。
3. 測試範圍依改動類型決定（使用者於 2026-12-15 決定）：
   - 只改文件、整理檔案（.md、docs/）：不跑測試也可以合併到 main。
   - 在分支上改程式：commit 前只跑相關的測試檔，例如改 shared/life/ 就跑 tests/test_life*.py。
   - 合併到 main 前：跑一次全部單元測試。
   - 一個 commit 只做一件事，一個里程碑可以有多個 commit。
4. Commit 訊息格式：類型(範圍): [里程碑] 英文摘要。類型用 feat、fix、test、docs、chore，例如：feat(sim): [M8] add stock split handling；修正檢查項目用 fix(db): [A-L1] summary。
5. commit 前先執行 git status 與 git diff --staged 檢查；不得提交 .env、.venv/、data/chroma/、data/finlit.db、__pycache__/。這些必須列在 .gitignore。
6. 分支可以直接 push。里程碑驗收通過後由 Claude 自行合併到 main，不需要組員審查（使用者於 2026-12-01 授權）：有 gh CLI 時開 Pull Request 並以 merge commit 合併；沒有時在本機執行 git switch main、git pull、git merge --no-ff 分支名，依第 3 條跑完全部單元測試通過後再 push main。不得直接在 main 上 commit。
7. 不得使用 git push --force、git reset --hard，也不得改寫已經 push 的紀錄。
8. 若發現金鑰已經進入 commit，立刻停止並告知使用者；金鑰需要到 Cloudflare 撤銷重發，只刪檔案不夠。

## 完成回報
列出：
- 新增或修改的檔案
- 執行方式
- 驗收指令與實際輸出
- 所在分支與 commit 訊息
- 程式導覽（指南第 7 節），並累積寫入 docs/reports/code_tour.md
- 連續進行多個里程碑時，每個里程碑完成後在對話中簡短回報，全部完成後再給一份總報告（docs/reports/）
