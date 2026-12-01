# project_master 待確認的地方

整理架構書（architecture_s1.md、architecture_s2.md）時，發現 docs/spec/project_master.md 可能需要修改的地方。是否修改由組內決定；改完後刪除對應項目。

| # | 位置 | 問題 | 建議 |
| --- | --- | --- | --- |
| 2 | 3.4 節、7.5 節 | 「保證獲利」「穩賺不賠」等禁用詞，3.4 節說放在輸出 Guardrail 與 A5 的偵測詞，7.5 節的 Audit 表又放在 A6；兩處說法不一致。程式目前兩邊都沒有這些詞，附錄 C 的待實作清單也沒有列 | 決定放在輸出 Guardrail（或 A6）其中一處，並把「加入禁用詞」加進附錄 C |
| 3 | 附錄 C「縮小 A5」 | 「要改的地方」只列 audit.py、lexicon.py、test_audit.py、R12。實際上還有幾處仍是「說明警訊」：G-O2 的補充段落、Context 的 fraud_context 提醒、tutor_v1.md 第 9 條、coach_v1.md 第 8 條（提示詞要使用者提供原文）、離題固定說明中的「投資詐騙的辨識」、classify_scope 的範圍說明 | 補進附錄 C 的同一列 |
| 4 | 7.4 節 | finlit-learner 的工具寫成 `get_profile(user_id)`、`update_profile(user_id, field, value)`；實際上 user_id 是綁定參數，由 Coordinator 注入，LLM 看不到也不能傳 | 改成「user_id 由系統綁定」，參數表拿掉 user_id |
| 5 | 7.5 節 A1 | 寫「每個引用的 chunk_id 都在本輪工具結果中」；實際上模型寫的是工具結果的編號 [n]，A1 檢查編號是否在可引用集合 | 改成「每個引用編號都對應到本輪成功的工具結果」 |
| 6 | 11.2 節 | 「不得刪減」只列 A1、A3、A6、A7；0.5 版的更新紀錄寫「不得刪減項目補上 A8、A5」，與目前的清單不一致 | 確認 A5、A8 是否仍在不得刪減清單 |
| 7 | 7.4 節 finlit-learner | `log_attempt` 與 `completed_exercises` 的寫入權限已實作，但 Coordinator 目前沒有任何地方呼叫，學習紀錄不會產生 | 決定何時寫入（例如練習結束時），或在文件註明目前不使用 |
