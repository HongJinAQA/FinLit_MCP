"""理財規劃的資料表、角色與檔案服務（docs/spec/architecture_plan.md 第 6 節；只用暫存的 SQLite）。"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from shared import db
from shared.config import load_config
from shared.plan import service
from shared.plan.personas import draw_event, list_personas, load_persona
from tests.fakes import use_temp_config
from tests.plan_helpers import self_xiaochen, write_profile


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """每個測試使用自己的暫存資料庫與清空的快取。"""
    use_temp_config(monkeypatch, tmp_path)
    service.clear_cache()
    yield
    load_config.cache_clear()


def test_personas_load_and_validate() -> None:
    """四個角色都能載入：數字與目標完整、沒有異常值；擔心的事留給使用者在第 2 步回答（排序可以不排，D-137）。"""
    personas = list_personas()
    assert [p.id for p in personas] == ["plan_amei", "plan_xiaochen", "plan_xiaoya", "plan_zhiming"]
    for persona in personas:
        profile = persona.to_profile("x")
        result = service.validate(profile).data
        assert result["missing_keys"] == ["worries"], persona.id
        assert result["anomalies"] == [], persona.id
        assert len(profile.goals) == 1 and not profile.priority_ranking, persona.id


def test_persona_ids_are_restricted() -> None:
    """角色 id 不能用來讀取資料夾以外的檔案。"""
    for bad in ("../config", "plan_../x", "ex01"):
        with pytest.raises(KeyError):
            load_persona(bad)


def test_persona_numbers_match_spec() -> None:
    """志明與阿美的關鍵數字（第 6.2 節）。"""
    zhiming = service.summary(load_persona("plan_zhiming").to_profile("z")).data
    assert zhiming["surplus"] == 20000
    assert zhiming["emergency_months"] == 2.1429
    amei = service.summary(load_persona("plan_amei").to_profile("a")).data
    assert amei["surplus"] == 3000      # 其中 2,000 元是每月和朋友聚會要用的（決策 D-150）
    assert amei["emergency_months"] == 0.4762


def test_draw_event_is_reproducible() -> None:
    """同樣的 profile 與月份抽到同樣的事件；自己的數字模式沒有事件。"""
    persona = load_persona("plan_xiaochen")
    draws = [draw_event(persona, "p1", m) for m in range(1, 13)]
    assert draws == [draw_event(persona, "p1", m) for m in range(1, 13)]
    assert any(d is not None for d in draws)
    assert draw_event(None, "p1", 1) is None


def test_create_load_and_optimistic_lock() -> None:
    """建立後版本為 0；舊版本儲存會衝突。"""
    assert service.create_profile("persona", "plan_xiaochen").version == 0
    profile = service.create_profile("self")
    assert profile.version == 0
    loaded = service.require_profile(profile.profile_id)
    assert loaded.display_name == "你"
    saved = service.save_profile(loaded.model_copy(update={"goal_invest_monthly": 5000}))
    assert saved.version == 1
    with pytest.raises(service.VersionConflict):
        service.save_profile(loaded.model_copy(update={"goal_invest_monthly": 3000}))
    assert service.require_profile(profile.profile_id).goal_invest_monthly == 5000


def test_persona_consents_raw_but_self_mode_does_not() -> None:
    """練習角色預設同意讀取原始金額；自己的數字預設不同意。"""
    persona = service.create_profile("persona", "plan_amei")
    mine = service.create_profile("self")
    assert service.raw_allowed(persona.profile_id) is True
    assert service.raw_allowed(mine.profile_id) is False
    service.set_consent(mine.profile_id, service.CONSENT_RAW, True)
    assert service.raw_allowed(mine.profile_id) is True
    with pytest.raises(ValueError):
        service.set_consent(mine.profile_id, "anything", True)


def test_summary_is_precomputed_and_cached() -> None:
    """儲存時預先計算，之後讀取命中快取。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    before = service.cache_stats()["hits"]
    assert service.summary(profile).data["surplus"] == 8000
    assert service.cache_stats()["hits"] == before + 1


def test_pending_change_applies_only_after_confirmation() -> None:
    """AI 提出的變更要使用者確認才套用；拒絕則不變（自己的數字才能改）。"""
    pid = self_xiaochen()
    change = service.propose_change(pid, "expense:餐飲", 6000, "使用者說想少吃外食")
    assert service.require_profile(pid).expenses[1].monthly == 8000
    updated = service.decide_change(pid, change, accept=True)
    assert updated.expenses[1].monthly == 6000
    assert service.summary(updated).data["surplus"] == 10000
    second = service.propose_change(pid, "debt:卡債:annual_rate", 0.12, "測試")
    service.decide_change(pid, second, accept=False)
    assert service.require_profile(pid).debts[0].annual_rate == 0.15
    with pytest.raises(KeyError):
        service.decide_change(pid, second, accept=True)
    with pytest.raises(ValueError):
        service.propose_change(pid, "expense:不存在", 1, "x")
    with pytest.raises(ValueError):
        service.propose_change(pid, "profile_id", 1, "x")


@pytest.mark.parametrize("update", [
    {"incomes": []}, {"expenses": []}, {"assets": []}, {"debts": []}, {"goals": []}, {"dependents": 2},
    {"display_name": "別人"}, {"goal_invest_monthly": 1}, {"mode": "self", "persona_id": None},
    {"persona_id": "plan_amei"},
])
def test_client_numbers_and_goals_are_read_only(update: dict) -> None:
    """客戶的檔案只能改排序與擔心的事；數字、目標與身分都不能改，資料庫內容不變（第 1.4 節）。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    with pytest.raises(service.ClientReadOnlyError, match="客戶的資料是唯讀的，不能修改"):
        service.save_profile(profile.model_copy(update={**update, "worries": "高利負債"}))
    assert service.require_profile(profile.profile_id) == profile
    saved = service.save_profile(profile.model_copy(update={"priority_ranking": ["investing"], "worries": "高利負債"}))
    assert saved.priority_ranking == ["investing"] and saved.version == 1


def test_client_read_only_compares_with_database_and_survives_import() -> None:
    """比較對象是資料庫：改版前改過數字的檔案可以繼續用，但不能再改；匯出再匯入後一樣唯讀。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    old = write_profile(profile.model_copy(update={"incomes": [profile.incomes[0].model_copy(
        update={"monthly": 40000})]}))
    assert service.save_profile(old.model_copy(update={"worries": "高利負債"})).incomes[0].monthly == 40000
    imported = service.require_profile(service.import_data(service.export_data(profile.profile_id)))
    assert imported.incomes[0].monthly == 40000
    with pytest.raises(service.ClientReadOnlyError):
        service.save_profile(imported.model_copy(update={"incomes": profile.incomes}))


def test_client_changes_cannot_be_proposed_or_applied() -> None:
    """收支、資產與負債的變更：客戶的檔案不能提出；改版前留下的變更不能確認、只能拒絕。"""
    pid = service.create_profile("persona", "plan_xiaochen").profile_id
    for field in ("income:薪資", "expense:餐飲", "asset:活存", "debt:卡債:balance", "debt:卡債:annual_rate"):
        with pytest.raises(service.ClientReadOnlyError):
            service.propose_change(pid, field, 0, "測試")
    assert not service.pending_changes(pid)
    change = db.add_pending_change(pid, "expense:餐飲", 6000, "改版前提出的")
    with pytest.raises(service.ClientReadOnlyError):
        service.decide_change(pid, change, accept=True)
    assert len(service.pending_changes(pid)) == 1 and service.require_profile(pid).expenses[1].monthly == 8000
    service.decide_change(pid, change, accept=False)
    assert not service.pending_changes(pid)


def test_month_insert_is_idempotent() -> None:
    """同一個冪等鍵重送不重複寫入；不同鍵重送同月份會衝突。"""
    row = db.insert_plan_month("p", 1, "k1", {"a": 1}, {"a": 2}, None, {"cash": 1})
    again = db.insert_plan_month("p", 1, "k1", {"a": 9}, {"a": 9}, None, {"cash": 9})
    assert again["planned"] == row["planned"] == {"a": 1}
    with pytest.raises(db.VersionConflict):
        db.insert_plan_month("p", 1, "k2", {}, {}, None, {})
    assert len(db.list_plan_months("p")) == 1


def test_session_optimistic_lock() -> None:
    """步驟狀態的樂觀鎖。"""
    assert db.save_plan_session("p", {"step": 1}, -1) == 0
    assert db.save_plan_session("p", {"step": 2}, 0) == 1
    with pytest.raises(db.VersionConflict):
        db.save_plan_session("p", {"step": 3}, 0)
    assert db.get_plan_session("p") == (1, {"step": 2})


def test_scenarios_keep_one_per_label() -> None:
    """同一個 label 只保留最新的方案；只有一個 chosen。"""
    a = db.add_plan_scenario("p", "A", {"invest": 1}, {"x": 1})
    db.add_plan_scenario("p", "A", {"invest": 2}, {"x": 2})
    b = db.add_plan_scenario("p", "B", {"invest": 3}, {"x": 3})
    rows = db.list_plan_scenarios("p")
    assert [r["label"] for r in rows] == ["A", "B"]
    assert rows[0]["allocation"] == {"invest": 2}
    db.choose_plan_scenario("p", b)
    assert [r["chosen"] for r in db.list_plan_scenarios("p")] == [False, True]
    with pytest.raises(KeyError):
        db.choose_plan_scenario("p", a)


def test_export_import_and_delete() -> None:
    """匯出再匯入得到新的 profile；刪除會清掉所有理財資料與對話。"""
    profile = service.create_profile("persona", "plan_xiaochen")
    pid = profile.profile_id
    db.save_plan_session(pid, {"step": 3}, -1)
    db.add_plan_scenario(pid, "A", {"invest": 1}, {"x": 1})
    db.log_plan_access(pid, "get_plan_summary", "D", ["summary"], None, "agent")
    db.log_turn({"system": "S2", "session_id": "s", "user_id": pid, "question": "q", "answer": "a",
                 "retrieved_chunks": [], "model": "m", "prompt_version": "plan-v1", "mode": "plan"})
    exported = service.export_data(pid)
    new_pid = service.import_data(exported)
    assert new_pid != pid
    assert service.require_profile(new_pid).display_name == "小陳"
    assert db.get_plan_session(new_pid)[1] == {"step": 3}
    with pytest.raises(ValueError):
        service.import_data({"format": "other"})

    service.delete_all(pid)
    assert service.load_profile(pid) is None
    assert db.list_plan_access(pid) == []
    assert db.list_plan_turns(pid) == []
    assert service.load_profile(new_pid) is not None


def test_purge_old_logs() -> None:
    """超過保存期限的 plan 對話與存取紀錄會被刪除，其他模式的對話不受影響。"""
    db.log_turn({"system": "S2", "session_id": "s", "user_id": "u", "question": "q", "answer": "a",
                 "retrieved_chunks": [], "model": "m", "prompt_version": "v", "mode": "plan"})
    db.log_turn({"system": "S2", "session_id": "s2", "user_id": "u", "question": "q", "answer": "a",
                 "retrieved_chunks": [], "model": "m", "prompt_version": "v", "mode": "qa"})
    db.log_plan_access("u", "t", "D", [], None, "agent")
    future = datetime.now(ZoneInfo("Asia/Taipei")) + timedelta(days=91)
    assert db.purge_plan_logs(90) == 0
    assert db.purge_plan_logs(90, now=future) == 1
    assert db.list_plan_access("u") == []
    assert len(db.list_turns()) == 1


def test_validate_reports_missing_and_anomalies() -> None:
    """空白檔案的完整度為 0；異常值有說明。"""
    blank = service.create_profile("self")
    result = service.validate(blank).data
    assert result["completeness"] == 0.0
    assert len(result["missing"]) == 7          # 排序不算完整度（D-137）
    weird = load_persona("plan_xiaochen").to_profile("w")
    weird.debts[0].annual_rate = 0.5
    weird.debts[1].min_payment = 100
    anomalies = service.validate(weird).data["anomalies"]
    assert any("偏高" in a for a in anomalies)
    assert any("永遠還不完" in a for a in anomalies)
