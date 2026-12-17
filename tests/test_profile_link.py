"""知識問答與投資練習讀取規劃的財務摘要（docs/spec/architecture_profile.md 第 8.1 節）。

腳本化 FakeLLM + InProcessCaller（假知識庫、離線市場資料、暫存 DB）；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from servers import finlit_profile
from servers.plan_common import BRIEF_SUMMARY_FIELDS
from shared import db
from shared.plan import calc, capability, flow, service
from shared.sim.models import Order
from system2 import calc_intent
from system2 import coordinator as co
from system2.context import render_record
from tests.fakes import FakeLLM
from tests.plan_helpers import finish_data, rules, self_xiaochen, xiaochen
from tests.s2_helpers import BLIND_EXERCISE, caller, make_account, setup_s2, teardown_s2

APP = str(Path(__file__).resolve().parent.parent / "app.py")
APP_TIMEOUT_S = 60
QUESTION = "我想拿 5 萬元買 0050 可以嗎？"
# 規劃檔案的原始金額欄位與 brief 排除的衍生金額欄位（第 4.3、4.4 節）
RAW_FIELDS = ("income_total", "living_expenses", "min_payments", "outflow", "liquid_assets", "asset_total",
              "debt_total", "high_interest_debt", "net_worth")
BRIEF_EXCLUDED = ("surplus", "emergency_gap_min", "emergency_gap_target", "high_interest_monthly_interest",
                  "goal_invest_monthly", "formulas")


@pytest.fixture(autouse=True)
def s2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定、假知識庫、離線市場資料與簽章金鑰。"""
    setup_s2(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    yield
    teardown_s2()


def _linked(complete: bool = True) -> str:
    """用自己的數字建立和小陳相同的檔案（K13 起 qa、coach 只讀自己的數字）；complete 時完成第 1、2 步。"""
    pid = self_xiaochen()
    if complete:
        flow.complete_scope(pid, True)
        finish_data(pid)
    return pid


def _qa(message: str, pid: str | None) -> co.TurnRequest:
    """qa 請求。"""
    return co.TurnRequest(mode="qa", user_id="u1", session_id="s1", message=message, plan_pid=pid)


def _run(req: co.TurnRequest, reply: str = "先看看你的預備金。") -> tuple[co.TurnOutcome, FakeLLM]:
    """以設定檔的參數執行一則回答。"""
    llm = FakeLLM([reply])
    return co.run_turn(req, caller(), llm, co.TurnSettings.from_config()), llm


def _summary(outcome: co.TurnOutcome):
    """答案卷中的 get_plan_summary 紀錄（沒有時為 None）。"""
    found = [r for r in outcome.records + outcome.aux_records if r.tool == "get_plan_summary"]
    assert len(found) <= 1
    return found[0] if found else None


def _system_text(llm: FakeLLM) -> str:
    """第一次 LLM 呼叫的所有系統區訊息。"""
    return "\n".join(m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")


# ---------------------------------------------------------------- 有 pid 與沒有 pid


def test_qa_with_pid_calls_plan_summary() -> None:
    """有 pid：答案卷倒數第二筆是 get_plan_summary（有編號），最後一筆是預備金參考範圍的 search_docs（D-135）；
    金額 5 萬來自訊息；有說明；存取紀錄寫知識問答、D。"""
    pid = _linked()
    outcome, llm = _run(_qa(QUESTION, pid))
    rec = _summary(outcome)
    assert rec is not None and rec is outcome.records[-2] and rec.ref == len(outcome.records) - 1
    assert outcome.records[-1].tool == "search_docs" and outcome.records[-1].args == {"query": co.EMERGENCY_QUERY, "k": 1}
    assert rec.args == {"amount": 50000, "amount_source": "message", "brief": True}
    assert rec.result.status == "ok" and rec.caller == "coordinator"
    check = rec.result.data["invest_check"]
    assert check["share_of_liquid"] == 1.0 and check["emergency_months_after"] == 0.0 and check["below_min_after"]
    assert check["high_interest_first"] and check["amount_source"] == "message"
    system = _system_text(llm)
    assert co.SUMMARY_NOTE in system and co.ASK_AMOUNT_NOTE not in system and co.NO_SUMMARY_NOTE not in system
    log = db.list_plan_access(pid)[0]
    assert log["tool"] == "get_plan_summary" and log["level"] == "D" and log["caller"] == "coordinator"
    assert log["purpose"] == "知識問答：回答前對照財務摘要" and log["fields"] == ["summary", "invest_check"]


def test_qa_without_pid_skips_plan_summary() -> None:
    """沒有 pid：不呼叫 get_plan_summary、不簽發憑證；有 NO_SUMMARY_NOTE；其他工具與編號照舊。"""
    outcome, llm = _run(_qa(QUESTION, None))
    assert _summary(outcome) is None
    assert co.NO_SUMMARY_NOTE in _system_text(llm)
    assert [r.tool for r in outcome.records] == ["search_docs", "get_quote", "get_valuation"]
    assert [r.ref for r in outcome.records] == [1, 2, 3]
    assert not any(e.rule == "get_plan_summary" for e in outcome.events)


def test_answer_sheet_has_no_raw_amounts() -> None:
    """答案卷不含規劃檔案的原始金額（欄位名稱與數值），也不含 brief 排除的衍生金額。"""
    pid = _linked()
    outcome, _ = _run(_qa(QUESTION, pid))
    data = _summary(outcome).result.data
    for rec in outcome.records:
        for part in (rec.result.data, rec.result.data.get("invest_check") or {}):
            assert not set(part) & set(RAW_FIELDS + BRIEF_EXCLUDED), (rec.tool, set(part))
    assert set(data) <= set(BRIEF_SUMMARY_FIELDS) | {"detail_level", "calc_id", "rule_version"}
    profile = service.require_profile(pid)
    full = calc.summarize(profile, service.rules()).data
    amounts = {i.monthly for i in profile.incomes} | {e.monthly for e in profile.expenses}
    amounts |= {a.value for a in profile.assets} | {d.balance for d in profile.debts}
    amounts |= {d.min_payment for d in profile.debts}
    amounts |= {full[k] for k in RAW_FIELDS + BRIEF_EXCLUDED[:-1] if isinstance(full.get(k), int)}
    summary_text = json.dumps(data, ensure_ascii=False)
    leaked = [a for a in amounts if a >= 100 and str(a) in summary_text]
    assert not leaked


def test_qa_amount_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """沒有金額或有兩個金額：照樣讀摘要，但不計算 invest_check，並請使用者說明金額；學習者檔案的金額不用。"""
    pid = _linked()
    db.set_profile_field("u1", "investable_amount", 30000, None)
    for message in ("0050 適合我嗎？", "5 萬元還是 10 萬元買 0050 比較好？"):
        outcome, llm = _run(_qa(message, pid))
        rec = _summary(outcome)
        assert rec.args == {"amount": 0, "amount_source": "none", "brief": True}
        assert "invest_check" not in rec.result.data
        system = _system_text(llm)
        assert co.SUMMARY_NOTE in system and co.ASK_AMOUNT_NOTE in system


def test_client_profile_is_refused_with_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """K13：連接的是範例客戶的檔案時，Server 拒絕；qa 與 coach 改加 CLIENT_PROFILE_NOTE（請使用者用自己的數字），
    不加 SUMMARY_NOTE、不查預備金範圍；存取紀錄是拒絕；其餘工具照舊。"""
    pid = service.create_profile("persona", "plan_xiaoya").profile_id
    flow.complete_scope(pid, True)
    finish_data(pid)
    assert flow.link_status(pid) == "client"
    outcome, llm = _run(_qa(QUESTION, pid))
    rec = _summary(outcome)
    assert rec.result.status == "failed" and rec.result.error.startswith("FORBIDDEN")
    system = _system_text(llm)
    assert co.CLIENT_PROFILE_NOTE in system and "用自己的數字" in co.CLIENT_PROFILE_NOTE
    assert co.SUMMARY_NOTE not in system and co.NO_SUMMARY_NOTE not in system and co.ASK_AMOUNT_NOTE not in system
    assert not any(r.args.get("query") == co.EMERGENCY_QUERY for r in outcome.records)
    assert [r.tool for r in outcome.records][:3] == ["search_docs", "get_quote", "get_valuation"]
    log = db.list_plan_access(pid)[0]
    assert log["purpose"].startswith("知識問答：") and "拒絕" in log["purpose"] and log["fields"] == []
    account_id = make_account(monkeypatch, BLIND_EXERCISE)
    chat = co.TurnRequest(mode="coach", user_id="u1", session_id="s1", message="我的帳戶怎麼樣？",
                          account_id=account_id, trigger="chat", plan_pid=pid)
    outcome, llm = _run(chat, "你目前的帳戶如何呢？")
    assert _summary(outcome).result.status == "failed" and co.CLIENT_PROFILE_NOTE in _system_text(llm)
    assert db.list_plan_access(pid)[0]["purpose"].startswith("投資練習：")


def test_other_summary_failure_keeps_no_summary_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """不是客戶檔案的失敗（例如憑證過期）仍加 NO_SUMMARY_NOTE，不誤用 CLIENT_PROFILE_NOTE。"""
    pid = _linked()
    original = capability.issue
    monkeypatch.setattr(capability, "issue", lambda pid, levels, step, ttl_s, **k: original(pid, levels, step, -1, **k))
    outcome, llm = _run(_qa(QUESTION, pid))
    assert _summary(outcome).result.status == "failed"
    system = _system_text(llm)
    assert co.NO_SUMMARY_NOTE in system and co.CLIENT_PROFILE_NOTE not in system


def test_incomplete_profile_is_not_linked() -> None:
    """第 2 步還沒完成：link_status 為 incomplete，不呼叫；不存在的 pid 為 missing。"""
    pid = _linked(complete=False)
    assert flow.link_status(pid) == "incomplete"
    assert flow.link_status("no-such-pid") == "missing" and flow.link_status(None) == "none"
    outcome, llm = _run(_qa(QUESTION, pid))
    assert _summary(outcome) is None and co.NO_SUMMARY_NOTE in _system_text(llm)
    assert db.list_plan_access(pid) == []


def test_coach_pre_trade_uses_order_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    """coach pre_trade：金額是買進金額合計、來源 order，摘要在最後；chat 不計算；盲測詞不出現在摘要中。"""
    pid = _linked()
    account_id = make_account(monkeypatch, BLIND_EXERCISE)
    req = co.TurnRequest(mode="coach", user_id="u1", session_id="s1", message="", account_id=account_id,
                         trigger="pre_trade", pending_orders=[Order(code="ETF1", side="buy", shares=100)],
                         plan_pid=pid)
    outcome, llm = _run(req, "你覺得這筆交易的成本大約是多少？")
    preview = next(r for r in outcome.records if r.tool == "preview_trade")
    bought = sum(line["amount"] for line in preview.result.data["lines"] if line["side"] == "buy")
    rec = _summary(outcome)
    assert rec is outcome.records[-2] and rec.args == {"amount": bought, "amount_source": "order", "brief": True}
    assert "invest_check" in rec.result.data
    text = json.dumps(rec.result.data, ensure_ascii=False)
    for term in ("ETF1", "STK1", "BOND1", "2024"):
        assert term not in text
    assert db.list_plan_access(pid)[0]["purpose"] == "投資練習：回答前對照財務摘要"
    chat = co.TurnRequest(mode="coach", user_id="u1", session_id="s1", message="我的帳戶怎麼樣？",
                          account_id=account_id, trigger="chat", plan_pid=pid)
    outcome, llm = _run(chat, "你目前的帳戶如何呢？")
    assert _summary(outcome).args["amount"] == 0 and co.ASK_AMOUNT_NOTE in _system_text(llm)


def test_summary_note_tone_and_no_a10() -> None:
    """D-134：SUMMARY_NOTE 要求提到高利負債、不用指令式建議與「高風險」評斷、以問題結尾；
    D-135：沒有 pid 或檔案未完成時不另查預備金範圍；qa 與 coach 不啟用 A10。"""
    for phrase in ("high_interest_first 為 true 時，回答必須提到使用者有高利負債", "「建議先…再…」", "「高風險配置」",
                   "緊急預備金的常見參考範圍", "最後用一個問題請使用者自己判斷"):
        assert phrase in co.SUMMARY_NOTE
    for req in (_qa(QUESTION, None), _qa(QUESTION, _linked(complete=False))):
        outcome, _ = _run(req)
        assert not any(r.args.get("query") == co.EMERGENCY_QUERY for r in outcome.records)
    outcome, _ = _run(_qa(QUESTION, _linked()))
    a10 = [e for e in outcome.events if e.rule == "A10"]
    assert all(e.detail.get("skipped", True) or e.passed for e in a10)
    assert "A10" not in co.TurnSettings.from_config().audit.enabled_rules


def test_capability_is_derived_only() -> None:
    """使用者同意讀原始金額時，qa 的憑證仍只有 D：get_plan_raw 回傳 FORBIDDEN；憑證不留在執行期。"""
    pid = _linked()
    service.set_consent(pid, service.CONSENT_RAW, True)
    issued: list[str] = []
    original = capability.issue

    def spy(*args, **kwargs) -> str:
        """記下簽發的憑證。"""
        token = original(*args, **kwargs)
        issued.append(token)
        return token

    capability.issue = spy
    try:
        outcome, _ = _run(_qa(QUESTION, pid))
    finally:
        capability.issue = original
    assert len(issued) == 1
    cap = capability.verify(issued[0], "D")
    assert cap.lv == ["D"] and cap.mode == "qa" and cap.step == 0
    assert finlit_profile.get_plan_raw(["assets"], "測試用途", cap=issued[0]).error.startswith("FORBIDDEN")
    assert _summary(outcome).result.data["detail_level"] == "derived"
    assert db.list_plan_access(pid)[0]["level"] == "D"


def test_qa_sheet_fits_budget() -> None:
    """檢索＋兩檔代號的行情與估值＋財務摘要：沒有超過答案卷上限而降級；摘要本身不到 1,000 字。"""
    pid = _linked()
    outcome, llm = _run(_qa("我想拿 5 萬元買 0050 或 2330，存款保險保障多少？", pid))
    assert llm.count >= 1 and not outcome.audit.fallback and outcome.error is None
    assert len(render_record(_summary(outcome))) < 1000
    assert {"get_quote", "get_valuation", "get_plan_summary"} <= {r.tool for r in outcome.records}


# ---------------------------------------------------------------- 計算與抽取


def test_investment_check_formulas() -> None:
    """investment_check：比例、月數、超過流動資產；分母為 0 的邊界；金額必須大於 0。"""
    profile = xiaochen()
    r = rules()
    data = calc.investment_check(profile, 20000, r).data
    assert data["share_of_liquid"] == 0.4 and data["share_of_assets"] == 0.4
    assert data["surplus_months"] == 2.5 and not data["exceeds_liquid"]
    assert data["emergency_months_after"] == calc.ratio(30000 / 28000)
    assert data["emergency_light_after"] == "red" and data["below_min_after"] and data["high_interest_first"]
    over = calc.investment_check(profile, 60000, r).data
    assert over["exceeds_liquid"] and over["emergency_months_after"] == 0.0 and over["share_of_liquid"] == 1.2
    empty = profile.model_copy(update={"assets": [], "incomes": [], "expenses": [], "debts": []})
    zero = calc.investment_check(empty, 1000, r).data
    assert zero["share_of_liquid"] is None and zero["share_of_assets"] is None
    assert zero["surplus_months"] is None and zero["emergency_months_after"] is None
    assert not zero["high_interest_first"]
    with pytest.raises(ValueError):
        calc.investment_check(profile, 0, r)


def test_invest_amount_parsing() -> None:
    """invest_amounts：萬與千分位的換算、去重、多個金額；代號不算金額；is_invest_question。"""
    assert calc_intent.invest_amounts("我想拿 5 萬元買 0050") == [50000]
    assert calc_intent.invest_amounts("拿5萬買0050") == [50000]
    assert calc_intent.invest_amounts("單筆投入 50,000 元") == [50000]
    assert calc_intent.invest_amounts("3000塊，對，3000 元") == [3000]
    assert calc_intent.invest_amounts("5 萬元還是 10 萬元") == [50000, 100000]
    assert calc_intent.invest_amounts("1.5萬") == [15000]
    assert calc_intent.invest_amounts("0050 適合我嗎？2026 年") == []
    assert calc_intent.is_invest_question("想存股", [])
    assert calc_intent.is_invest_question("可以嗎", ["0050"])
    assert not calc_intent.is_invest_question("預備金要存多少？我有 5 萬元", [])


def test_summary_tool_amount_bounds_and_plan_unchanged() -> None:
    """get_plan_summary：金額超過上限為 BAD_ARGS；規劃模式（不傳 brief）的結果與原本相同，存取紀錄沒有用途。"""
    pid = _linked()
    token = capability.issue(pid, ["D"], 3, 60)
    assert finlit_profile.get_plan_summary(amount=10 ** 9, cap=token).error.startswith("BAD_ARGS")
    plain = finlit_profile.get_plan_summary(cap=token).data
    assert "formulas" in plain and "surplus" in plain and "invest_check" not in plain
    assert db.list_plan_access(pid)[0]["purpose"] is None


# ---------------------------------------------------------------- 畫面


def _app(pid: str | None, mode: str | None = None) -> AppTest:
    """開啟 app；pid 有值時放進網址，mode 有值時先切換模式。"""
    app = AppTest.from_file(APP, default_timeout=APP_TIMEOUT_S)
    if pid:
        app.query_params["pid"] = pid
    if mode:
        app.session_state["mode"] = mode
    return app.run()


def test_sidebar_order_and_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """模式順序與預設、說明文字；三種連接狀態；勾選框預設勾選並註明不含金額，取消後不傳 pid。"""
    import shared.entry as entry
    from app import LINK_NOTE, LINK_TEXTS, MODE_CAPTIONS, MODES

    from shared.config import load_config

    cfg = load_config()
    cfg.system = "S2"
    cfg.ui.dev_switch = False
    assert MODES == ["理財規劃練習", "知識問答", "投資練習"] and MODE_CAPTIONS[2] == "規劃中的投資模組"
    app = _app(None)
    radio = app.sidebar.radio(key="mode")
    assert radio.value == "理財規劃練習" and list(radio.options) == MODES

    def captions(a: AppTest) -> list[str]:
        """側欄的說明文字。"""
        return [c.value for c in a.sidebar.caption]

    assert LINK_TEXTS["none"] in captions(_app(None, "知識問答"))
    assert LINK_TEXTS["incomplete"] in captions(_app(_linked(complete=False), "知識問答"))
    calls: list[str | None] = []

    def fake_answer(*args, plan_pid=None, **kwargs):
        """記下 plan_pid。"""
        from shared.schemas import AnswerResult

        calls.append(plan_pid)
        return AnswerResult(text="好", retrieved=[], market_codes=[], market_text="", latency_ms=1, error=None,
                            system="S2", citations=[])

    monkeypatch.setattr(entry, "answer", fake_answer)
    pid = _linked()
    app = _app(pid, "知識問答")
    assert LINK_TEXTS["ready"] in captions(app) and LINK_NOTE in captions(app)
    box = app.sidebar.checkbox(key="link_plan_summary")
    assert box.value is True and box.help == LINK_NOTE
    app.chat_input[0].set_value("我想拿 5 萬元買 0050").run()
    box.uncheck().run()
    app.chat_input[0].set_value("再問一次").run()
    assert calls[0] == pid and calls[-1] is None and pid not in calls[1:]
    load_config.cache_clear()


def test_sidebar_blocks_client_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """D-214：網址的 pid 是範例客戶檔案時，不論第 2 步是否完成，側欄先說明要用自己的數字，沒有勾選框、不傳 pid。"""
    import shared.entry as entry
    from app import LINK_TEXTS

    from shared.config import load_config

    cfg = load_config()
    cfg.system = "S2"
    cfg.ui.dev_switch = False
    pid = service.create_profile("persona", "plan_xiaoya").profile_id
    assert flow.link_status(pid) == "client"
    flow.complete_scope(pid, True)
    finish_data(pid)
    assert flow.link_status(pid) == "client"
    assert "用自己的數字" in LINK_TEXTS["client"] and "蒐集資料" in LINK_TEXTS["client"]
    calls: list[str | None] = []

    def fake_answer(*args, plan_pid=None, **kwargs):
        """記下 plan_pid。"""
        from shared.schemas import AnswerResult

        calls.append(plan_pid)
        return AnswerResult(text="好", retrieved=[], market_codes=[], market_text="", latency_ms=1, error=None,
                            system="S2", citations=[])

    monkeypatch.setattr(entry, "answer", fake_answer)
    app = _app(pid, "知識問答")
    assert LINK_TEXTS["client"] in [c.value for c in app.sidebar.caption]
    assert not [b for b in app.sidebar.checkbox if b.key == "link_plan_summary"]
    assert app.query_params.get("pid") == pid
    app.chat_input[0].set_value("我想拿 5 萬元買 0050").run()
    assert calls == [None]
    load_config.cache_clear()


def test_prompts_match_spec() -> None:
    """tutor_v2、coach_v2（第 5.2、5.3 節）與 tutor_v3、coach_v3（第 5.5、5.6 節，D-217）和 docs/spec/architecture_profile.md 的原文一字不差（開發規則第 12 條）；設定指向 v3。

    規格檔只留在本機、不在 GitHub 上（使用者於 2026-12-15 決定），檔案不在時跳過。
    """
    from shared.config import PROJECT_ROOT

    settings = co.TurnSettings.from_config()
    assert settings.tutor_prompt_file.endswith("tutor_v3.md") and settings.coach_prompt_file.endswith("coach_v3.md")
    spec_path = PROJECT_ROOT / "docs/spec/architecture_profile.md"
    if not spec_path.exists():
        pytest.skip("docs/spec/architecture_profile.md 不在（只留在本機的規格檔）")
    spec = spec_path.read_text(encoding="utf-8")
    for section, name in (("5.2", "tutor_v2"), ("5.3", "coach_v2"), ("5.5", "tutor_v3"), ("5.6", "coach_v3")):
        block = spec[spec.index(f"### {section} {name}.md 原文"):]
        start = block.index("```text\n") + len("```text\n")
        text = block[start:block.index("\n```", start)] + "\n"
        assert (PROJECT_ROOT / f"system2/prompts/{name}.md").read_text(encoding="utf-8") == text
