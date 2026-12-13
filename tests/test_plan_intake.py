"""第 2 步的對話式蒐集（docs/spec/architecture_flow.md 第 7 節）：抽取、數字驗證、合併、模板追問與紀錄。

腳本化 FakeLLM、暫存資料庫；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared import db, lexicon
from shared.config import load_config
from shared.llm_client import LLMError
from shared.plan import flow, intake, service
from system2 import plan_answer
from system2.agents import intake as intake_agent
from tests.fakes import FakeLLM, use_temp_config

APP = str(Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫；每個測試重設速率限制與斷路器。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    load_config.cache_clear()


def _self_profile() -> str:
    """自己的數字模式，完成第 1 步。"""
    pid = service.create_profile("self").profile_id
    flow.complete_scope(pid, True)
    return pid


def _out(updates: dict, reply: str = "收到了。接著是每月的生活支出，大概各花多少？") -> str:
    """資料蒐集員的 JSON 輸出。"""
    return json.dumps({"updates": updates, "reply": reply}, ensure_ascii=False)


def _say(pid: str, message: str, llm: FakeLLM, history: list | None = None) -> plan_answer.IntakeReply:
    """呼叫資料蒐集員。"""
    return plan_answer.plan_intake(pid, "s1", message, history or [], llm=llm)


def test_extracted_fields_go_to_draft_not_profile() -> None:
    """抽出的欄位先進草稿（尚未確認），檔案不變；「3萬6」對得到 36,000；追問用模型的回覆。"""
    pid = _self_profile()
    llm = FakeLLM([_out({"incomes": [{"name": "薪資", "monthly": 36000}],
                         "assets": [{"name": "活存", "value": 50000, "liquid": True}]})])
    reply = _say(pid, "我月薪3萬6，活存有5萬", llm)
    assert reply.source == "llm" and reply.rejected == [] and reply.applied == ["收入", "資產"]
    assert reply.text.startswith("收到了")
    draft = flow.load_state(pid)[1].intake_draft
    assert draft["incomes"] == [{"name": "薪資", "monthly": 36000}]
    assert service.require_profile(pid).incomes == []
    sent = llm.calls[0]["messages"][-1]["content"]
    assert "<collected>" in sent and "<missing>" in sent and "至少一筆收入" in sent


def test_invented_numbers_are_rejected() -> None:
    """使用者沒說過的數字（模型換算或捏造）整項丟棄，並在回覆中說明。"""
    pid = _self_profile()
    llm = FakeLLM([_out({"incomes": [{"name": "薪資", "monthly": 50000}],
                         "expenses": [{"name": "房租", "monthly": 9000}]})])
    reply = _say(pid, "我年薪 60 萬，房租 9000", llm)
    assert reply.rejected == ["收入「薪資」"]
    assert "沒有記下" in reply.text and "收入「薪資」" in reply.text
    draft = flow.load_state(pid)[1].intake_draft
    assert "incomes" not in draft and draft["expenses"][0]["monthly"] == 9000


def test_rate_percent_must_match_what_user_said() -> None:
    """年利率：使用者說「15%」時只接受 15，0.15（等於 0.15%）會被丟棄；說「1.75%」接受 1.75。"""
    accepted, rejected = intake.verify_numbers(
        {"debts": [{"name": "卡債", "balance": 40000, "annual_rate_percent": 0.15},
                   {"name": "學貸", "balance": 300000, "annual_rate_percent": 1.75}]}, ["卡債 4 萬利率 15%，學貸 30 萬利率 1.75%"])
    assert [d["name"] for d in accepted["debts"]] == ["學貸"] and rejected == ["負債「卡債」"]
    accepted, _ = intake.verify_numbers({"debts": [{"name": "卡債", "annual_rate_percent": 15}]}, ["利率 15%"])
    assert accepted["debts"][0]["annual_rate_percent"] == 15


def test_partial_debt_accumulates_across_turns() -> None:
    """同一筆負債分兩輪說：餘額與利率先記，每月還款之後補上，不會被 0 蓋掉。"""
    pid = _self_profile()
    llm = FakeLLM([_out({"debts": [{"name": "卡債", "balance": 40000, "annual_rate_percent": 15,
                                    "kind": "credit_card"}]}),
                   _out({"debts": [{"name": "卡債", "min_payment": 2000}]})])
    _say(pid, "卡債 4 萬，利率 15%", llm)
    _say(pid, "每月還 2000", llm)
    debt = flow.load_state(pid)[1].intake_draft["debts"][0]
    assert debt == {"name": "卡債", "balance": 40000, "annual_rate": 0.15, "kind": "credit_card", "min_payment": 2000}
    eff = intake.effective(service.require_profile(pid), flow.load_state(pid)[1].intake_draft)
    assert eff.debts[0].min_payment == 2000 and eff.debts[0].annual_rate == 0.15


def test_reply_with_advice_or_invented_number_uses_template() -> None:
    """追問有建議用語或捏造的數字時改用模板追問；抽取結果照常保留。"""
    pid = _self_profile()
    advice = FakeLLM([_out({"incomes": [{"name": "薪資", "monthly": 36000}]},
                           "你應該先存緊急預備金。請問每月支出多少？")])
    reply = _say(pid, "月薪 36000", advice)
    assert reply.source == "template" and "出現建議用語" in reply.failed_checks
    assert reply.text == intake.QUESTIONS["expenses"]
    assert flow.load_state(pid)[1].intake_draft["incomes"][0]["monthly"] == 36000
    invented = FakeLLM([_out({}, "一般人每月會花 25,000 元，你呢？")])
    reply = _say(pid, "我還不確定", invented)
    assert reply.source == "template" and any("25,000" in f for f in reply.failed_checks)


def test_reply_listing_the_order_uses_template() -> None:
    """追問依規則檔的順序列出五件事（暗示答案）時改用模板。"""
    order = ["high_interest_debt", "emergency_fund", "insurance", "goal_saving", "investing"]
    assert intake_agent.lists_order("先還清高利負債，再存緊急預備金，然後補足基本保障", order)
    assert not intake_agent.lists_order(intake.QUESTIONS["ranking"], order)


def test_invalid_json_and_llm_error_fall_back_to_template() -> None:
    """輸出不是 JSON：不抽取、模板追問；LLM 出錯也一樣，斷路器打開後不再呼叫 LLM。"""
    pid = _self_profile()
    reply = _say(pid, "月薪 36000", FakeLLM(["我聽到了！"]))
    assert reply.source == "template" and reply.applied == [] and reply.text == intake.QUESTIONS["income"]
    plan_answer.guards().breaker.threshold = 1
    failing = FakeLLM([LLMError("boom")])
    assert _say(pid, "月薪 36000", failing).error is not None
    calls = failing.count
    reply = _say(pid, "月薪 36000", failing)
    assert failing.count == calls and reply.failed_checks == ["斷路器打開"]


def test_turn_is_logged_with_masked_pii_and_intake_trigger() -> None:
    """每輪寫一筆 turns（trigger 為 intake），問題與送給 LLM 的內容都先遮蔽個資；詐騙特徵附上 165。"""
    pid = _self_profile()
    llm = FakeLLM([_out({}, "好的，請問每月收入多少？")])
    reply = _say(pid, "我手機 0912-345-678，群組老師說保證獲利要我先匯款", llm)
    assert "0912" not in llm.calls[0]["messages"][-1]["content"]
    assert "165" in reply.text
    turns = db.list_plan_turns(pid)
    assert len(turns) == 1 and turns[0].trigger == "intake" and "0912" not in turns[0].question
    assert turns[0].prompt_version == plan_answer.INTAKE_PROMPT_VERSION


def test_ranking_worries_and_years_are_verified() -> None:
    """排序可以只排一部分但不能重複（D-134）；擔心的事與「一年」換成 12 個月的目標都可以記下。"""
    pid = _self_profile()
    ranking = ["emergency_fund", "goal_saving", "high_interest_debt", "insurance", "investing"]
    llm = FakeLLM([_out({"priority_ranking": ranking, "worries": "怕存不到錢",
                         "goals": [{"name": "旅遊", "amount": 60000, "months": 12}]}),
                   _out({"priority_ranking": ["investing", "investing"]})])
    reply = _say(pid, "我想一年存 6 萬去旅遊，最怕存不到錢，順序是預備金、目標、卡債、保險、投資", llm)
    draft = flow.load_state(pid)[1].intake_draft
    assert draft["priority_ranking"] == ranking and draft["worries"] == "怕存不到錢"
    assert draft["goals"] == [{"name": "旅遊", "amount": 60000, "months": 12}]
    assert set(reply.applied) == {"優先順序", "擔心的事", "目標"}
    assert "優先順序" in _say(pid, "投資第一", llm).rejected[0]


def test_collected_summary_has_no_amounts() -> None:
    """資料蒐集員看到的已蒐集項目只有名稱與數量，沒有金額（決策 D-42）。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    text = intake.collected_summary(profile)
    assert "薪資" in text and "卡債" in text and "36000" not in text and "36,000" not in text
    assert "優先順序：未排（可以不排）" in text
    assert intake.opening(profile).startswith("這是小陳的資料") and intake.QUESTIONS["worries"] in intake.opening(profile)


def test_find_plan_advice() -> None:
    """規劃建議用語：「你應該先存預備金」「建議先還卡債」命中；引述與否定不算；描述現況不算。"""
    assert lexicon.find_plan_advice("你應該先把預備金存到 3 個月。")
    assert lexicon.find_plan_advice("建議你先還清卡債。")
    assert lexicon.find_plan_advice("首先處理高利負債。")
    assert not lexicon.find_plan_advice("預備金可撐 1.8 個月，低於一般常見的 3 到 6 個月。")
    assert not lexicon.find_plan_advice("你排的第一件事是「你應該先存錢」。")
    assert not lexicon.find_plan_advice("我不會建議你怎麼做，決定由你。")


def test_app_step_two_chat_fills_confirmation_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """畫面：右側對話整理進草稿，左側確認表顯示「尚未確認」；按「確認寫入」後寫進檔案並清空草稿。"""
    import shared.entry as entry

    pid = _self_profile()
    llm = FakeLLM([_out({"incomes": [{"name": "薪資", "monthly": 36000}]})])
    monkeypatch.setattr(entry, "plan_intake",
                        lambda p, s, m, h: plan_answer.plan_intake(p, s, m, h, llm=llm))
    app = AppTest.from_file(APP, default_timeout=60)
    app.query_params["pid"] = pid
    app.session_state["mode"] = "理財規劃練習"
    app.run()
    assert not app.exception
    assert any("傳給 AI 服務" in c.value for c in app.caption)
    app.chat_input(key="plan_intake_input").set_value("我月薪 36000").run()
    assert not app.exception
    assert any("尚未確認" in i.value for i in app.info)
    next(b for b in app.button if b.label == "確認寫入").click().run()
    assert not app.exception
    assert service.require_profile(pid).incomes[0].monthly == 36000
    assert flow.load_state(pid)[1].intake_draft == {}
