# FinLit-MCP 開發規則

規格文件（依優先順序）：
1. docs/s1_review_guide_v3.md（System 1 檢查與修改指南 v3）
2. docs/architecture_v2.md（系統架構書 v2）
3. docs/architecture_v3.md（System 2 施工規格；System 1 與共用元件仍以前兩份為準）

兩者衝突時以第 1 份為準。docs/architecture_s1.md 與 docs/s1_change_request.md 若仍在專案中，僅供參考。開始任何階段或里程碑前，先讀兩份文件中相關的章節；規格沒寫到的地方先問，不要自行假設。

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
2. 只使用架構書 v2 第 2 節與架構書 v3 第 2 節列出的套件；不得新增其他套件（例如 LangChain、LlamaIndex）。若認為必要，先說明理由並等待確認。
3. app.py 只負責畫面；知識問答、練習教練與查證一律透過 shared/entry.py 執行（由 entry 依系統分派到 System 1 或 System 2），練習的引擎操作透過 shared/sim/ 執行。
4. 資料庫操作只能寫在 shared/db.py；向量庫操作只能寫在 system1/retriever.py 與 scripts/ingest_docs.py。其他檔案不得直接寫 SQL 或呼叫 Chroma；servers/finlit_knowledge.py 只能透過 system1/retriever.py 的函式存取向量庫。
5. 模型 ID、temperature、top_k、歷史輪數等設定一律從 config.yaml 讀取；金鑰只從 .env 讀取，不得寫進程式碼、紀錄、報告或 Git。
6. 不得替 System 1 加入計算工具、輸出檢查、因回答內容而重試、學習者檔案、資料來源與時效標記、抓取失敗通知或 Guardrail；這些屬於 System 2。指南第 0.3 節列出的已知缺口不得「順手修正」。
7. System 1+（S1+）是唯一的例外，且只能做指南第 4.2 節列出的兩件事：教練提示詞加入引擎指標、成交紀錄與下單試算；知識問答的名稱轉代號。第 6 條其餘禁止事項對 S1+ 同樣適用。
8. 市場資料只能透過 system1/market_context.py 接入，且這是 System 1 知識問答中唯一可以呼叫外部 API 的地方。System 2 中只有 servers/finlit_market.py 可以呼叫外部 API。
9. （已刪除：原為「不要建立 system2/ 或 servers/ 資料夾」，System 2 依架構書 v3 建立。）
10. 模擬引擎（shared/sim/）是練習中所有數字的唯一標準答案來源：只用 Python 標準函式庫，不呼叫 LLM、不連網。S1 教練的提示詞只能包含帳戶狀態、價格表與事件的文字，不得放入引擎算出的任何指標或試算結果。
11. 盲測練習中，介面與教練提示詞（S1 與 S1+）一律使用代稱與「第 n 個月」，不得出現真實代號、名稱或年月；揭曉只在帳戶結束後於介面顯示。
12. system1/prompts/ 與 system2/prompts/ 底下的提示詞檔，只能照規格文件提供的原文建立或替換，不得自行改寫；規格以外的修改要使用者明確要求。
13. 每個函式加上型別註記與繁體中文 docstring；回傳資料結構用 pydantic 定義（shared/sim/ 可用 dataclasses）。
14. 單元測試不得呼叫 Cloudflare 或任何外部網站；需要連線的測試標記 @pytest.mark.live。
15. 指南的第一部分（檢查）是唯讀的：除了建立 docs/s1_audit_report.md，不得修改任何檔案，也不得 commit。
16. MCP 一律使用 2026-07-28 修訂版（無狀態），依架構書 v3 第 2 節：建立 Client 時都傳入 `mode=MCP_PROTOCOL`（system2/mcp_client.py 的常數），不得使用 `"auto"` 或 `"legacy"`；Server 不得保存跨請求的狀態；不得使用 `ping`、logging capability 等 2026-07-28 已移除或棄用的功能。測試中直接建立的 `fastmcp.Client` 也一樣。

## Git 與 GitHub
1. 遠端儲存庫在 GitHub（私有）；main 分支必須隨時可以執行。
2. 每個階段或里程碑開一個分支：m4c-audit-fix、m5-eval、m6-market、m7-history、m8-engine、m9-practice、m10-coach、m11-eval-coach；System 2 依架構書 v3 第 9 節：s2-2-servers-a、s2-3-servers-b、s2-4-coordinator、s2-5-audit、s2-6-verify、s2-7-compare。開始前先執行 git switch main 與 git pull，再用 git switch -c 建立分支。
3. 驗收指令全部通過後才 commit；一個 commit 只做一件事，一個里程碑可以有多個 commit。
4. Commit 訊息格式：類型(範圍): [里程碑] 英文摘要。類型用 feat、fix、test、docs、chore，例如：feat(sim): [M8] add stock split handling；修正檢查項目用 fix(db): [A-L1] summary。
5. commit 前先執行 git status 與 git diff --staged 檢查；不得提交 .env、.venv/、data/chroma/、data/finlit.db、__pycache__/。這些必須列在 .gitignore。
6. commit 後詢問使用者是否 push 分支；不得直接 push 到 main。合併到 main 由使用者在 GitHub 開 Pull Request，經另一位組員看過後合併。
7. 不得使用 git push --force、git reset --hard，也不得改寫已經 push 的紀錄。
8. 若發現金鑰已經進入 commit，立刻停止並告知使用者；金鑰需要到 Cloudflare 撤銷重發，只刪檔案不夠。

## 完成回報
列出：
- 新增或修改的檔案
- 執行方式
- 驗收指令與實際輸出
- 所在分支與 commit 訊息
- 程式導覽（指南第 7 節），並累積寫入 docs/code_tour.md

完成的定義：本次階段或里程碑的所有驗收指令都執行通過，且已 commit（第一部分檢查除外，它只產出報告、不 commit）。
