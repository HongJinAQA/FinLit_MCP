"""產生客戶模式第 3 步的固定報告（開發用；docs/spec/architecture_client.md 第 1.5 節，決策 D-169）。

每位客戶請財務分析員寫一次報告，經 report_writer 的程式檢查通過後存成 exercises/plan/reports/<persona_id>.json，
檔案內附產生時的指標；規則或客戶資料改了，app 會發現指標不同而改用範本報告，這時重跑本腳本即可。
輸入的排序與判斷給空值，所以報告不依賴玩家的選擇。產生後請人工看過再 commit。

執行方式（專案根目錄）：
  .venv\\Scripts\\python.exe scripts/build_client_reports.py                 # 全部客戶，用 AI 產生
  .venv\\Scripts\\python.exe scripts/build_client_reports.py plan_amei       # 只產生一位
  .venv\\Scripts\\python.exe scripts/build_client_reports.py --template      # 不用 AI，用程式的範本報告

只在開發時手動執行；app 與測試都不會呼叫它。
"""

import argparse
import json
import sys
from pathlib import Path

# 直接以 python scripts/build_client_reports.py 執行時，讓 shared、system2 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.config import PROJECT_ROOT, load_config  # noqa: E402
from shared.plan import report, service  # noqa: E402
from shared.plan.personas import list_personas  # noqa: E402


def build_one(persona_id: str, use_ai: bool) -> tuple[dict | None, list[str]]:
    """產生一位客戶的固定報告內容；AI 沒有通過檢查時回傳（None, 原因）。"""
    from shared.plan.personas import load_persona

    persona = load_persona(persona_id)
    profile = persona.to_profile(f"build_{persona_id}")
    rules = service.rules()
    if not use_ai:
        return report.build_fixed_report(profile, rules, report.template_report(profile, rules)), []
    from shared.llm_client import chat_with_tools
    from system2.agents import report_writer

    prompt = (PROJECT_ROOT / load_config().plan.client_prompts.report).read_text(encoding="utf-8")
    data, failed, _usage = report_writer.write(report.client_report_input(profile, rules), chat_with_tools, prompt)
    if data is None:
        return None, failed
    return report.build_fixed_report(profile, rules, data), []


def main() -> int:
    """依參數產生固定報告並寫入檔案；任何一位失敗時回傳 1。"""
    parser = argparse.ArgumentParser(description="產生客戶模式第 3 步的固定報告")
    parser.add_argument("persona_ids", nargs="*", help="客戶 id（例如 plan_amei）；不給時全部產生")
    parser.add_argument("--template", action="store_true", help="不用 AI，改用程式的範本報告")
    args = parser.parse_args()
    ids = args.persona_ids or [p.id for p in list_personas() if p.client is not None]
    code = 0
    for pid in ids:
        data, failed = build_one(pid, use_ai=not args.template)
        if data is None:
            print(f"{pid}：沒有通過檢查，沒有寫入（{'；'.join(failed)}）")
            code = 1
            continue
        path = report.fixed_report_path(pid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"{pid}：已寫入 {path.relative_to(PROJECT_ROOT)}（{data['generated_by']}，規則 {data['rule_version']}）")
    return code


if __name__ == "__main__":
    sys.exit(main())
