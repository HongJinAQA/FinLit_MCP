"""客戶模式的教練：客戶資料表、允許清單、預先呼叫與說明（docs/spec/architecture_client.md 第 2.2、2.6 節）。

暫存資料庫、腳本化 FakeLLM；不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from servers import finlit_profile
from servers.plan_common import HIDDEN_AMOUNT
from shared.config import load_config
from shared.plan import capability, flow, service
from shared.plan.personas import list_personas
from system2 import plan_answer
from tests.fakes import use_temp_config
from tests.plan_helpers import xiaochen_at

CLIENTS = ["plan_xiaochen", "plan_amei", "plan_xiaoya", "plan_zhiming"]
INDICATORS = {"savings_rate", "emergency_months", "debt_ratio", "has_high_interest_debt", "asset_mix",
              "debt_service_ratio", "net_worth"}


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫、簽章金鑰；每個測試重設速率限制與斷路器。"""
    use_temp_config(monkeypatch, tmp_path)
    monkeypatch.setenv(capability.SECRET_ENV, "test-secret")
    service.clear_cache()
    plan_answer.reset_guards()
    yield
    plan_answer.reset_guards()
    load_config.cache_clear()


def _sheet(pid: str, levels: list[str], step: int = 3) -> dict:
    """以指定的權限與步驟讀取客戶資料表。"""
    result = finlit_profile.get_fact_sheet(cap=capability.issue(pid, levels, step))
    assert result.status == "ok", result.error
    return result.data


# ---------------------------------------------------------------- 客戶資料表


def test_fact_sheet_has_client_block_and_hides_amounts_without_raw() -> None:
    """客戶的背景、在意的事、要求與目標；沒有 R 時文字中的金額換成「（金額見畫面）」，月數與年齡保留。"""
    pid = service.create_profile("persona", "plan_amei").profile_id
    raw = _sheet(pid, ["D", "R"])["client"]
    assert raw["name"] == "阿美" and raw["values"] == ["朋友", "生活樂趣"]
    assert raw["requirements"][0] == {"id": "friends_budget", "text": "每月保留 2,000 元和朋友聚會"}
    assert raw["goals"] == [{"name": "進修課程", "months": 6}] and "20,000 元" in raw["background"]
    hidden = _sheet(pid, ["D"])["client"]
    assert hidden["requirements"][0]["text"] == f"每月保留 {HIDDEN_AMOUNT}和朋友聚會"
    assert hidden["goals"] == raw["goals"] and hidden["values"] == raw["values"]
    for persona in list_personas():
        text = json.dumps(_sheet(service.create_profile("persona", persona.id).profile_id, ["D"]), ensure_ascii=False)
        assert not any(f"{r.amount:,}" in text for r in persona.client.requirements if r.amount), persona.id
        assert ",000" not in text and HIDDEN_AMOUNT in text, persona.id
    xiaoya = _sheet(service.create_profile("persona", "plan_xiaoya").profile_id, ["D"])["client"]
    assert xiaoya["requirements"][0]["text"].startswith("12 個月內")


def test_fact_sheet_without_client_block_in_self_mode() -> None:
    """自己的數字沒有 client 欄位，內容和以前一樣。"""
    data = _sheet(xiaochen_at(3, own=True), ["D", "R"])
    assert "client" not in data and INDICATORS <= set(data)


def test_fact_sheet_has_no_indicators_before_the_planner_judges() -> None:
    """客戶模式第 1、2 步的憑證讀不到指標（含有 R 時）；第 3 步起才有。自己的數字不受影響。"""
    pid = xiaochen_at(2)
    for step in (1, 2):
        assert not INDICATORS & set(_sheet(pid, ["D"], step))
        raw = _sheet(pid, ["D", "R"], step)
        assert not INDICATORS & set(raw) and raw["monthly_income"] == 36000 and "client" in raw
    assert INDICATORS <= set(_sheet(pid, ["D", "R"], 3))
    assert INDICATORS <= set(_sheet(xiaochen_at(2, own=True), ["D", "R"], 2))
