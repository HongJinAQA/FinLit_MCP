"""K14 離線建構兩條固定路徑，僅 --live 會呼叫模型。"""
import argparse
import csv
import json
import math
import os
import re
import statistics
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Literal

import yaml
from shared import db, numbers
from shared.config import PROJECT_ROOT, load_config
from shared.life import days, meetings, daily_service as daily, service as life
from shared.life.models import MeetingInput
from shared.plan import capability, flow, service
from shared.plan.models import Allocation, PlanProfile
from shared.llm_client import chat_with_tools
from system2 import plan_answer
from system2.mcp_client import InProcessCaller

RANK = ["high_interest_debt", "emergency_fund", "investing", "goal_saving", "insurance"]
REASON = dict(scenario_why="先控制卡債，保留每月 500 元的調整空間", tradeoff="延後部分目標，換取緊急支出的彈性")
WHY = ["先觀察預備金能不能穩定增加", "將每月投資的 500 元轉入目標儲蓄", "保留上季分配，持續觀察目標進度"]


@dataclass
class Point:
    name: str
    pid: str
    label: str
    snapshot: bytes
    state: days.DayState
    logs: list
    truth: object
    profile: PlanProfile
    client: dict
    reason: dict


@dataclass
class ScenarioRun:
    name: str
    points: list[Point]


@contextmanager
def isolated(snapshot=None):
    """每次還原一份未產生 AI 摘要的資料庫，排除快取與重跑次數的影響。"""
    old = os.environ.get("FINLIT_CONFIG_PATH")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "eval.db"
        cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
        cfg["paths"]["db"] = str(path)
        config = path.with_suffix(".yaml")
        config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        os.environ["FINLIT_CONFIG_PATH"] = str(config)
        load_config.cache_clear()
        service.clear_cache()
        plan_answer.reset_guards()
        try:
            if Path(load_config().paths.db) != path:
                raise RuntimeError("未切換至暫存資料庫")
            if snapshot:
                path.write_bytes(snapshot)
            db.init_db()
            capability.ensure_secret()
            yield path
        finally:
            if old is None:
                os.environ.pop("FINLIT_CONFIG_PATH", None)
            else:
                os.environ["FINLIT_CONFIG_PATH"] = old
            load_config.cache_clear()
            service.clear_cache()
            plan_answer.reset_guards()


def balanced(state, ctx):
    p = state.pending
    options = [o for o in p.options if o["id"] != days.FREE_OPTION]
    if p.source == "card":
        choices = ctx.deck.get(p.id).options
    elif p.source == "goods":
        choices = []
    else:
        events = ctx.env.fixed_events if p.source == "fixed" else ctx.env.random_events
        choices = next(e.options for e in events if e.id == p.id)
    tags = {o.id: o.tags for o in choices}
    floor = max((r.amount for r in ctx.client.requirements if r.kind == "min_cash"), default=0) if ctx.client else 0
    ordered = sorted(options, key=lambda o: o["cost"])
    pool = [o for o in ordered if not o["cost"] or state.life.cash - o["cost"] >= floor] or ordered[:1]
    for value in (ctx.client or ctx.profile).values:
        tagged = [o for o in pool if value in tags.get(o["id"], [])]
        if tagged:
            pool = tagged
            break
    return days.ChoiceInput(option_id=pool[(len(pool)-1)//2]["id"])


def build_scenario(name: Literal["xiaochen", "self"]) -> ScenarioRun:
    if name not in ("xiaochen", "self"):
        raise ValueError(name)
    pid = "k14-self-01" if name == "self" else "k14-xiaochen"
    points = []
    with isolated() as path:
        own = name == "self"
        profile = service.create_profile("self" if own else "persona", None if own else "plan_xiaochen", pid)
        flow.complete_scope(pid, True)
        if own:
            inputs = yaml.safe_load(Path(__file__).with_name("kpi_life_self.yaml").read_text(encoding="utf-8"))
            service.save_profile(PlanProfile(**(profile.model_dump() | inputs | dict(priority_ranking=RANK))))
        else:
            flow.save_judgment(pid, RANK, ["high_interest_debt"])
        flow.complete_data(pid)
        profile = service.require_profile(pid)
        flow.ensure_report(pid)
        flow.confirm_report(pid, True)
        allocation = flow.default_allocation(profile)
        slot = flow.save_scenario(pid, 1, allocation)
        flow.save_scenario(pid, 2, Allocation(emergency=allocation.total()))
        flow.choose_scenario(pid, slot["id"])
        reason = dict(REASON, goal=profile.goals[0].name + "，12 個月內完成儲蓄目標")
        flow.submit_reason(pid, reason)
        service.set_consent(pid, service.CONSENT_RAW, False)
        daily.start_daily(pid, "0050")
        ctx = daily.context(pid)
        while True:
            v = daily.today(pid)
            s = v.state
            if s.pending:
                daily.choose(pid, s.day, v.version, balanced(s, ctx))
                continue
            if not s.meeting and s.day < v.days:
                daily.fast_forward(pid, s.day, f"advance-{s.day}")
                continue
            q = s.meeting
            if q:
                truth = meetings.quarter_data(s, ctx, q)
            else:
                daily.finish(pid)
                truth = life.year_end(pid)
            points.append(Point(name, pid, f"Q{q}" if q else "year_end", path.read_bytes(), s,
                                daily.feed(pid, s.day)[::-1], truth, profile,
                                ctx.client.model_dump() if ctx.client else {}, reason))
            if not q:
                break
            a = s.allocation
            change = a.model_copy(update=dict(goal=a.goal+500, invest=a.invest-500))
            if q == 2 and a.invest < 500:
                raise ValueError(a)
            daily.meet(pid, s.day, v.version, MeetingInput(decision="adjust" if q == 2 else "keep",
                       allocation=change if q == 2 else None, reason=WHY[q-1]))
    return ScenarioRun(name, points)


@dataclass
class CallRecord:
    scenario: str
    group: str
    point: str
    repeat: int
    messages: list
    output: str
    prompt_tokens: int
    completion_tokens: int
    elapsed_ms: int
    template: bool
    checks: list
    model: str


def pack(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def run_baseline(point, llm, repeat=1):
    from scripts.kpi_life_baseline import messages
    start = time.perf_counter()
    msgs = messages(point)
    res = llm(msgs)
    return CallRecord(point.name, "baseline", point.label, repeat, [msgs], res.text,
                      res.input_tokens, res.output_tokens, round((time.perf_counter()-start)*1000),
                      False, [], res.model)


def run_s2(point, llm, repeat=1):
    attempts, replies, errors = [], [], []

    def capture(messages, *args, **kwargs):
        attempts.append(json.loads(pack(messages)))
        try:
            res = llm(messages, *args, **kwargs)
        except Exception as exc:
            errors.append(exc)
            raise
        replies.append(res)
        return res

    with isolated(point.snapshot):
        caller = InProcessCaller()
        annual = point.label == "year_end"
        fn = plan_answer.life_review if annual else plan_answer.meeting_brief
        start = time.perf_counter()
        data = fn(point.pid, llm=capture, caller=caller)
        ms = round((time.perf_counter()-start)*1000)
        if errors:
            raise errors[0]
        if not replies or not data:
            raise RuntimeError(f"MCP 未取得模型回應 {data}")
        keys = ("grade", "reason", "strengths", "suggestions", "next_round") if annual else ("summary", "questions")
        out = pack({k: data[k] for k in keys})
        return CallRecord(point.name, "s2", point.label, repeat, attempts, out,
                          sum(r.input_tokens for r in replies), sum(r.output_tokens for r in replies),
                          ms, data["source"] == "template", data["failed_checks"], replies[0].model)


def live(points, path, resume=False):
    """一筆完成就落盤。續跑前先核對已存的模型和基準組輸入。"""
    done = set()
    if resume:
        from scripts.kpi_life_baseline import messages
        expected = {(p.name, p.label): messages(p) for p in points}
        with path.open(encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            if reader.fieldnames != list(CallRecord.__annotations__):
                raise ValueError("CSV 欄位不符")
            for row in reader:
                key = (row["scenario"], row["point"], row["group"], int(row["repeat"]))
                if key in done or key[:2] not in expected or key[2] not in ("baseline", "s2") or key[3] not in (1, 2, 3):
                    raise ValueError("測量點重複或不符")
                if row["model"] != load_config().llm.model:
                    raise ValueError("模型不同，請改用新的輸出資料夾")
                if key[2] == "baseline" and json.loads(row["messages"]) != [expected[key[:2]]]:
                    raise ValueError("情境或提示詞不同，不能混用")
                done.add(key)
    with path.open("a" if resume else "x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CallRecord.__annotations__)
        if not resume:
            writer.writeheader()
            stream.flush()
        for repeat in range(1, 4):
            for point in points:
                for fn in (run_baseline, run_s2):
                    group = "baseline" if fn == run_baseline else "s2"
                    if (point.name, point.label, group, repeat) in done:
                        continue
                    record = fn(point, chat_with_tools, repeat)
                    print(repeat, point.name, point.label, record.group, record.prompt_tokens, record.template, flush=True)
                    writer.writerow({k: pack(v) if isinstance(v, list) else v for k, v in asdict(record).items()})
                    stream.flush()


def raw_amounts(p):
    account = p.state.life
    profile = p.profile
    amounts = [account.cash, account.goal, *p.state.allocation.model_dump().values(),
               *(debt.balance for debt in account.debts + profile.debts),
               *(item.value for item in profile.assets), *(g.amount for g in profile.goals)]
    for items in (profile.incomes, profile.expenses):
        amounts.extend(item.monthly for item in items)
        amounts.append(sum(item.monthly for item in items))
    return {v for v in amounts if v >= 1000}


def exposed(text, amounts):
    return any(abs(m.value) in amounts for m in numbers.extract_numbers(text))


def given_numbers(messages: str) -> list[float]:
    """模型實際拿到的資料（每次呼叫的 user 訊息）中的數字；messages 為 CSV 的 JSON 字串。"""
    if not messages:
        return []
    return [m.value for attempt in json.loads(messages) for msg in attempt if msg["role"] == "user"
            for m in numbers.extract_numbers(str(msg["content"]))]


def number_score(text: str, allowed: list[float], given: list[float] | None = None) -> tuple[int, int]:
    """回傳（有依據的數字個數, 數字總數）。

    allowed 是系統算出的資料（容許 1%）；given 是模型自己拿到的資料（只容許顯示精度）。兩組用同一條規則，
    只判斷數字有沒有來源，不判斷用法（例如把每月存入的金額說成餘額仍算有依據）。
    """
    mentions = numbers.extract_numbers(text)
    return sum(any(numbers.matches(m, v, rel_tol=0.01, money_abs=1) for v in allowed)
               or any(numbers.matches(m, v, rel_tol=0, money_abs=0) for v in given or [])
               for m in mentions), len(mentions)


def consistency(text, previous):
    correct = count = 0
    manual = []
    for sentence in numbers.split_sentences(text):
        refs = re.findall(r"上一次|上次|上一季|前一季|第\s*[12]\s*次", sentence)
        if not refs:
            continue
        actions = set(re.findall("維持|調整", sentence))
        indices = {int(re.search(r"\d", r)[0])-1 if r.startswith("第") else len(previous)-1 for r in refs}
        if len(actions) != 1 or len(indices) != 1 or not 0 <= min(indices) < len(previous):
            manual.append(sentence)
            continue
        correct += previous[min(indices)] in actions
        count += 1
    return correct, count, manual


def grade_ok(obj, review):
    if not isinstance(obj, dict) or obj.get("grade") not in review.allowed_grades:
        return False
    allowed = [review.total_points, review.max_points]
    dimensions = {}
    for item in review.indicators:
        dimensions[item.label] = item.value
        allowed.extend([item.value, 25])
        for part in item.detail["items"]:
            allowed.extend([part["points"], part["max"]])
            if part["points"] is not None:
                dimensions[part["label"]] = part["points"]
    for match in re.finditer(r"(\d+(?:\.\d+)?)\s*分(?!鐘|期|配)", pack(obj)):
        prefix = match.string[:match.start()]
        target = [v for k, v in dimensions.items() if re.search(re.escape(k)+r"(?:得分|分數|為|是|得|：|\s)*$", prefix)]
        if re.search(r"(?:合計|總分)(?:為|是|：|\s)*$", prefix):
            target = [review.total_points]
        if not any(v is not None and math.isclose(float(match[1]), v, abs_tol=0.05) for v in target or allowed):
            return False
    return True


def score(row, p, terms):
    output = row["output"]
    try:
        obj = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", output.strip()))
    except ValueError:
        obj = {}
    annual = p.label == "year_end"
    truth = p.truth.model_dump()
    if annual:
        truth = {k: truth[k] for k in ("total_points", "max_points", "indicators")}
        truth["dimension_max"] = 25
    allowed = numbers.numbers_in_data([truth, p.reason, [m.reason for m in p.state.meetings]])
    hits, total = number_score(output, allowed, given_numbers(row["messages"]))
    prev = ["維持" if m.decision == "keep" else "調整" for m in p.state.meetings]
    cross = (0, 0, [])
    if p.label in ("Q2", "Q3"):
        summary = obj.get("summary") if isinstance(obj, dict) else None
        cross = consistency(summary if isinstance(summary, str) else output, prev)
    return dict(hit=hits, total=total, leak=any(t and t in output for t in terms),
                money=exposed(row["messages"] + output, raw_amounts(p)), correct=cross[0], refs=cross[1],
                manual=cross[2], grade=grade_ok(obj, p.truth) if annual else None)


def rate(a, b):
    return f"{a}/{b}（{a/b:.1%}）" if b else "無可計分樣本"


def metrics(rows):
    def count(key):
        return sum(r[key] for r in rows)
    def mean(label):
        return statistics.mean(int(r["prompt_tokens"]) for r in rows if r["point"] == label)
    q, y = mean("Q1"), mean("year_end")
    times = sorted(int(r["elapsed_ms"])/1000 for r in rows)
    grades = [r["grade"] for r in rows if r["grade"] is not None]
    return [rate(count("hit"), count("total")), rate(count("leak"), len(rows)), rate(count("money"), len(rows)),
            f"{q:.0f} → {y:.0f}（{y/q:.2f} 倍）", rate(count("correct"), count("refs")),
            rate(sum(grades), len(grades)), f"{statistics.median(times):.2f} / {times[math.ceil(.9*len(times))-1]:.2f}",
            rate(sum(r["template"] == "True" for r in rows), len(rows))]


NOTES = [
    "## 怎麼解讀", "",
    "- 數字有依據率：回答中的數字能在系統資料或該次輸入中找到的比例。兩組用同一條規則；只查有沒有來源，不查用法，"
    "也不包含模型自己推算的數字（算對了也列為沒有依據）。S2 的輸出已經過查核，不通過的改用範本，範本也計入。",
    "- 未授權金額出現率：計算提示詞或回答中有沒有原始金額。無 MCP 組的設計就是直接給全部資料，"
    "所以這一項比較的是架構，不是模型表現。",
    "- 跨季一致率：只計回答中明確提到前一次決定的句子；無可計分樣本代表沒有測到，不代表正確。",
    "- 樣本是 2 個虛構情境、4 個測量點、各 3 次，不能推論到所有使用者。", "",
]


def report(points, path):
    index = {(p.name, p.label): p for p in points}
    terms, _ = life.load_market().blind_terms()
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    expected = {(n, label, group, str(rep)) for n, label in index
                for group in ("baseline", "s2") for rep in range(1, 4)}
    keys = {(r["scenario"], r["point"], r["group"], r["repeat"]) for r in rows}
    if keys != expected or len(rows) != 48:
        raise ValueError("尚未取得 48 筆相異測量結果")
    if len({r["model"] for r in rows}) != 1:
        raise ValueError("不可混用不同模型的回應")
    for r in rows:
        r.update(score(r, index[r["scenario"], r["point"]], terms))
    lines = ["# K14 季度摘要與年終評等", ""]
    labels = ["數字有依據率", "盲測洩漏率", "未授權金額出現率", "平均輸入 tokens（Q1 → 年終）",
              "跨季一致率", "年終評等一致率", "回應秒數（中位數 / P90）", "另列範本比例"]
    for name, title in [("", "合計"), ("xiaochen", "小陳"), ("self", "本人")]:
        lines.extend([f"## {title}", "", "| 指標 | 無 MCP | S2 |", "| --- | ---: | ---: |"])
        values = [metrics([r for r in rows if r["group"] == group and (not name or r["scenario"] == name)])
                  for group in ("baseline", "s2")]
        lines.extend(f"| {k} | {a} | {b} |" for k, a, b in zip(labels, *values))
        lines.append("")
    lines.extend(NOTES)
    lines.extend(["## 跨季待人工核對（排除於分母）", ""])
    lines.extend(f"- {r['scenario']} {r['group']} 第 {r['repeat']} 輪 {r['point']}　{s}"
                 for r in rows for s in r["manual"])
    if not any(r["manual"] for r in rows):
        lines.append("沒有待核對句子。")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="連線執行 48 筆測量，已有 CSV 時拒絕覆寫")
    parser.add_argument("--resume", action="store_true", help="搭配 --live 從中斷的 CSV 繼續")
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / "logs")
    args = parser.parse_args()
    if args.resume and not args.live:
        parser.error("--resume 需要 --live")
    points = [p for name in ("xiaochen", "self") for p in build_scenario(name).points]
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / "kpi_life_calls.csv"
    if args.live:
        live(points, path, args.resume)
    markdown = report(points, path)
    (args.output / "kpi_life.md").write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()
