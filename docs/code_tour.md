# 程式導覽

每個里程碑完成時累積寫入：本次新增或修改的檔案做什麼、主要函式的輸入與輸出、和哪些檔案互動，以及一個口試可能被問的問題。
M5 之前的檔案總覽見 docs/s1_audit_report.md 的「程式導覽」一節。

## M5 批次測試與 Log

| 檔案 | 用途 | 主要函式（輸入 → 輸出） | 互動 |
| --- | --- | --- | --- |
| config.yaml、shared/config.py | 新增 `paths.dialogues`（F6 對話腳本資料夾）與 `usage` 區段（每次呼叫預估 Neurons、每日免費額度） | `load_config() -> Config`，多了 `Config.usage: UsageSettings` | run_tests.py 讀 dialogues；export_log.py 讀 usage |
| shared/testset.py（新） | 讀取測試集 CSV 與 F6 對話腳本，run_tests 與 export_log 共用 | `load_testset(path) -> list[EvalCase]`：可含 BOM，選填欄位空白時用預設值，數值可含千分位；`load_dialogue(path, case_id) -> Dialogue`：檢查 case_id 一致、至少 15 輪、沒有空白輪 | 被 tests/run_tests.py、scripts/export_log.py 使用 |
| shared/db.py | 新增判定與查詢函式，SQL 仍只在這裡 | `log_judgment(turn_id, auto_flag) -> int`：建立 judgments 一列；`list_case_results() -> list[CaseResult]`：成功的批次紀錄加上最新一筆判定；`list_turns() -> list[TurnRow]`：全部紀錄 | 被 run_tests.py、export_log.py 使用 |
| tests/run_tests.py | 批次測試：一般題每題一個新 session；F6 逐輪累積歷史；可接續；F1 自動初判 | `run(system, runs, case_id, simulate_market_failure, only) -> int`（0 正常、2 額度用完）；`extract_numbers(text) -> list[float]`；`auto_flag(case, text) -> str | None` | 呼叫 system1/answer.py 的 answer()；用 db.count_runs 判斷跳過、db.log_judgment 寫判定 |
| scripts/export_log.py（新） | 匯出 Verification Log v1.0（UTF-8 BOM CSV）；`--usage` 依 UTC 日期與系統統計用量 | `export_log(path) -> int`（寫入筆數）；`build_log_rows(results, cases) -> list[dict]`；`usage_rows(turns, settings) -> list[UsageRow]`；`print_usage(rows, settings)` | 讀 db.list_case_results、db.list_turns 與測試集；寫 logs/verification_log_v1.csv |
| tests/test_run_tests.py、tests/test_export_log.py、tests/test_db.py | 單元測試，answer() 換成假的、資料庫用暫存檔，不連網 | | |

**口試問題：為什麼 F6 只有最後一輪寫入 test_case_id？**

F6 測的是「條件在第 1 輪說出、超過 10 輪視窗後是否被遺忘」，評分只看最後一輪的回答。中間輪寫入 test_case_id 的話，同一題同一次會有十幾筆紀錄，`count_runs` 判斷是否跳過、Verification Log 的編號（case_id-run_no）都會重複。中間輪仍然寫入 turns（有 session_id），需要時可以用 session_id 還原整段對話。

**口試問題：為什麼用量統計用 UTC 日期，而不是台北日期？**

Cloudflare 免費額度在 UTC 00:00（台灣時間 08:00）重置。用台北日期統計的話，台灣早上 0 點到 8 點的呼叫會被算進新的一天，實際上卻還在用前一天的額度。
