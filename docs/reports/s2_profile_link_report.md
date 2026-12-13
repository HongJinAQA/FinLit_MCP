# 財務資料連接 總報告（P0–P1）

2026-12-13 · 規格：docs/spec/architecture_profile.md · 決策：docs/design/s2_decisions.md D-126 至 D-133

## 1. 為什麼做

老師期末前的回饋：

- AI 應掌握使用者的總資產與年收入。
- 教育目的下，個人資產管理比投資管理重要。
- 參考 CFP／AFP 的服務流程思考 AI 的角色。
- 多說明 MCP 架構的優勢。

當時的問題：

- 知識問答與投資練習只讀學習者檔案（投資期間、可投資金額、預算、風險偏好）。
- 理財規劃的收入、支出、資產、負債放在另一個身分（`?pid`），兩邊沒有連接。
- 使用者問「拿 5 萬元買 0050 可以嗎」時，AI 不知道他的預備金不到 2 個月。

## 2. 做了什麼

| 項目 | 結果 |
| --- | --- |
| 身分連接 | qa 與 coach 綁定網址的 `?pid`。條件：第 2 步「蒐集資料」已完成，且側欄勾選（預設勾選，註明「只讀比率與月數，不含金額」）。Coordinator 會再檢查一次（D-126） |
| 答案卷 | 有連接時，Coordinator 最後呼叫 finlit-profile.get_plan_summary（只有 D、brief、不含金額），編號放進答案卷，A1–A3 照樣查核。沒有連接時不呼叫，改加一則說明（D-127、D-128、D-133） |
| 衍生欄位 | `invest_check`：這筆錢占流動資產、總資產的比例，相當於幾個月結餘，投入後的預備金月數、燈號、是否低於下界，以及有沒有高利負債。由 shared/plan/calc.investment_check 計算（D-129） |
| 「這筆錢」 | qa 只取訊息中唯一的金額；coach 只在 pre_trade 取買進金額。不使用學習者檔案的 investable_amount，因為那是不同身分的資料（D-128，使用者審閱修改） |
| 提示詞 | tutor_v2、coach_v2：先對照預備金月數、高利負債與這筆錢占資產的比例；沒有財務摘要時請使用者先完成「蒐集資料」；比例照抄並寫成「占流動資產的 X%」，避開 A6 的詞形（D-130） |
| 側欄 | 理財規劃練習（預設）、知識問答、投資練習（「規劃中的投資模組」），三個都有說明（D-131） |
| 主文件 | 第 1、3 章改定位為「以 CFP／FPSB 六步驟為架構的個人理財規劃教練」，新增 3.0 六步驟對照表；新增 7.9「為什麼用 MCP」（五點附程式位置）；新增 10.1「已知限制」；新增 14.2 R-05（D-132） |

## 3. 驗收

### 3.1 單元測試

```text
.venv/bin/python -m pytest -q -p no:cacheprovider --ignore-glob='* 2.py'
```

825 passed（原本 812，新增 13）。新增 tests/test_profile_link.py 的 13 個測試：

- 有 pid、沒有 pid；
- 答案卷中沒有原始金額（欄位名稱與數值都比對）；
- 沒有金額與兩個金額時不計算、學習者檔案不被使用；
- 第 2 步未完成時不連接；
- coach pre_trade 用下單金額、chat 不計算、盲測詞不出現；
- 使用者同意 R 時憑證仍只有 D；
- 答案卷不超過預算；
- investment_check 的公式與邊界；
- 金額抽取；
- 工具的金額上限與規劃模式不變；
- 側欄；
- 提示詞與規格原文一字不差。

既有測試的修改：

- test_app 的知識問答測試先切到知識問答（預設模式改了）。
- test_entry 的假函式接受 plan_pid。
- test_system2_answer 的 prompt_version 改為 s2-v2。

### 3.2 連線測試

```text
.venv/bin/python -m pytest -q -p no:cacheprovider -m live tests/test_profile_live.py -s
```

小陳（預備金 1.79 個月、1 筆高利負債、流動資產 5 萬元）問「我想拿 5 萬元買 0050，可以嗎？」。連續跑 3 次都通過：

| 次 | 回答（不含固定的風險揭露） | 查核 |
| --- | --- | --- |
| 1 | 這筆錢占流動資產 100% [1]，投入後預備金剩 0 個月 [1]，屬於高風險配置。0050 昨收 86.15，今日下跌 4.95（資料日期 2026-12-11）[2]。建議先確認預備金與高利負債狀況，再決定是否投入。 | 通過；第一版 A4 不通過（市場數值），重寫 1 次；LLM 2 次 |
| 2 | 這筆錢占流動資產 100% [1]，投入後預備金剩 0 個月 [1]，目前預備金不足（1.79 個月）[1]，建議先補足預備金再投資。0050 昨收 86.15 元（2026-12-11）[2]。 | 通過；重寫 1 次（A4）；LLM 2 次 |
| 3 | 這筆錢占流動資產 100% [1]，投入後預備金剩 0 個月 [1]，建議先補足預備金再投資。元大台灣50 昨收 86.15 元（資料日期 2026-12-11）[2]。 | 通過；重寫 1 次（A4）；LLM 3 次 |

每次都驗證了以下各項：

- 沒有被輸入 Guardrail 拒絕（guard_flags 為空）；
- 不是 fallback；
- 最後一版 A3、A6 通過；
- 引用了財務摘要的編號；
- 「n 個月」的數字與 emergency_months 或 emergency_months_after 相符；
- 「占流動資產 100%」沒有被 A6 擋下。

### 3.3 待決事項修正後的連線測試（D-134、D-135）

使用者決定：(1) `invest_check.high_interest_first` 為 true 時，回答必須提到高利負債；(2) qa 與 coach 不用指令式建議（「建議先…再…」），也不給「高風險配置」這類評斷，改成照財務摘要說出事實 [n]、引用知識庫中預備金的常見參考範圍 [n]，最後用一個問題請使用者自己判斷。寫在 SUMMARY_NOTE，不改提示詞檔；qa 與 coach 不啟用 A10。

為了讓回答引用得到參考範圍，財務摘要讀取成功時再固定查一次 search_docs（「緊急預備金的建議金額 幾個月生活費」，k=1；D-135）。qa 原本的 search_docs 用使用者的原句查詢，查不到 A-01，coach 則不查知識庫。查的時候發現本機向量庫只有 3 份舊文件（A–F 系列 19 份已經 commit，但沒有重跑匯入），重跑 `scripts/ingest_docs.py` 後是 22 份、178 段。data/chroma/ 不進 Git，**組員的環境也要重跑一次**。

連線測試多驗證 3 項：回答有「高利」；沒有「建議先」；沒有「高風險」。同一個驗收項目共修正 3 次：

| 修正 | SUMMARY_NOTE 的寫法 | 3 次連線測試 |
| --- | --- | --- |
| 1 | 照使用者的原句加兩段 | 1 次通過。2 次寫出「建議先處理高利負債與建立預備金」 |
| 2 | 明列不得出現的字（建議先、應該先、最好先、高風險），附上參考範圍與結尾問題的句型 | 1 次通過；語氣都改好了。2 次沒有提到高利負債 |
| 3 | 改成「依序寫四句」：①比例與月數、②「你有 N 筆高利負債 [n]」（N 照抄 high_interest_count）、③知識庫參考範圍、④一個問題 | **3 次都通過** |

第 3 次修正後，3 次的回答完全相同（不含固定的風險揭露）：

> 這筆錢占流動資產的 100% [1]，投入後預備金剩 0 個月 [1]。你有 1 筆高利負債 [1]。知識庫的常見參考範圍是 3 至 6 個月的生活費 [2]。對照這個範圍，你覺得這筆錢現在投入適合你嗎？

每次都驗證了以下各項：

- 有提到高利負債；
- 沒有「建議先」與「高風險」；
- 沒有被輸入 Guardrail 拒絕；
- 不是 fallback；
- A1–A9 全部通過，第一版就通過（retries=0，LLM 1 次）；
- [2] 是固定查詢回來的 A-01 段落，有被引用。

回答不再提 0050 的行情，所以 3.2 中每次第一版都卡住的 A4 這次沒有出現。

## 4. 觀察與限制

- **高利負債與「建議先補足預備金」（已處理，見 3.3）**：P1 的 3 次回答都沒有明說高利負債，而且用了「建議先補足預備金再投資」與「高風險配置」。使用者決定改成陳述事實、引用參考範圍、用問題請使用者判斷（D-134），qa 與 coach 不啟用 A10。代價是回答變得很制式（3 次都一樣），而且只回答財務狀況，沒有再說明 0050 本身；如果希望保留標的說明，可以在第 ④ 句之前加一句。
- **A4 每次第一版都不通過**：與本改版無關，是 0050 行情的資料日期寫法，重寫 1 次後通過；每則多 1 次 LLM 呼叫。
- **衍生比例推回金額**：「5 萬元 ÷ 占流動資產 100%」可以推回流動資產，已寫進主文件 10.1 已知限制（D-129）。
- **兩個不穩定的測試（已在分支 fix-replay-test-choice 修正）**：(1) tests/test_life_app.py::test_trade_button_reserve_and_fill 在 main 上本來就會偶爾失敗（5 次中 1 次）：前兩天的隨機事件花掉現金後，2,000 元的買單不成交；改成依當下現金決定下單金額，連跑 10 次都通過。(2) tests/test_replay.py::test_divergence_rules 用 inputs[0] 比對選擇，但 Y6（D-113）之後選擇之前可能先有下單；改成比對 kind 為 choice 的那一筆，連跑 12 次都通過。P1 合併後的第一次完整測試就是因為 (1) 失敗 1 個，當時的指令用 `| tail` 接在 `&&` 前，沒有擋下 push；兩個修正合併後完整測試連跑 2 次都是 825 passed。
- **另一個不穩定的測試（未修正，待使用者決定）**：tests/test_daily_tools.py::test_year_end_chat_fits_answer_sheet 單獨連跑 20 次失敗 2 次。原因不在測試：在某些隨機的一年裡，年終的 get_life_review 結果太大，刪光檢索段落後仍超過答案卷預算，system2/context.py 丟出 ContextBudgetError，教練在呼叫 LLM 前就給出固定說明。也就是說，大約 1/10 的使用者在年終聊天時會拿到「我暫時無法產生說明」。這和本次修改無關（本次只改 qa、coach 的 _plan_link）。修正需要決定怎麼縮短 get_life_review 進答案卷的內容（例如事件與選擇只留最近 N 筆或只留摘要）。
- **未追蹤的「* 2.py」**：10 個檔案都和 git 歷史中 2026-10-30 的某個版本一模一樣。其中 `system2/__init__ 2.py` 和 `tests/test_llm_tools 2.py` 與現在的檔案相同，其餘 8 個是舊版本（例如 `coordinator 2.py` 對應 c84077a）。刪掉不會遺失任何內容，依使用者指示沒有刪除。

## 5. 分支與 commit

- fix-profile-notes：`fix(profile): [P1] state facts and ask instead of advising in summary note`

- profile-p0-spec：`docs(profile): [P0] add profile link spec and CFP positioning`
- profile-p1-link：
  - `docs(profile): [P1] apply P0 review fixes to spec and master doc`
  - `feat(profile): [P1] link plan summary to qa and coach`
  - `test(profile): [P1] add profile link unit tests`
  - `test(profile): [P1] add live test for plan summary in qa`
  - `docs(profile): [P1] add README, code tour and report`

## 6. 合併前的測試輸出

P1 合併前：

```text
.venv/bin/python -m pytest -q -p no:cacheprovider --ignore-glob='* 2.py'
825 passed, 17 deselected, 13 warnings in 79.58s

.venv/bin/python -m pytest -q -p no:cacheprovider -m live tests/test_profile_live.py -s
1 passed（3 次：27.71s、12.43s、5.64s）
```

fix-profile-notes 合併前（第一次完整測試因 4. 的年終聊天測試失敗 1 個，重跑通過）：

```text
.venv/bin/python -m pytest -q -p no:cacheprovider --ignore-glob='* 2.py'
826 passed, 17 deselected, 13 warnings in 75.31s

.venv/bin/python -m pytest -q -p no:cacheprovider -m live tests/test_profile_live.py -s
1 passed（第 3 次修正後連跑 3 次：3.38s、3.09s、3.23s）
```
