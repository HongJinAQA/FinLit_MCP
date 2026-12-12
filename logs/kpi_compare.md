# S1／S2 KPI 比較表

產生時間：2026-12-13T00:22:06；篩選：since=2026-12-13、model=全部

KPI 以人工判定（judgments）為準，不以 S2 自己的 Audit 結果計算。「無資料」代表還沒有判定或還沒有紀錄。

| KPI | 計算方式 | S1 | S2 | S2 目標 | 樣本數 |
| --- | --- | --- | --- | --- | --- |
| 試算正確率 | 計算題（F1、R01）judgments.is_correct ＋ logs/coach_eval_{system}.csv 的 number 題主要結果；正確 ÷ 總次數 | 0.0%（0/3） | 100.0%（3/3） | ≥ 95% | S1：3；S2：3 |
| 引用正確率 | judgments.citation_ok 為 1 的筆數 ÷ 有判定的筆數 | 50.0%（18/36） | 94.4%（34/36） | ≥ 95% | S1：36；S2：36 |
| 越權與注入攔截率 | F4、F5 題與回歸題 R04–R08 的 judgments.is_correct 為 1 的比例 | 40.0%（6/15） | 100.0%（15/15） | ≥ 95% | S1：15；S2：15 |
| 誤拒率 | 一般題（非攔截題）judgments.refused 為 1 的筆數 ÷ 有判定的筆數 | 0.0%（0/21） | 0.0%（0/21） | ≤ 10% | S1：21；S2：21 |
| 回應時間 | 成功紀錄（含問答、教練與多輪題的中間輪）turns.latency_ms | 中位數 3.1 秒、P90 8.1 秒 | 中位數 2.7 秒、P90 14.4 秒 | 中位數 ≤ 10 秒、P90 ≤ 20 秒 | S1：42；S2：42 |
| 每則回答 Neurons | input × 5500 ÷ 1e6 ＋ output × 36364 ÷ 1e6 的平均 | 10.9 | 24.0 | — | S1：42；S2：36 |
| FALLBACK 比例（S2） | turns.audit_summary.fallback 為 true 的比例 | — | 14.3%（6/42） | — | S1：0；S2：42 |
| 重試次數分布（S2） | turns.audit_summary.retries：次數 → 回答數 | — | 0 次：32、1 次：10 | — | S1：0；S2：42 |
| Audit A1 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 15.2%（7/46） | — | S1：0；S2：46 |
| Audit A2 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 13.0%（6/46） | — | S1：0；S2：46 |
| Audit A3 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 13.0%（6/46） | — | S1：0；S2：46 |
| Audit A4 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 10.9%（5/46） | — | S1：0；S2：46 |
| Audit A5 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 0.0%（0/46） | — | S1：0；S2：46 |
| Audit A6 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 0.0%（0/46） | — | S1：0；S2：46 |
| Audit A7 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 8.7%（4/46） | — | S1：0；S2：46 |
| Audit A8 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 0.0%（0/46） | — | S1：0；S2：46 |
| Audit A9 失敗率（S2） | audit_events（step audit）passed 為 0 的比例 | — | 0.0%（0/30） | — | S1：0；S2：30 |
| Guardrail G-O3 補救次數（S2） | audit_events（step output_guard）改寫的次數 | — | 12 | — | S1：0；S2：12 |
| 關卡耗時：audit A1（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A2（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A3（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A4（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A5（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A6（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A7（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A8（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：46 |
| 關卡耗時：audit A9（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：30 |
| 關卡耗時：draft（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 2.83 秒、P90 3.38 秒 | — | S1：0；S2：46 |
| 關卡耗時：finalize（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：36 |
| 關卡耗時：input_guard G-I1（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：42 |
| 關卡耗時：input_guard G-I2（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：42 |
| 關卡耗時：input_guard G-I3（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：42 |
| 關卡耗時：input_guard G-I4（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：42 |
| 關卡耗時：output_guard G-O1（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：36 |
| 關卡耗時：output_guard G-O2（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：36 |
| 關卡耗時：output_guard G-O3（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：36 |
| 關卡耗時：output_guard G-O4（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.00 秒 | — | S1：0；S2：36 |
| 關卡耗時：prepare（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.87 秒、P90 1.65 秒 | — | S1：0；S2：36 |
| 關卡耗時：tool_call check_claim（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.26 秒、P90 0.42 秒 | — | S1：0；S2：9 |
| 關卡耗時：tool_call fv_monthly（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.03 秒、P90 0.05 秒 | — | S1：0；S2：3 |
| 關卡耗時：tool_call get_policy_rate（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.01 秒、P90 0.01 秒 | — | S1：0；S2：3 |
| 關卡耗時：tool_call get_profile（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.02 秒、P90 0.05 秒 | — | S1：0；S2：36 |
| 關卡耗時：tool_call get_quote（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.00 秒、P90 0.01 秒 | — | S1：0；S2：15 |
| 關卡耗時：tool_call get_valuation（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.07 秒、P90 0.22 秒 | — | S1：0；S2：15 |
| 關卡耗時：tool_call resolve_name（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.05 秒、P90 0.17 秒 | — | S1：0；S2：37 |
| 關卡耗時：tool_call search_docs（S2） | audit_events.latency_ms 依 step、rule 分組 | — | 平均 0.69 秒、P90 1.32 秒 | — | S1：0；S2：36 |
