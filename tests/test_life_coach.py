"""第 7 步（模擬財務人生）的教練：預先呼叫、允許清單、提示詞與盲測遮罩（docs/spec/architecture_life.md 第 13 節）。

腳本化 FakeLLM + InProcessCaller（假知識庫、暫存 DB），不連網、不呼叫 Cloudflare。
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shared.life import service as life
from shared.plan import capability
from shared.plan import service as plan_service
from shared.plan.flow import LIFE_STEP
from system2 import plan_answer, plan_prepare, plan_stream
from tests.fakes import FakeLLM
from tests.plan_helpers import ready_for_life
from tests.s2_helpers import caller, setup_s2, teardown_s2

LEAK = "長榮航這個月波動很大，2022 年的走勢你還記得嗎？你打算怎麼面對？"


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫與簽章金鑰。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    plan_service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    teardown_s2()


class FakeStream:
    """假的串流 LLM：依序吐出片段。"""

    def __init__(self, pieces: list[str]) -> None:
        """記下腳本。"""
        self.pieces = pieces

    def __call__(self, messages: list[dict]) -> Iterator[str]:
        """逐段回傳。"""
        yield from self.pieces


def _started() -> str:
    """完成第 1–6 步並開始模擬。"""
    pid = ready_for_life()
    life.start(pid, "0050")
    return pid


def test_step_seven_uses_life_prompt_tools_and_prefetch() -> None:
    """第 7 步：用 life_coach 提示詞；預先呼叫客戶資料表與本月狀況；不開放 propose_plan_update。"""
    pid = _started()
    llm = FakeLLM(["這張卡片的每個選項對現金的影響不同，你最在意哪一點？"])
    result = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "這個月要怎麼選", [], caller=caller(), llm=llm)
    assert result.error is None and result.audit is not None and result.audit.passed
    messages = llm.calls[0]["messages"]
    assert "模擬財務人生" in messages[0]["content"] and "盲測" in messages[0]["content"]
    data_zone = messages[1]["content"]
    assert data_zone.index("get_fact_sheet") < data_zone.index("get_life_month")
    tools = {t["function"]["name"] for t in llm.calls[0]["tools"]}
    assert {"get_life_month", "get_behaviors", "get_fact_sheet"} <= tools
    assert "propose_plan_update" not in tools and "get_life_review" not in tools
    assert any("第 1 個月" in m["content"] for m in messages if m["role"] == "system")


def test_real_names_and_years_are_masked() -> None:
    """回答提到真實名稱或年份時，G-O4 換成代稱與「某一年」。"""
    pid = _started()
    result = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "這個月要怎麼選", [], caller=caller(),
                                    llm=FakeLLM([LEAK]))
    assert "長榮航" not in result.text and "2022" not in result.text
    assert "股票 C" in result.text and "某一年" in result.text


def test_stream_masks_each_sentence_before_showing() -> None:
    """逐句串流：每一句先遮盲測詞才送到畫面。"""
    pid = _started()
    events = list(plan_stream.plan_reply_stream(pid, "s1", LIFE_STEP, "chat", "這個月要怎麼選", [], caller=caller(),
                                                llm=FakeLLM([LEAK]),
                                                stream=FakeStream(["長榮航這個月波動很大。", "你打算怎麼面對？"])))
    sentences = [e.text for e in events if e.type == "sentence"]
    assert sentences and all("長榮航" not in s for s in sentences)
    assert "股票 C" in sentences[0]
    assert "長榮航" not in events[-1].reply.text


def test_allowlist_and_levels_for_step_seven() -> None:
    """模擬財務人生沒有 W；年終後才有 get_life_review；有 R 時才有 get_plan_raw。"""
    pid = _started()
    assert "W" not in plan_prepare.levels_for(pid, LIFE_STEP)
    assert "W" in plan_prepare.levels_for(pid, LIFE_STEP - 1)
    tools = plan_prepare.allowed_tools(LIFE_STEP, ["D"])
    assert "get_life_review" not in tools and "get_plan_raw" not in tools
    assert "get_plan_raw" in plan_prepare.allowed_tools(LIFE_STEP, ["D", "R"])


def test_fallback_uses_fact_sheet() -> None:
    """LLM 一直出錯時，模擬財務人生的降級回覆列出客戶資料表的比例，不出現金額。"""
    pid = _started()
    result = plan_answer.plan_reply(pid, "s1", LIFE_STEP, "chat", "這個月要怎麼選", [], caller=caller(),
                                    llm=FakeLLM(["建議你買股票 A，保證會漲。"]))
    assert result.audit is not None
    if result.audit.fallback:
        assert "預備金約" in result.text and "元" not in result.text.split("。")[0]


def _finish(pid: str) -> None:
    """月結 12 個月（決策卡選第一個選項）。"""
    from shared.life.models import CardChoice, MonthDecisions

    for n in range(1, 13):
        preview = life.preview(pid)
        option = preview.card.options[0]["id"] if preview.card.kind == "decision" else None
        life.advance(pid, n, f"k{n}", MonthDecisions(card=CardChoice(card_id=preview.card.id, option_id=option)))


def test_life_review_saved_once_and_reruns_are_limited() -> None:
    """年終 AI 評等：第一次產生並保存；重新整理不重跑；重跑次數有上限；LLM 不合格時用模板。"""
    pid = _started()
    assert plan_answer.life_review(pid, llm=FakeLLM(["{}"])) is None          # 還沒完成 12 個月
    _finish(pid)
    llm = FakeLLM(["不是 JSON"])
    first = plan_answer.life_review(pid, llm=llm)
    assert first["source"] == "template" and first["runs"] == 1 and llm.count == 2
    assert first["grade"] == life.year_end(pid).reference_grade
    again = plan_answer.life_review(pid, llm=llm)
    assert again == first and llm.count == 2                                   # 沒有再呼叫 LLM
    for expected_runs in (2, 3, 4):
        assert plan_answer.life_review(pid, rerun=True, llm=llm)["runs"] == expected_runs
    assert plan_answer.life_review(pid, rerun=True, llm=llm)["runs"] == 4      # 超過上限不再重跑
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "年終盤點評審" in prompt
    data_zone = llm.calls[0]["messages"][1]["content"]
    terms, _ = life.load_market().blind_terms()
    assert not [t for t in terms if t in data_zone]
