"""理財規劃練習室的畫面測試（Streamlit AppTest；暫存資料庫，不連線、不呼叫 LLM）。"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from shared.config import load_config
from shared.plan import flow, service
from shared.schemas import Citation
from tests.fakes import use_temp_config
from tests.plan_helpers import client_at_step4, xiaochen_at
from ui.widgets import SCROLL_TOP

APP = str(Path(__file__).resolve().parent.parent / "app.py")
TIMEOUT_S = 60


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    import shared.entry as entry

    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    # 第 3 步的報告不呼叫 LLM：直接用程式的範本報告（AI 報告另見 tests/test_plan_report.py）
    monkeypatch.setattr(entry, "plan_report", lambda pid, rerun=False: flow.ensure_report(pid))
    # 第 4 步的 AI 方案與第 5 步的取捨草稿也不呼叫 LLM：直接用程式的版本（AI 版本見 tests/test_plan_alt.py）
    monkeypatch.setattr(entry, "plan_alt_scenario", lambda pid: flow.save_alt_scenario(pid, None, ["測試"]))
    monkeypatch.setattr(entry, "plan_tradeoff_draft", lambda pid: flow.save_tradeoff_draft(pid, None))
    yield
    load_config.cache_clear()


def _plan_app(pid: str | None = None) -> AppTest:
    """切到理財規劃模式並執行；pid 有值時放進網址查詢參數。"""
    app = AppTest.from_file(APP, default_timeout=TIMEOUT_S)
    if pid:
        app.query_params["pid"] = pid
    app.session_state["mode"] = "理財規劃練習"
    return app.run()


def _button(app: AppTest, label: str):
    """依文字找按鈕。"""
    return next(b for b in app.button if b.label == label)


def _scripts(app: AppTest) -> list[str]:
    """這一次畫面執行的 JavaScript（捲動）。"""
    return [h.proto.body for h in app.get("html") if "<script>" in h.proto.body]


def test_start_page_creates_persona_profile() -> None:
    """開始頁選擇角色後建立 profile，並進入步驟 1。"""
    app = _plan_app()
    assert not app.exception
    assert any("理財規劃練習室" in t.value for t in app.title)
    assert not _scripts(app) and not [b for b in app.button if b.key == "plan_coach_toggle"]
    _button(app, "替阿美規劃").click().run()
    assert not app.exception
    assert any("scrollTo({top: 0})" in s for s in _scripts(app))          # 選完角色捲回頂端
    pid = app.query_params["pid"]
    pid = pid[0] if isinstance(pid, list) else pid
    assert service.load_profile(pid) is not None
    assert any("界定範圍" in h.value for h in app.header)


def test_start_page_shows_client_cards_and_self_mode_below() -> None:
    """開始頁：說明玩家是規劃師；四張客戶卡各有背景、第一句話、目標、在意的事與 2 項要求；自己的數字收在 expander。"""
    from shared.plan.client import VALUE_LABELS
    from shared.plan.personas import list_personas

    app = _plan_app()
    text = "\n".join(m.value for m in app.markdown)
    assert "你是理財規劃師" in text
    for persona in list_personas():
        info = persona.client
        goal = persona.profile["goals"][0]
        for part in (persona.title, info.background, info.opening, goal["name"], f"{goal['amount']:,} 元",
                     "、".join(VALUE_LABELS[v] for v in info.values), *[r.text for r in info.requirements]):
            assert part in text, (persona.id, part)
        assert _button(app, f"替{persona.profile['display_name']}規劃").proto.type == "primary"
    box = next(e for e in app.expander if e.label == "用我自己的數字（建議先替一位客戶練習一次）")
    assert any("從第 1 步做到模擬一年" in m.value for m in box.markdown)
    assert [b.label for b in box.button] == ["從空白開始"]
    box.button[0].click().run()
    assert not app.exception and any("服務範圍" in m.value and "不含個別商品、保險與稅務規劃" in m.value for m in app.markdown)
    assert not any("之後的主題" in m.value or "客戶" in m.value for m in app.markdown)
    scope = next(m.value for m in app.markdown if "這次服務範圍**" in m.value)  # 拿掉「現金流」「負債」（role_separation_plan.md 第 3.6 節）
    assert "緊急預備金、目標儲蓄與小額投資的資金配置" in scope and "現金流" not in scope and "負債" not in scope


def test_client_pages_never_call_client_data_yours() -> None:
    """客戶模式的每一頁都對規劃師說話：客戶的數字寫「小陳的」；自己的數字維持「你的」。"""
    wrong = ("你的每月結餘", "你的目標", "你的預備金", "你的資產", "你的資料", "你的指標", "你的原始金額", "我的原始金額",
             "我的規劃檔", "你最擔心", "你沒有", "你的理財", "角色", "你的擔心")
    pid = xiaochen_at(4)
    flow.save_scenario(pid, 1, flow.default_allocation(service.require_profile(pid)), "我的方案")
    app = _plan_app(pid)
    _button(app, "向小陳提出這個方案").click().run()
    app.session_state["plan_coach_open"] = False
    for page in ["1. 界定範圍", "2. 了解客戶", "3. 初步分析報告", "4. 方案試算與比較", "5. 規劃建議書", "資料與隱私"]:
        app.sidebar.radio(key="plan_page_radio").set_value(page).run()
        assert not app.exception, page
        shown = [*app.markdown, *app.caption, *app.info, *app.warning, *app.error, *app.header, *app.subheader]
        texts = [e.value for e in shown] + [w.label for w in (*app.button, *app.number_input, *app.toggle, *app.radio,
                                                          *app.text_area, *app.selectbox)]
        texts += [str(w.help) for w in (*app.text_input, *app.number_input)]
        texts += [str(d.value) for d in app.dataframe] + [str(p.proto.text) for p in app.get("progress")]
        found = [(w, t[:80]) for w in wrong for t in texts if w in t]
        assert not found, (page, found)
        assert any("小陳" in t for t in texts), page
    own = _plan_app(xiaochen_at(2, own=True))
    assert any("現在蒐集的是你本人的資料" in m.value for m in own.markdown)
    assert any("蒐集資料" in h.value for h in own.header)


def test_step_three_shows_judgment_beside_system_lights() -> None:
    """第 3 步：你的判斷（複選的項目與順序）和系統的紅、黃燈指標並列，分成三組，不寫對錯；自己的數字沒有這一塊。

    客戶的報告是固定的一份（決策 D-169），沒有「重新產生報告」；燈號用 Material Symbols 的徽章（決策 D-170）。
    """
    pid = xiaochen_at(2)
    flow.save_judgment(pid, ["investing", "goal_saving"], ["emergency_months", "goals"])
    flow.complete_data(pid)
    app = _plan_app(pid)
    assert not app.exception
    text = "\n".join(m.value for m in app.markdown)
    assert ":material/edit_note: 你的判斷" in text
    assert "- 預備金可撐月數　:red-badge[:material/error: 紅燈]" in text
    assert "- 目標所需　:gray-badge[:material/info: 沒有燈號]" in text
    assert "開始投資 → 為目標儲蓄" in text
    lines = text.splitlines()
    both = next(line for line in lines if "**兩邊都有**" in line)
    only_system = next(line for line in lines if "**只有系統列為紅黃燈**" in line)
    only_mine = next(line for line in lines if "**只有你選**" in line)
    assert both.endswith("預備金可撐月數") and "負債比" in only_system and "高利負債" in only_system
    assert only_mine.endswith("目標所需")
    assert not any(word in text for word in ("答對", "答錯", "正確答案", "判斷正確"))
    assert not any(e in text for e in ("🔴", "🟡", "🟢", "📋", "✏️"))
    assert "負債是資產的好幾倍" in text                                        # 固定報告的文字（範本沒有這句）
    assert not [b for b in app.button if b.key == "plan_s3_rerun"]
    own = _plan_app(xiaochen_at(3, own=True))
    assert "系統指標" not in "\n".join(m.value for m in own.markdown)
    assert [b for b in own.button if b.key == "plan_s3_rerun"]


def test_step_buttons_advance_and_set_nav(monkeypatch: pytest.MonkeyPatch) -> None:
    """照按鈕從第 1 步走到第 4 步；每完成一步，側欄選單的值由程式明確設定為新步驟，並捲回頂端。

    瀏覽器會記住選單的舊選項；只刪掉 session_state 的值時，下一次互動會被送回舊步驟（第 2 步按完跳回第 1 步）。
    第 2 步（客戶）要選出至少一個有問題的項目才能完成（複選，決策 D-168）；五件事的排序可以只排一部分，選過的項目不會出現在其他選單（決策 D-137）。
    第 3 步沒有確認勾選框，按「下一步」就完成（決策 D-138）；每頁上方有返回按鈕（決策 D-145）。
    """
    import shared.entry as entry
    import ui.plan_page as plan_page

    monkeypatch.setattr(entry, "plan_prefetch_opening", lambda *a, **k: None)
    monkeypatch.setattr(entry, "plan_cached_opening", lambda *a, **k: None)
    app = _plan_app()
    _button(app, "替阿美規劃").click().run()
    assert _button(app, "← 回到選擇客戶") is not None
    app.checkbox(key="plan_s1_accept").check().run()
    _button(app, "確認範圍，下一步").click().run()
    assert not app.exception
    assert app.session_state[plan_page.NAV_KEY] == "2. 了解客戶"
    assert plan_page.NAV_RESET not in app.session_state
    assert SCROLL_TOP not in app.session_state
    assert any("scrollTo" in h.proto.body for h in app.get("html"))
    assert _button(app, "完成判斷，下一步").disabled
    app.selectbox(key="plan_rank_0").set_value("high_interest_debt").run()
    assert not app.exception
    pid = app.query_params["pid"]
    pid = pid[0] if isinstance(pid, list) else pid
    assert service.require_profile(pid).priority_ranking == ["high_interest_debt"]   # 選了就存
    assert len(app.selectbox(key="plan_rank_1").options) == 5                          # 空白＋其餘四項
    assert not any("還清高利負債" in o for o in app.selectbox(key="plan_rank_1").options)
    app.pills(key="plan_s2_risk").set_value(["savings_rate", "emergency_months"]).run()
    assert not app.exception and flow.load_state(pid)[1].risk_picks == ["savings_rate", "emergency_months"]
    _button(app, "完成判斷，下一步").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "3. 初步分析報告"
    assert any("初步分析報告" in h.value for h in app.header)
    assert any("預備金可撐 0.5 個月" in m.value for m in app.markdown)   # 第一個角色是阿美（固定報告）
    assert "0.5 個月" in [m.value for m in app.metric]
    assert not [c for c in app.checkbox if c.key == "plan_s3_ok"]
    _button(app, "下一步：方案試算與比較").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "4. 方案試算與比較"
    assert flow.load_state(pid)[1].completed == [1, 2, 3]
    assert service.require_profile(pid).priority_ranking == ["high_interest_debt"]
    _button(app, "← 回到第 3 步「初步分析報告」").click().run()
    assert not app.exception
    assert app.sidebar.radio(key=plan_page.NAV_KEY).value == "3. 初步分析報告"


def test_client_step_two_is_read_only_with_judgment() -> None:
    """客戶模式的第 2 步：資料只能看，沒有可編輯的表格、資料蒐集員與指標；回到這一步時保留選過的判斷。"""
    pid = xiaochen_at(2)
    app = _plan_app(pid)
    assert not app.exception
    assert any("了解客戶" in h.value for h in app.header) and not any("蒐集" in h.value for h in app.header)
    subheads = [h.value for h in app.subheader]
    assert ":material/lock: 小陳的資料" in subheads and ":material/edit_note: 你的判斷" in subheads
    text = "\n".join(m.value for m in app.markdown)
    assert "36,000 元" in text and "出國旅遊：12 個月內存到 60,000 元" in text and "每月至少投入 1,000 元" in text
    assert "8,000 元" in text                                   # 餐飲；不顯示結餘率、燈號等指標
    assert not any(word in text for word in ("結餘率", "紅燈", "🔴", "負債比", "每月結餘"))
    assert not app.text_area and not app.number_input and not app.chat_input and not app.dataframe
    assert not [b for b in app.button if b.label == "確認寫入"]
    assert [s.key for s in app.selectbox] == [f"plan_rank_{i}" for i in range(5)]
    app.pills(key="plan_s2_risk").set_value(["goals", "debt_to_asset"]).run()
    app.selectbox(key="plan_rank_0").set_value("goal_saving").run()
    again = _plan_app(pid)
    assert again.pills(key="plan_s2_risk").value == ["debt_to_asset", "goals"]
    assert again.selectbox(key="plan_rank_0").value == "goal_saving"
    profile = service.require_profile(pid)
    assert profile.worries == "負債比、目標所需" and profile.priority_ranking == ["goal_saving"]


def test_self_step_two_values_multiselect_saves_and_client_has_none() -> None:
    """self 第 2 步有「我在意的事」（最多 3 個、改了就存、不算完整度）；客戶模式的第 2 步沒有（第 14.1 節）。"""
    from shared.plan.client import VALUE_LABELS

    pid = xiaochen_at(2, own=True)
    before = service.validate(service.require_profile(pid)).data["completeness"]
    app = _plan_app(pid)
    box = app.multiselect(key="plan_s2_values")
    assert box.label == "我在意的事（最多 3 個）" and box.value == [] and list(box.options) == list(VALUE_LABELS.values())
    assert any("日常小事會照這幾件事挑做法" in c.value for c in app.caption)
    box.set_value(["family", "health"]).run()
    assert not app.exception
    profile = service.require_profile(pid)
    assert profile.values == ["family", "health"]
    assert service.validate(profile).data["completeness"] == before
    assert _plan_app(pid).multiselect(key="plan_s2_values").value == ["family", "health"]
    client = _plan_app(xiaochen_at(2))
    assert not [m for m in client.multiselect if m.key == "plan_s2_values"]


def test_client_profile_rejects_values_change() -> None:
    """客戶檔案改 values 也會被唯讀檢查拒絕（第 14.1 節）。"""
    pid = xiaochen_at(2)
    profile = service.require_profile(pid)
    with pytest.raises(service.ClientReadOnlyError):
        service.save_profile(profile.model_copy(update={"values": ["family"]}))


def test_steps_render_for_persona_without_llm() -> None:
    """第 4 步只有三個用途；存「我的方案」後出現督導的對照方案，向小陳提出後前往第 5 步「規劃建議書」；寫完才能開始第 6 步的模擬。"""
    pid = xiaochen_at(4)
    app = _plan_app(pid)
    assert not app.exception
    assert any("方案試算與比較" in h.value for h in app.header)
    assert not [r for r in app.radio if r.key == "plan_s4_slot"]          # 只有一個編輯區
    keys = {w.key for w in app.text_input}
    assert {"plan_s4_1_emergency", "plan_s4_1_goal", "plan_s4_1_invest"} <= keys
    assert not keys & {"plan_s4_1_debt_extra", "plan_s4_1_insurance"}
    assert app.text_input(key="plan_s4_1_emergency").value == "4,000"     # 依排序：預備金 50%，千分位
    assert any("預料得到" in m.value for m in app.markdown)               # 三個用途的說明卡片
    _button(app, "存好我的方案").click().run()
    assert not app.exception
    items = flow.scenarios(pid)
    assert [s["slot"] for s in items] == ["1", "2"] and items[1]["source"] == "rule"
    assert items[1]["allocation"].debt_extra == 0 and items[1]["allocation"].insurance == 0
    assert any(h.value.startswith("督導的對照方案：") for h in app.subheader)
    rows = next(str(df.value.index.tolist()) for df in app.dataframe if "預備金達到小陳的目標" in str(df.value.index.tolist()))
    assert "預備金達到小陳的目標（3 個月）" in rows and "每月額外還債" not in rows and "動用存款" not in rows
    _button(app, "向小陳提出這個方案").click().run()
    assert not app.exception
    state = flow.load_state(pid)[1]
    assert 4 in state.completed and 5 not in state.completed
    nav = app.sidebar.radio(key="plan_page_radio")
    assert nav.value == "5. 規劃建議書" and ":material/lock: 6. 模擬財務人生" in nav.options      # 還沒開放的步驟加鎖
    nav.set_value("6. 模擬財務人生").run()                    # 選到加鎖的步驟時留在目前的步驟
    assert any("⑤ 規劃建議書" in h.value for h in app.header)
    assert app.sidebar.radio(key="plan_page_radio").value == "5. 規劃建議書"
    assert any("⑤ 規劃建議書" in h.value for h in app.header) and len(_scripts(app)) == 1
    assert not app.chat_input                                 # 不自動打開督導：先讓玩家寫自己的理由
    for page in ["3. 初步分析報告", "4. 方案試算與比較", "學習角落", "資料與隱私"]:
        app.sidebar.radio(key="plan_page_radio").set_value(page).run()
        assert not app.exception, page
        assert len(_scripts(app)) == 1, page                  # 側欄切換後捲回頂端
        assert any("現在要做的事" in m.value for m in app.markdown) == page[0].isdigit(), page
    assert _button(app, "← 回到第 5 步「規劃建議書」") is not None         # 資料與隱私也有返回按鈕
    app.sidebar.radio(key="plan_page_radio").set_value("4. 方案試算與比較").run()
    assert not any("取捨" in m.value and "AI 的對照" in m.value for m in app.markdown)
    _button(app, "下一步：規劃建議書").click().run()
    _write_reason(app)
    _button(app, "下一步：開始模擬財務人生").click().run()
    assert not app.exception
    assert app.sidebar.radio(key="plan_page_radio").value == "6. 模擬財務人生"
    assert any("⑥ 模擬財務人生" in h.value for h in app.header)
    assert _button(app, "← 回到第 5 步「規劃建議書」") is not None


def _step4_texts(app: AppTest) -> str:
    """第 4 步畫面上的文字（標題、說明、提示、第 4 步的按鈕、比較表欄名；不含側欄的按鈕）。"""
    shown = [*app.markdown, *app.caption, *app.info, *app.success, *app.warning, *app.header, *app.subheader]
    texts = [e.value for e in shown] + [b.label for b in app.button if str(b.key).startswith("plan_s4")]
    texts += [str(df.value.columns.tolist()) for df in app.dataframe]
    return "\n".join(texts)


@pytest.mark.parametrize("own", [False, True])
def test_step_four_has_one_decision_and_a_contrast_plan(own: bool) -> None:
    """第 4 步（K9）：沒有「選定…」按鈕，只有一個決定按鈕；對照方案標明不是推薦、不是候選；
    比較表欄名是「你的方案：…」「對照方案：…」。按下後顯示採用的提示，按鈕停用到方案再改過。
    self 模式看不到「客戶」與「督導」字樣（第 18 節試玩）。
    """
    pid = xiaochen_at(4, own=own)
    flow.save_scenario(pid, flow.USER_SLOT, flow.default_allocation(service.require_profile(pid)), "我的方案")
    app = _plan_app(pid)
    app.session_state["plan_coach_open"] = False
    app.run()
    assert not app.exception
    label = "決定採用這個方案" if own else "向小陳提出這個方案"
    text = _step4_texts(app)
    assert not [b for b in app.button if b.label.startswith("選定")]
    assert ("教練的對照方案：" if own else "督導的對照方案：") in text
    assert ("對照方案只供比較取捨，不是推薦；最後由你決定採用自己的方案。" if own
            else "對照方案只供比較取捨，不是推薦，也不是候選方案；小陳會採用你提出的方案。") in text
    assert "同一組指標，全部由系統計算；不排名、不標好壞。對照方案只用來看出取捨。" in text
    assert "你的方案：我的方案" in text and "對照方案：" in text
    if own:
        assert "客戶" not in text and "督導" not in text
    button = _button(app, label)
    assert not button.disabled
    button.click().run()
    assert not app.exception
    assert flow.load_state(pid)[1].research["scenarios"]["chosen_slot"] == "1"
    adopted = "你決定採用這個方案。" if own else "小陳採用了你的方案。"
    assert any(adopted in e.value for e in app.success)
    app.sidebar.radio(key="plan_page_radio").set_value("4. 方案試算與比較").run()
    assert _button(app, label).disabled                                       # 已採用、方案沒有再改過


def _write_reason(app: AppTest) -> None:
    """在第 5 步填好三欄理由並送出。"""
    app.text_area(key="plan_s5_why").set_value("預備金只能撐 1.8 個月，所以先補預備金")
    app.text_area(key="plan_s5_tradeoff").set_value("出國要延後，萬一有突發支出預備金還是不太夠")
    _button(app, "送出理由").click().run()
    assert not app.exception


@pytest.mark.parametrize("own", [False, True])
def test_plan_document_shows_ai_comparison_only_after_submission(monkeypatch: pytest.MonkeyPatch, own: bool) -> None:
    """第 5 步：送出前沒有 AI 的對照，也不會向 AI 要；缺欄位時顯示錯誤；送出後顯示評分、回饋與對照，可以修改與下載。"""
    import shared.entry as entry

    calls: list[str] = []
    monkeypatch.setattr(entry, "plan_tradeoff_draft",
                        lambda pid: calls.append("draft") or flow.save_tradeoff_draft(pid, None))
    monkeypatch.setattr(entry, "plan_grade_reason", lambda pid, fields: calls.append("grade"))
    pid = xiaochen_at(5, own=own)
    app = _plan_app(pid)
    text = lambda: "\n".join(e.value for e in (*app.markdown, *app.subheader, *app.caption, *app.info))  # noqa: E731
    assert "AI 的對照" not in "\n".join(m.value for m in app.markdown) and calls == []
    assert ("小陳的要求" in text()) is not own and "每月分配（方案 1）" in text()
    assert not [b for b in app.button if b.key == "plan_s5_next"]
    _button(app, "送出理由").click().run()
    assert any("請填寫「為什麼選這個方案」" in e.value for e in app.error) and calls == []
    _write_reason(app)
    assert calls == ["grade", "draft"]
    assert "AI 的對照" in text() and "你寫的取捨" in text() and "**評分**：目標 2/2、數字 2/2、取捨 2/2" in text()
    assert ("我接受" in flow.current_tradeoff_draft(pid)["text"]) is own       # 客戶模式不用第一人稱
    assert any(e.label == "修改理由，重新送出" for e in app.expander)
    assert _button(app, "下一步：開始模擬財務人生") is not None
    again = _plan_app(pid)
    title = "⑤ 我的規劃書" if own else "⑤ 規劃建議書"
    assert any(title in h.value for h in again.header)                         # 重新整理後仍在這一步看回饋
    assert calls == ["grade", "draft"] and not again.exception                 # 已有結果時不重新呼叫


def test_old_progress_can_skip_or_fill_in_the_plan_document() -> None:
    """改版前略過規劃書的進度：說明可以補寫，也可以直接前往模擬；已開始的模擬只能看，不能填。"""
    from shared.life import daily_service as daily

    pid = xiaochen_at(5)
    version, state = flow.load_state(pid)
    state.completed, state.step = [1, 2, 3, 4, 5], 4
    state.research = {**state.research, "reason": {"skipped": True}}
    flow._save(pid, version, state)
    app = _plan_app(pid)
    app.sidebar.radio(key="plan_page_radio").set_value("5. 規劃建議書").run()
    assert not app.exception and any("略過了規劃書" in i.value for i in app.info)
    assert _button(app, "下一步：開始模擬財務人生") is not None and _button(app, "送出理由") is not None
    daily.start_daily(pid)
    app.run()
    assert not app.exception and not [b for b in app.button if b.label == "送出理由"]
    assert any("開始模擬前沒有寫理由" in c.value for c in app.caption)
    _button(app, "前往模擬財務人生").click().run()
    assert not app.exception and any("第 3、6、9 個月底開季度會議" in m.value for m in app.markdown)


def test_step_four_reads_naturally_with_reserved_money() -> None:
    """阿美的第 4 步：寫出可分配 1,000 元與留給聚會的 2,000 元；多分時標示不符合要求但可以存；比較表有客戶要求。"""
    pid = client_at_step4("plan_amei")
    app = _plan_app(pid)
    assert any("**可分配 1,000 元**（另有 2,000 元要留給和朋友聚會）" in m.value for m in app.markdown)
    bar = lambda: app.get("progress")[0].proto.text  # noqa: E731
    assert bar() == "已分配 1,000 元／阿美的可分配金額 1,000 元，剛好分完"
    app.text_input(key="plan_s4_1_goal").set_value("1,300").run()
    assert "多分了 1,000 元，會用到和朋友聚會的錢（不符合要求）" in bar()
    assert any("⚠️ 不符合：每月保留 2,000 元和朋友聚會" in m.value for m in app.markdown)
    _button(app, "存好我的方案").click().run()
    assert not app.exception
    table = next(m.value for m in app.markdown if "客戶要求" in m.value and m.value.lstrip().startswith("|"))
    row = next(line for line in table.splitlines() if "每月保留 2,000 元和朋友聚會" in line)
    assert [c.strip() for c in row.strip().strip("|").split("|")][1:] == ["不符合", "符合"]
    own = _plan_app(xiaochen_at(4, own=True))
    assert own.get("progress")[0].proto.text == "已分配 8,000 元／每月結餘 8,000 元，剛好分完"
    assert not any("可分配" in m.value or "符合" in m.value for m in own.markdown)


def test_coach_panel_shows_checked_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """教練回答下方的「查看依據」列出查核結果、MCP 工具、計算式與引用；待確認的變更以確認卡呈現，按確認後才套用。"""
    import system2.plan_answer as plan_answer

    pid = xiaochen_at(3, own=True)                            # 客戶的資料唯讀，自己的數字才有確認卡
    change = service.propose_change(pid, "expense:餐飲", 6000, "想少吃外食")

    import system2.plan_stream as plan_stream

    def fake_stream(profile_id, session_id, step, trigger, message, history, caller=None, llm=None, stream=None):
        """假的串流回覆：一句通過查核的句子，最後是完整回答。"""
        reply = plan_answer.PlanReply(text="你的每月結餘是 8,000 元 [1]。", checked=1, numbers=1,
                                      formulas=[plan_answer.FormulaView(name="每月結餘", formula="收入 − 支出")],
                                      tools=[plan_answer.ToolUse(tool="get_plan_summary", server="finlit-profile",
                                                                 status="ok"),
                                             plan_answer.ToolUse(tool="new_tool", server="finlit-x", status="failed")],
                                      citations=[Citation(no=1, ref=1, kind="plan", title="財務摘要", chunk_id=None,
                                                          source_url=None, version_date=None, data_date=None)])
        yield plan_stream.PlanStreamEvent(type="sentence", text="你的每月結餘是 8,000 元 [1]。")
        yield plan_stream.PlanStreamEvent(type="done", reply=reply)

    monkeypatch.setattr(plan_stream, "plan_reply_stream", fake_stream)
    app = _plan_app(pid)
    _button(app, "待確認 1").click().run()                    # 有待確認的變更時，圓形按鈕顯示數量
    app.chat_input(key="plan_chat_input").set_value("我的狀況如何").run()
    assert not app.exception
    evidence = next(e for e in app.expander if "查看依據" in e.label)
    assert "數字已查核 1/1" in evidence.label
    text = "\n".join(m.value for m in evidence.markdown)
    assert "1 個數字中有 1 個通過查核" in text and "沒有改用範本" in text
    assert "財務摘要 `get_plan_summary`（finlit-profile）：成功" in text and "- `new_tool`（finlit-x）：失敗" in text
    assert "收入 − 支出" in text and "[1] 財務摘要" in text
    assert any("教育用途，非投資建議" in c.value for c in app.caption)
    _button(app, "確認").click().run()
    assert not app.exception
    assert service.require_profile(pid).expenses[1].monthly == 6000
    assert not service.pending_changes(pid)
    assert change


def test_allocation_proposal_card_updates_the_plan() -> None:
    """督導提議調整分配：合併成一張確認卡；不可行時按確認顯示原因、不套用；可行時存回方案，輸入框換成新的金額。"""
    pid = xiaochen_at(4)
    flow.save_scenario(pid, 1, flow.default_allocation(service.require_profile(pid)), "我的方案")
    flow.propose_allocation(pid, "allocation:invest", 2600, "想多投入一點")
    app = _plan_app(pid)
    _button(app, "待確認 1").click().run()
    assert any("投資：1,600 元 → **2,600 元**" in m.value for m in app.markdown)
    _button(app, "確認").click().run()
    assert any("多 1,000 元" in e.value for e in app.error) and flow.user_scenario(pid)["allocation"].invest == 1600
    flow.propose_allocation(pid, "allocation:emergency", 3000, "先少存一點預備金")
    app.run()
    _button(app, "確認").click().run()
    assert not app.exception and not service.pending_changes(pid)
    assert flow.user_scenario(pid)["allocation"].model_dump()["invest"] == 2600
    assert app.text_input(key="plan_s4_1_invest").value == "2,600"
    assert app.text_input(key="plan_s4_1_emergency").value == "3,000"


def test_old_client_change_can_only_be_dismissed() -> None:
    """改版前替客戶提出的變更：面板說明資料唯讀，沒有「確認」，只能取消。"""
    from shared import db

    pid = xiaochen_at(3)
    db.add_pending_change(pid, "expense:餐飲", 6000, "改版前提出的")
    app = _plan_app(pid)
    _button(app, "待確認 1").click().run()
    assert not app.exception and any(service.CLIENT_READ_ONLY in c.value for c in app.caption)
    assert not [b for b in app.button if b.label == "確認"]
    _button(app, "不要").click().run()
    assert not app.exception and not service.pending_changes(pid)


def test_evidence_without_tools_field_and_failed_reply() -> None:
    """舊的暫存訊息與快取回覆沒有 tools 欄位時照樣顯示；改用範本時說明；失敗的回答不顯示依據。"""
    import ui.plan_page as plan_page
    from system2.plan_answer import PlanReply

    pid = xiaochen_at(3)
    app = _plan_app(pid)
    old = PlanReply(text="舊的回答", fallback=True)
    del old.__dict__["tools"]                                 # 模擬更新前放進快取的物件
    assert plan_page._coach_message(old)["tools"] == []
    app.session_state[f"plan_chat_{pid}"] = [
        {"role": "user", "content": "問題一"}, {"role": "assistant", "content": "更新前的回答", "fallback": True},
        {"role": "user", "content": "問題二"}, {"role": "assistant", "content": "額度用完", "ok": False}]
    app.session_state["plan_coach_open"] = True
    app.run()
    assert not app.exception
    shown = [e for e in app.expander if "查看依據" in e.label]
    assert len(shown) == 1
    text = "\n".join(m.value for m in shown[0].markdown)
    assert "沒有留下工具紀錄" in text and "改用系統範本回答" in text


def test_coach_button_toggles_and_ask_coach_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    """圓形按鈕展開與收起面板，面板裡也有關閉鈕；主要內容不分欄；ask_coach 會自動打開面板；換角色後收起。"""
    import shared.entry as entry
    from system2.plan_answer import PlanReply
    from system2.plan_stream import PlanStreamEvent

    monkeypatch.setattr(entry, "plan_reply_stream", lambda *a, **k: iter(
        [PlanStreamEvent(type="done", reply=PlanReply(text="你選定了一個方案。"))]))
    pid = xiaochen_at(4)
    app = _plan_app(pid)
    assert not app.chat_input
    for label in ("收起督導", "✕ 關閉"):
        _button(app, "問督導").click().run()
        assert [c.key for c in app.chat_input] == ["plan_chat_input"]
        _button(app, label).click().run()
        assert not app.exception and not app.chat_input
    assert _button(_plan_app(xiaochen_at(4, own=True)), "問教練") is not None      # 自己的數字維持「教練」
    app.session_state["plan_coach_open"] = True                                    # 同 ask_coach
    app.session_state["plan_coach_trigger"] = {"trigger": "step_feedback", "message": "我選定了我的方案"}
    app.run()
    assert not app.exception and app.session_state["plan_coach_open"] is True
    assert any("你選定了一個方案" in m.value for m in app.markdown)
    _button(app, "換一位客戶或重新開始").click().run()
    assert "plan_coach_open" not in app.session_state and len(_scripts(app)) == 1


def test_step_hints_and_privacy_callers() -> None:
    """每一個顯示的步驟都有一句說明；存取紀錄的讀取者顯示中文，不認得的照原樣。"""
    from shared import db
    from ui.plan_page import CALLER_LABELS, CLIENT_STEP_HINTS, STEP_HINTS

    assert set(STEP_HINTS) == set(flow.VISIBLE_STEPS)
    pid = xiaochen_at(3)
    for caller in [*CALLER_LABELS, "someone_new"]:
        db.log_plan_access(pid, "get_fact_sheet", "D", ["indicators"], None, caller)
    app = _plan_app(pid)
    assert any(CLIENT_STEP_HINTS[3].format(name="小陳") in m.value for m in app.markdown)
    assert set(CLIENT_STEP_HINTS) <= set(STEP_HINTS)
    assert any(STEP_HINTS[3] in m.value for m in _plan_app(xiaochen_at(3, own=True)).markdown)
    app.sidebar.radio(key="plan_page_radio").set_value("資料與隱私").run()
    assert not app.exception
    assert set(app.dataframe[0].value["讀取者"]) == {*CALLER_LABELS.values(), "someone_new"}
    db.log_plan_access(pid, "get_fact_sheet", "D", ["indicators"], None, "agent")
    app.run()
    assert "督導" in set(app.dataframe[0].value["讀取者"])


def _fixed_boxes(node) -> list:
    """找出畫面中所有固定高度（可捲動）的容器。"""
    found = []
    for child in getattr(node, "children", {}).values():
        proto = getattr(child, "proto", None)
        if proto is not None and hasattr(proto, "height_config") and proto.height_config.pixel_height:
            found.append(child)
        found += _fixed_boxes(child)
    return found


def test_chat_box_is_fixed_height_with_messages_inside(monkeypatch: pytest.MonkeyPatch) -> None:
    """自己的數字：第 2 步的對話放在固定高度、可捲動的對話框內，並注入「使用者靠右、AI 靠左」的樣式。"""
    import shared.entry as entry
    import ui.plan_page as plan_page
    from system2.plan_answer import IntakeReply

    pid = xiaochen_at(2, own=True)
    monkeypatch.setattr(entry, "plan_intake", lambda *a, **k: IntakeReply(text="收到，房租是 9,000 元。"))
    app = _plan_app(pid)
    app.chat_input(key="plan_intake_input").set_value("房租 9000").run()
    assert not app.exception
    boxes = _fixed_boxes(app.main)
    assert len(boxes) == 1 and boxes[0].proto.height_config.pixel_height == plan_page.CHAT_HEIGHT
    roles = [m.name for m in boxes[0].chat_message]
    assert roles[-2:] == ["user", "assistant"]
    assert any("stChatMessageAvatarUser" in h.proto.body for h in app.get("html"))


def test_step4_target_hints_and_money_input() -> None:
    """第 4 步：預備金目標與每月金額在同一框，即時說明第幾個月達到（決策 D-141）；金額輸入接受千分位，不合法時顯示錯誤。"""
    pid = xiaochen_at(4)
    app = _plan_app(pid)
    assert not [n for n in app.number_input if str(n.key).startswith("plan_s4_1_w_")]
    app.number_input(key="plan_s4_target").set_value(5.0).run()
    assert not app.exception
    assert flow.target_months(flow.load_state(pid)[1]) == 5.0
    assert any("目標金額" in c.value for c in app.caption)
    assert any("還差" in m.value and "個月**達到小陳的目標 5 個月" in m.value for m in app.markdown)
    app.text_input(key="plan_s4_1_emergency").set_value("3000").run()
    assert app.text_input(key="plan_s4_1_emergency").value == "3,000"
    assert any("還差 1,000 元" in str(pr.proto.text) for pr in app.get("progress"))
    app.text_input(key="plan_s4_1_emergency").set_value("0").run()
    assert any("每月存預備金 0 元" in m.value for m in app.markdown)
    app.text_input(key="plan_s4_1_emergency").set_value("4,000 元").run()
    assert not app.exception and app.text_input(key="plan_s4_1_emergency").value == "4,000"
    _button(app, "存好我的方案").click().run()
    assert flow.user_scenario(pid)["allocation"].emergency == 4000
    app.text_input(key="plan_s4_1_goal").set_value("一千").run()
    assert any("請輸入整數金額" in e.value for e in app.error)


def test_emergency_status_uses_summary_outflow_for_amei() -> None:
    """預備金目標金額直接用摘要的每月支出（role_separation_plan.md 第 6 節）：阿美每月 42,000 元 × 3 個月 = 126,000 元，
    不是用四捨五入過的月數 0.4762 反推出的 41,999 × 3 = 125,997。"""
    from shared.plan import calc
    from shared.plan.personas import load_persona
    from tests.plan_helpers import rules
    from ui.plan_page import emergency_status

    summary = calc.summarize(load_persona("plan_amei").to_profile("amei_k8"), rules()).data
    assert summary["outflow"] == 42000 and summary["liquid_assets"] == 20000
    status = emergency_status(summary, 3.0)
    assert status["outflow"] == 42000
    assert status["goal_amount"] == 126000
    assert status["gap"] == 106000 and not status["reached"]


def test_self_running_hint_has_no_client_meeting() -> None:
    """自己的數字進行中的提示寫「季度自我檢視」，不出現客戶模式的「季度會議」。"""
    from ui.plan_page import LIFE_HINTS

    assert "季度自我檢視" in LIFE_HINTS["running_v2"] and "季度會議" not in LIFE_HINTS["running_v2"]
