"""模擬財務人生的連線測試（@pytest.mark.live：呼叫 Cloudflare，消耗免費額度）。

執行：.venv\\Scripts\\python.exe -m pytest -m live tests/test_life_live.py -s
暫存資料庫；知識庫與金鑰沿用正式設定。驗收（docs/spec/architecture_life.md 第 0.2 節 L5）：
真的模型跑一個月的教練回覆與年終評等，都沒有錯誤、沒有盲測詞。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.config import load_config
from shared.life import service as life
from shared.life.models import CardChoice, MonthDecisions
from shared.plan import service
from system2 import plan_answer
from system2.mcp_client import InProcessCaller
from tests.fakes import write_config
from tests.plan_helpers import ready_for_life

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
def live_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、inprocess transport；模型與金鑰沿用正式設定。"""
    path = write_config(tmp_path / "config.yaml", {"paths": {"db": str(tmp_path / "live.db")},
                                                    "mcp": {"transport": "inprocess"}})
    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(path))
    load_config.cache_clear()
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    load_config.cache_clear()


def _blind_leaks(text: str) -> list[str]:
    """文字中出現的盲測詞。"""
    terms, _ = life.load_market().blind_terms()
    return [t for t in terms if t in text]


def _settle(pid: str, month: int) -> None:
    """月結一個月（決策卡選第一個選項）。"""
    preview = life.preview(pid)
    option = preview.card.options[0]["id"] if preview.card.kind == "decision" else None
    life.advance(pid, month, f"live-{month}",
                 MonthDecisions(card=CardChoice(card_id=preview.card.id, option_id=option)))


def test_live_month_coach_reply() -> None:
    """真的模型：第 3 個月（熱門股卡）的教練回覆通過查核或降級，沒有錯誤、沒有盲測詞。"""
    pid = ready_for_life()
    life.start(pid, "0050")
    for month in (1, 2):
        _settle(pid, month)
    reply = plan_answer.plan_reply(pid, "live", 7, "chat", "同事推薦的那檔股票我要不要跟著買？", [],
                                   caller=InProcessCaller())
    print("\n--- 第 3 個月 ---\n", reply.text, "\n", reply.audit, reply.latency_ms)
    assert reply.error is None and reply.audit is not None
    assert not _blind_leaks(reply.text)


def test_live_year_end_review() -> None:
    """真的模型：完成 12 個月後的年終評等通過程式檢查（或降級成模板），等第在允許範圍內、沒有盲測詞。"""
    pid = ready_for_life()
    life.start(pid, "0050")
    for month in range(1, 13):
        _settle(pid, month)
    review = plan_answer.life_review(pid)
    print("\n--- 年終評等 ---\n", review)
    assert review is not None
    assert review["grade"] in life.year_end(pid).allowed_grades
    text = " ".join([review["reason"], review["next_round"], *[i["text"] for i in review["strengths"]],
                     *[i["text"] for i in review["suggestions"]]])
    assert not _blind_leaks(text)


def test_live_daily_coach_and_year_end() -> None:
    """真的模型（每日人生，docs/spec/architecture_daily.md Y3）：第一個選擇事件的教練回覆、過完 365 天後的年終評等。"""
    from shared.life import daily_service as daily
    from tests.life_v2_helpers import finish_year

    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    daily.fast_forward(pid, 0, "live-ff")
    view = daily.today(pid)
    assert view.state.pending is not None
    reply = plan_answer.plan_reply(pid, "live", 6, "step_feedback",
                                   f"{view.log.date_label}的事件「{view.state.pending.title}」，我選了："
                                   f"{view.state.pending.options[0]['label']}", [], caller=InProcessCaller())
    print("\n--- 每日人生：選擇事件 ---\n", reply.text, "\n", reply.audit, reply.latency_ms)
    assert reply.error is None and reply.audit is not None
    assert not _blind_leaks(reply.text)
    finish_year(pid, -2)
    review = plan_answer.life_review(pid)
    print("\n--- 每日人生：年終評等 ---\n", review)
    assert review is not None and review["grade"] in life.year_end(pid).allowed_grades


def test_live_counterfactual_passes_a3() -> None:
    """真的模型（平行人生，docs/spec/architecture_daily.md 第 17.8 節）：從年終畫面問「如果當初…」，
    系統先呼叫 replay_counterfactual，教練的回答通過 A3、不是降級，沒有盲測詞。"""
    from scripts.demo_counterfactual import QUESTION, pick_question, play_year
    from shared.life import daily_service as daily

    pid = ready_for_life()
    daily.start_daily(pid, "0050")
    play_year(pid)
    assert life.finished(pid)
    day, option, title, new = pick_question(pid)
    from shared.plan.flow import LIFE_STEP

    reply = plan_answer.plan_reply(pid, "live-cf", LIFE_STEP, "counterfactual", QUESTION.format(d=day, title=title, new=new),
                                   [], caller=InProcessCaller(), counterfactual={"day": day, "option_id": option})
    print("\n--- 平行人生 ---\n", reply.text, "\n", reply.audit, reply.latency_ms)
    assert reply.error is None and reply.audit is not None
    assert "A3" not in reply.audit.failed_rules and not reply.fallback
    assert not _blind_leaks(reply.text)


def test_live_quarter_meeting_coach() -> None:
    """真的模型（客戶模式的季度會議，docs/spec/architecture_client.md 第 4.5 節、life_coach_v3）：第 1 次會議時問教練，
    答案卷含 get_quarter_review，回答通過查核或降級、沒有錯誤、沒有盲測詞，也不替規劃師決定維持或調整。"""
    from shared.life import daily_service as daily
    from shared.plan.flow import LIFE_STEP
    from tests.life_v2_helpers import service_step

    pid = ready_for_life("plan_amei")
    daily.start_daily(pid, "0050")
    while not (daily.today(pid).state.meeting == 1 and daily.today(pid).state.pending is None):
        assert service_step(pid, -2)
    reply = plan_answer.plan_reply(pid, "live-meeting", LIFE_STEP, "chat", "這次會議我該先看哪個指標？", [],
                                   caller=InProcessCaller())
    print("\n--- 季度會議 ---\n", reply.text, "\n", reply.audit, reply.tools, reply.latency_ms)
    assert reply.error is None and reply.audit is not None
    assert "get_quarter_review" in {t.tool for t in reply.tools} or reply.fallback
    assert not _blind_leaks(reply.text)
    assert "應該維持" not in reply.text and "應該調整" not in reply.text


def test_live_meeting_brief() -> None:
    """真的模型（docs/spec/architecture_client.md 第 13.10 節）：阿美第 1 次季度會議的督導摘要通過程式檢查，
    或明確用範本（source 為 template、記下原因）；沒有盲測詞，也不替規劃師決定維持或調整；只產生一次。"""
    from shared.life import daily_service as daily
    from tests.life_v2_helpers import service_step

    pid = ready_for_life("plan_amei")
    daily.start_daily(pid, "0050")
    while not (daily.today(pid).state.meeting == 1 and daily.today(pid).state.pending is None):
        assert service_step(pid, -2)
    brief = plan_answer.meeting_brief(pid, caller=InProcessCaller())
    print("\n--- 會議摘要 ---\n", brief)
    assert brief is not None and brief["quarter"] == 1 and brief["prompt_version"] == "meeting-brief-v1"
    assert brief["source"] == "llm" or (brief["source"] == "template" and brief["failed_checks"])
    text = brief["summary"] + "".join(brief["questions"])
    assert not _blind_leaks(text) and "應該維持" not in text and "應該調整" not in text
    assert plan_answer.meeting_brief(pid, caller=InProcessCaller()) == brief
