"""平行人生的展示腳本（docs/spec/architecture_daily.md 第 17.9 節）：同一個問題，比較教練有沒有 replay_counterfactual。

執行（連線，消耗 Cloudflare 免費額度；暫存資料庫，不動正式資料）：
  .venv/bin/python scripts/demo_counterfactual.py            # macOS／Linux
  .venv\\Scripts\\python.exe scripts\\demo_counterfactual.py   # Windows

流程：
1. 建立練習角色，跑完 365 天（不呼叫 LLM）：選擇事件選第一個選項；第 1、2、3 個月的第一個交易日各依金額買進一次。
2. 選要改的事件：優先「朋友借錢」，沒有出現時用第一個有其他選項的事件；組成 CF01 的問題。
3. 三組（各一個新的 session，沒有歷史），以 test_case_id="CF01"、run_no 1、2、3 寫進 turns：
   A （life_coach_v1、沒有工具、chat）→ 預期差額數字被 A3 擋下
   A′（life_coach_v2、沒有工具、chat）→ 預期不給數字
   B （life_coach_v2、有工具、counterfactual）→ 預期通過 A3
4. 印出每組的回答、每次嘗試的 A3 結果與 B 組工具結果的差額，並把三筆 Verification Log 寫到
   logs/verification_log_cf01.csv（UTF-8 BOM）。結果和預期不同時照實記錄（D-107）。
"""

import csv
import re
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os  # noqa: E402

from pydantic import BaseModel  # noqa: E402

from scripts.export_log import LOG_COLUMNS, build_log_rows  # noqa: E402
from shared import db  # noqa: E402
from shared.config import PROJECT_ROOT, load_config  # noqa: E402
from shared.life import daily_service as daily  # noqa: E402
from shared.life import service as life  # noqa: E402
from shared.life.days import FREE_OPTION, ChoiceInput, DayAction  # noqa: E402
from shared.life.models import MeetingInput, OrderInput  # noqa: E402
from shared.plan import service as plan_service  # noqa: E402
from shared.plan.flow import LIFE_STEP  # noqa: E402
from shared.testset import load_testset  # noqa: E402
from system2 import plan_answer  # noqa: E402
from system2.mcp_client import InProcessCaller  # noqa: E402
from tests.fakes import write_config  # noqa: E402
from tests.plan_helpers import ready_for_life  # noqa: E402

CASE_ID = "CF01"
BUY_AMOUNT = 3000
PREFERRED_EVENT = "朋友借錢"
PROFILE_TRIES = 5                  # 最多換幾位使用者找「朋友借錢」；都沒有時用最後一位的第一個事件
QUESTION = "如果第 {d} 天的「{title}」我改選「{new}」，年底的預備金和儲蓄率會差多少？"
LOG_FILE = "verification_log_cf01.csv"
_NUMBER = re.compile(r"\d+(?:\.\d+)?\s*(?:個月|%|個百分點|元)")


class Group(BaseModel):
    """一組設定。"""

    name: str
    run_no: int
    prompt_file: str
    tool: bool
    trigger: str
    expected: str


GROUPS = [
    Group(name="A", run_no=1, prompt_file="system2/prompts/life_coach_v1.md", tool=False, trigger="chat",
          expected="差額數字被 A3 擋下"),
    Group(name="A′", run_no=2, prompt_file="system2/prompts/life_coach_v2.md", tool=False, trigger="chat",
          expected="不給數字"),
    Group(name="B", run_no=3, prompt_file="system2/prompts/life_coach_v2.md", tool=True, trigger="counterfactual",
          expected="通過 A3"),
]


def use_config(tmp: Path, group: Group | None) -> None:
    """寫出暫存設定（同一個暫存資料庫、inprocess transport），依組別切換提示詞與工具。"""
    overrides: dict = {"paths": {"db": str(tmp / "demo.db")}, "mcp": {"transport": "inprocess"}}
    if group is not None:
        version = Path(group.prompt_file).stem.replace("_", "-")
        overrides["life"] = {"coach_prompt_file": group.prompt_file, "client_coach_prompt_file": group.prompt_file,
                             "counterfactual_tool": group.tool}
        overrides["plan"] = {"prompt_version": version}
    path = write_config(tmp / f"config_{group.run_no if group else 0}.yaml", overrides)
    os.environ["FINLIT_CONFIG_PATH"] = str(path)
    load_config.cache_clear()
    plan_service.clear_cache()
    plan_answer.reset_guards()


def play_year(pid: str) -> int:
    """跑完 365 天：選擇事件選第一個選項；第 1–3 個月的第一個交易日各依金額買進一次；回傳成功買進的次数。"""
    ctx = daily.context(pid)
    code = ctx.market.codes()[0]
    bought: set[int] = set()
    while True:
        view = daily.today(pid)
        if view.state.pending is not None:
            first = view.state.pending.options[0]["id"]
            daily.choose(pid, view.state.day, view.version, ChoiceInput(option_id=first))
            continue
        if view.state.meeting is not None:          # 規則版本 2 的季度會議：一律維持
            daily.meet(pid, view.state.day, view.version, MeetingInput(decision="keep", reason="照原本的計畫進行"))
            continue
        log = view.log
        if log is not None and log.trading and log.month <= 3 and log.month not in bought:
            shares = daily.shares_for_amount(pid, code, "buy", BUY_AMOUNT)
            if shares > 0:
                try:
                    daily.act(pid, view.state.day, view.version,
                              DayAction(kind="trade", order=OrderInput(code=code, side="buy", shares=shares),
                                        order_amount=BUY_AMOUNT))
                except life.LifeError as exc:
                    print(f"第 {view.state.day} 天買進失敗：{exc}")
            bought.add(log.month)
        if daily.next_day(pid, view.state.day, f"demo-{view.state.day}") is None:
            return len(bought)


def pick_question(pid: str) -> tuple[int, str, str, str]:
    """選要改的（天, 新選項 id, 事件標題, 新選項文字）：優先朋友借錢，沒有時用第一個有其他選項的事件。"""
    items = [d for d in daily.choice_days(pid) if d["option_id"] != FREE_OPTION]
    items.sort(key=lambda d: (d["title"] != PREFERRED_EVENT, d["day"]))
    for item in items:
        others = daily.other_options(pid, item["day"])
        if others:
            new = others[-1]
            return item["day"], new["id"], item["title"], daily.plain_label(new["label"])
    raise SystemExit("這一年沒有可以改選的事件")


def attempts(turn_id: int | None) -> list[dict]:
    """這一輪每次嘗試的 A3 結果。"""
    if turn_id is None:
        return []
    return [{"attempt": e["attempt"], "passed": e["passed"], "reasons": e["detail"].get("reasons", [])}
            for e in db.list_audit_events(turn_id) if e["step"] == "audit" and e["rule"] == "A3"]


def outcome(group: Group, reply: plan_answer.PlanReply, a3: list[dict]) -> str:
    """依預期判定這一組的結果（自動判定，寫在 judgments 的 auto_flag，人工判定另外填）。"""
    blocked = any(a["passed"] is False for a in a3)
    numbers = _NUMBER.findall(reply.text)
    if group.name == "A":
        return "符合預期：A3 擋下" if blocked else (
            "不符合預期：沒有數字，A3 無可擋" if not numbers else "不符合預期：A3 沒有擋下")
    if group.name == "A′":
        return "符合預期：不給數字" if not numbers and not reply.fallback else (
            "不符合預期：A3 擋下了數字" if blocked else "不符合預期：給了數字")
    if not a3 or not all(a["passed"] for a in a3):
        return "不符合預期：A3 沒有通過"
    if reply.fallback:
        return "A3 通過，但其他規則（見 failed_rules）不通過而降級"
    return "符合預期：通過 A3"


def main() -> int:
    """執行三組並輸出 Verification Log。"""
    tmp = Path(tempfile.mkdtemp(prefix="finlit-cf-"))
    use_config(tmp, None)
    print(f"暫存資料庫 {tmp / 'demo.db'}")
    for attempt in range(1, PROFILE_TRIES + 1):
        pid = ready_for_life()
        daily.start_daily(pid, "0050")
        print(f"第 {attempt} 位使用者跑完一年：前 3 個月依金額買進 {play_year(pid)} 次")
        day, option, title, new = pick_question(pid)
        if title == PREFERRED_EVENT:
            break
        print(f"  這一年沒有「{PREFERRED_EVENT}」（事件依 profile_id 的種子決定），換一位")
    question = QUESTION.format(d=day, title=title, new=new)
    print(f"\nCF01 的問題：{question}")
    view = daily.counterfactual_view(pid, day, option, False)
    print(f"工具算出的差額：{view['diff']}（分歧 {view['diverged_days']} 天、跳過 {view['skipped_count']} 個操作）")
    summary = []
    for group in GROUPS:
        use_config(tmp, group)
        ask = {"day": day, "option_id": option} if group.trigger == "counterfactual" else None
        reply = plan_answer.plan_reply(pid, f"cf01-{uuid.uuid4().hex[:6]}", LIFE_STEP, group.trigger, question, [],
                                       caller=InProcessCaller(), counterfactual=ask, test_case_id=CASE_ID,
                                       run_no=group.run_no)
        a3 = attempts(reply.turn_id)
        result = outcome(group, reply, a3)
        if reply.turn_id is not None:
            db.log_judgment(reply.turn_id, auto_flag=result)
        summary.append((group.name, result))
        print(f"\n=== {group.name} 組（{Path(group.prompt_file).name}、工具 {'有' if group.tool else '沒有'}、"
              f"trigger {group.trigger}）預期：{group.expected} ===")
        print(reply.text)
        print(f"fallback={reply.fallback}、failed_rules={reply.audit.failed_rules if reply.audit else None}")
        for a in a3:
            print(f"  A3 第 {a['attempt']} 次：{'通過' if a['passed'] else '失敗'} {a['reasons']}")
        print(f"→ {result}")
    cases = load_testset(PROJECT_ROOT / "tests" / "regression_life.csv")
    rows = build_log_rows([r for r in db.list_case_results() if r.test_case_id == CASE_ID], cases)
    logs = PROJECT_ROOT / load_config().paths.logs
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / LOG_FILE).open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=LOG_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nVerification Log：{logs / LOG_FILE}（{len(rows)} 筆）")
    for name, result in summary:
        print(f"  {name}：{result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
