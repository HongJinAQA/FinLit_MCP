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

## 4. 觀察與限制

- **高利負債沒有被提到**：3 次回答都沒有明說「卡債年利率 15%」，第 1 次只說「確認預備金與高利負債狀況」。摘要中有 `high_interest_count: 1`、`invest_check.high_interest_first: true`，但沒有利率或金額（brief 不含金額），模型傾向只講最顯眼的兩個數字。改善方向需要使用者決定：
  - 在 SUMMARY_NOTE 加一句「high_interest_first 為 true 時要提到高利負債」（不是提示詞檔，可以改）；
  - 或在 brief 中加最高的負債年利率（是比率，不是金額）。
- **「建議先補足預備金再投資」**：這是理財規劃的先後順序，不是投資建議，A6 不擋，符合老師「個人資產管理優先」的方向。但它和規劃模式第 3–5 步「不告訴使用者應該先做什麼」（A10）的設計不同。qa 與 coach 沒有啟用 A10，是否要一致，留給使用者決定。
- **A4 每次第一版都不通過**：與本改版無關，是 0050 行情的資料日期寫法，重寫 1 次後通過；每則多 1 次 LLM 呼叫。
- **衍生比例推回金額**：「5 萬元 ÷ 占流動資產 100%」可以推回流動資產，已寫進主文件 10.1 已知限制（D-129）。
- **兩個不穩定的測試（已在分支 fix-replay-test-choice 修正）**：(1) tests/test_life_app.py::test_trade_button_reserve_and_fill 在 main 上本來就會偶爾失敗（5 次中 1 次）：前兩天的隨機事件花掉現金後，2,000 元的買單不成交；改成依當下現金決定下單金額，連跑 10 次都通過。(2) tests/test_replay.py::test_divergence_rules 用 inputs[0] 比對選擇，但 Y6（D-113）之後選擇之前可能先有下單；改成比對 kind 為 choice 的那一筆，連跑 12 次都通過。P1 合併後的第一次完整測試就是因為 (1) 失敗 1 個，當時的指令用 `| tail` 接在 `&&` 前，沒有擋下 push；兩個修正合併後完整測試連跑 2 次都是 825 passed。
- **未追蹤的「* 2.py」**：10 個檔案都和 git 歷史中 2026-10-30 的某個版本一模一樣。其中 `system2/__init__ 2.py` 和 `tests/test_llm_tools 2.py` 與現在的檔案相同，其餘 8 個是舊版本（例如 `coordinator 2.py` 對應 c84077a）。刪掉不會遺失任何內容，依使用者指示沒有刪除。

## 5. 分支與 commit

- profile-p0-spec：`docs(profile): [P0] add profile link spec and CFP positioning`
- profile-p1-link：
  - `docs(profile): [P1] apply P0 review fixes to spec and master doc`
  - `feat(profile): [P1] link plan summary to qa and coach`
  - `test(profile): [P1] add profile link unit tests`
  - `test(profile): [P1] add live test for plan summary in qa`
  - `docs(profile): [P1] add README, code tour and report`

## 6. 合併前的測試輸出

```text
.venv/bin/python -m pytest -q -p no:cacheprovider --ignore-glob='* 2.py'
825 passed, 17 deselected, 13 warnings in 79.58s

.venv/bin/python -m pytest -q -p no:cacheprovider -m live tests/test_profile_live.py -s
1 passed（3 次：27.71s、12.43s、5.64s）
```
