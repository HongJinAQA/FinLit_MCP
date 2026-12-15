"""規則版本 1 的舊存檔測試資料（docs/spec/architecture_client.md 第 4.1 節）：產生、載入與固定的玩家。

tests/fixtures/life_v1_runs.json 由**改版前**的引擎（commit 44e8e8d）執行 `python -m tests.life_v1_helpers --generate` 產生：
一個過完 365 天的存檔、一個停在半路的存檔，以及舊引擎用同一位玩家把它跑完的結果。之後不得重新產生，
否則就測不出版本 1 的行為有沒有改變。每日的完整內容（含流水帳）只存雜湊；存檔的紀錄省略流水帳文字。
"""

import hashlib
import json
import sys
import tempfile
from pathlib import Path

from shared import db
from shared.life import daily_service as daily
from shared.life import service as life
from shared.life.days import FREE_OPTION, ChoiceInput, DayAction, DayLog, DayState
from shared.life.models import OrderInput
from shared.plan.models import Allocation

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "life_v1_runs.json"
FINISHED_PID, HALF_PID = "v1-finished-xiaochen", "v1-half-amei"
HALF_DAY = 170


def _actions(day: int, view: daily.TodayView) -> list[DayAction]:
    """固定天數做的調整（下單、預約、存提、還款、改分配、三餐、付款帳戶與定期定額）。"""
    rows = {r.alias: r for r in view.market}
    shares = max(1, min(20, int(max(view.cash, 0) * 0.05 // rows["ETF A"].close)))
    table: dict[int, list[DayAction]] = {
        5: [DayAction(kind="trade", order=OrderInput(code=rows["ETF A"].code, side="buy", shares=shares))],
        12: [DayAction(kind="save", amount=800)],
        23: [DayAction(kind="trade", order=OrderInput(code=rows["股票 D"].code, side="buy", shares=10))],
        40: [DayAction(kind="set_meals", meals={"breakfast": "store"}, keep_meals=True)],
        66: [DayAction(kind="withdraw", amount=300), DayAction(kind="set_dca", dca_code=rows["ETF B"].code)],
        101: [DayAction(kind="set_allocation", allocation=Allocation(emergency=500, goal=500))],
        130: [DayAction(kind="set_pay_from", pay_from="goal")],
        160: [DayAction(kind="set_pay_from", pay_from="cash")],
        210: [DayAction(kind="trade", order=OrderInput(code=rows["ETF A"].code, side="sell", shares=1))],
        250: [DayAction(kind="set_allocation", allocation=Allocation(emergency=1000, goal=500, invest=1000))],
        300: [DayAction(kind="repay", debt_name="卡債", amount=1500)],
    }
    return table.get(day, [])


def step(pid: str) -> bool:
    """固定的玩家走一步（選擇，或調整後前進一天）；過完一年時回傳 False。"""
    view = daily.today(pid)
    state = view.state
    if state.pending is not None:
        options = [o["id"] for o in state.pending.options if o["id"] != FREE_OPTION]
        if state.day % 13 == 5:
            choice = ChoiceInput(option_id=FREE_OPTION, free_text="自己的做法", free_kind="expense", free_amount=150)
        else:
            choice = ChoiceInput(option_id=options[(state.day * 7) % len(options)],
                                 pay_from="goal" if state.day % 11 == 3 else None)
        daily.choose(pid, state.day, view.version, choice)
        return True
    if view.log is not None and not [i for i in view.log.inputs if i.kind == "action"]:
        for action in _actions(state.day, view):
            try:
                daily.act(pid, state.day, daily.today(pid).version, action)
            except life.LifeError:
                pass                                  # 舊引擎當時也拒絕（例如現金不足）
    return daily.next_day(pid, state.day, f"v1-{state.day}") is not None


def day_digest(states: list[DayState], logs: list[DayLog]) -> str:
    """每天的帳面、統計與流水帳的雜湊；只取版本 1 就有的欄位，之後新增欄位不影響。"""
    rows = []
    for state, log in zip(states, logs, strict=True):
        lf = state.life
        rows.append([
            state.day, lf.cash, lf.goal, lf.living_delta, lf.insured, lf.cum_interest, lf.cum_dividends, lf.realized_pl,
            [[d.name, d.balance, d.min_payment] for d in lf.debts], [[h.code, h.shares, h.cost_total] for h in lf.holdings],
            state.invoices, state.goods_next_day, state.last_event, [[f.day, f.event] for f in state.followups],
            state.stats.meals_cost, state.stats.choices, sorted(state.stats.events.items()),
            log.headline, log.spending, log.income, [[ln.text, ln.amount, ln.kind] for ln in log.lines],
            None if log.event is None else [log.event.id, log.event.option_id, log.event.cash],
            [a.text for a in log.actions]])
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()


def same_fields(old: object, new: object) -> bool:
    """old 的每個欄位在 new 都有相同的值（new 可以多出新增的欄位）。"""
    if isinstance(old, dict) and isinstance(new, dict):
        return all(k in new and same_fields(v, new[k]) for k, v in old.items())
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(same_fields(a, b) for a, b in zip(old, new))
    return old == new


def end_of(pid: str) -> dict:
    """過完一年後的完整結果：最後狀態、12 筆月結、年終盤點與每天的雜湊。"""
    rows = db.list_life_days(pid)
    states = [DayState(**r["state"]) for r in rows[1:]]
    return {"state": rows[-1]["state"], "months": db.list_life_months(pid), "review": db.get_life_review(pid)["review"],
            "digest": day_digest(states, [DayLog(**r["log"]) for r in rows[1:]])}


def _export(pid: str) -> dict:
    """存檔：計畫、起始帳面、第 0 天與最後一天的狀態、每天的紀錄（省略流水帳文字；最後一天完整）與月結。"""
    run = db.get_life_run(pid)
    rows = db.list_life_days(pid)
    logs = [DayLog(**r["log"]).model_dump(exclude_defaults=True, exclude={"lines", "headline", "meals"}) for r in rows[1:]]
    logs[-1] = rows[-1]["log"]
    months = [{k: m[k] for k in ("month", "idem_key", "decisions", "card", "state", "log")} for m in db.list_life_months(pid)]
    return {"pid": pid, "plan": run["plan"], "start": run["start"], "day0": rows[0]["state"], "logs": logs,
            "last": rows[-1]["state"], "months": months}


def load_run(saved: dict) -> str:
    """把存檔寫進（暫存的）資料庫，內容和舊版程式寫入的相同；中間各天的狀態用第 0 天代替。"""
    from shared.plan import service as plan_service

    pid = saved["pid"]
    plan_service.create_profile("persona", saved["plan"]["profile"]["persona_id"], pid)
    db.create_life_run(pid, saved["plan"], saved["start"])
    db.insert_life_day(pid, 0, f"start-{pid}", saved["day0"], {})
    for log in saved["logs"]:
        last = log is saved["logs"][-1]
        db.insert_life_day(pid, log["day"], f"v1-{log['day'] - 1}", saved["last"] if last else saved["day0"], log)
    for m in saved["months"]:
        db.insert_life_month(pid, m["month"], m["idem_key"], m["decisions"], m["card"], m["state"], m["log"])
    return pid


def generate() -> None:
    """以目前的引擎產生測試資料（只能在改版前的程式執行）。"""
    import os

    from shared.config import load_config
    from shared.plan import service as plan_service
    from tests.fakes import write_config
    from tests.plan_helpers import ready_for_life

    with tempfile.TemporaryDirectory() as folder:
        path = write_config(Path(folder) / "config.yaml", {"paths": {"db": str(Path(folder) / "v1.db")}})
        os.environ |= {"CF_ACCOUNT_ID": "x", "CF_API_TOKEN": "x", "FINLIT_CONFIG_PATH": str(path)}
        load_config.cache_clear()
        out = {}
        for key, pid, persona in (("finished", FINISHED_PID, "plan_xiaochen"), ("half", HALF_PID, "plan_amei")):
            plan_service.new_profile_id = lambda pid=pid: pid  # type: ignore[assignment]
            ready_for_life(persona)
            daily.start_daily(pid, daily.life.load_market().code_of("ETF A"))
            while True:
                view = daily.today(pid)
                if key == "half" and view.state.day >= HALF_DAY and view.state.pending is not None:
                    break                              # 停在有待選擇事件的日子
                if not step(pid):
                    break
            out[key] = _export(pid)
            while step(pid):
                pass
            out[key]["end"] = end_of(pid)
    FIXTURE.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__" and "--generate" in sys.argv:
    generate()
