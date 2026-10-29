"""shared/sim/exercises.py 的驗證與顯示轉換測試（指南 v3 第 4.3 節、第 6.2 節第 4 項）。"""

from pathlib import Path

import pytest

from shared.sim.exercises import (
    ExerciseError,
    display_month,
    display_name,
    read_exercise,
    validate_exercise,
)
from tests.sim_helpers import fixture_exercise, fixture_market

MARKET = fixture_market()


def _blind(**overrides: object):
    """回傳盲測版的測試練習：ETF1 → ETF A、STK1 → 股票 B。"""
    data: dict[str, object] = {
        "blind": True,
        "aliases": {"ETF1": "ETF A", "STK1": "股票 B"},
        "instruments": ["ETF1", "STK1", "CASH"],
        "start_month": None,
        "start_month_options": ["2024-01"],
        "rounds": 4,
    }
    data.update(overrides)
    return fixture_exercise(**data)


def test_blind_exercise_passes() -> None:
    """代稱齊全、文字不含真實資訊、起始月份有連續 4 個月資料時通過。"""
    assert validate_exercise(_blind(), MARKET) == []


def test_missing_and_duplicate_alias() -> None:
    """每個非現金標的都要有代稱，代稱不可重複。"""
    problems = validate_exercise(_blind(aliases={"ETF1": "ETF A"}))
    assert any("STK1 沒有代稱" in p for p in problems)
    problems = validate_exercise(_blind(aliases={"ETF1": "ETF A", "STK1": "ETF A"}))
    assert any("代稱重複" in p for p in problems)


def test_intro_with_year_or_code_fails() -> None:
    """intro 含「2024」或「ETF1」時驗證失敗，並列出全部問題。"""
    problems = validate_exercise(_blind(intro="2024 年你買了 ETF1"))
    assert any("年份「2024」" in p for p in problems)
    assert any("「ETF1」" in p for p in problems)


def test_real_name_detected_with_market() -> None:
    """提供行情時，文字中的真實名稱也會被找出來。"""
    name = MARKET.instrument("ETF1").name
    problems = validate_exercise(_blind(intro=f"本練習使用{name}"), MARKET)
    assert any(name in p for p in problems)


def test_start_option_without_enough_months() -> None:
    """起始月份選項沒有連續 rounds 個月的價格時驗證失敗。"""
    problems = validate_exercise(_blind(start_month_options=["2024-02"]), MARKET)
    assert any("2024-05" in p for p in problems)


def test_read_exercise_raises_with_all_problems(tmp_path: Path) -> None:
    """YAML 有問題時 read_exercise 丟出 ExerciseError，problems 列出全部問題。"""
    path = tmp_path / "bad.yaml"
    path.write_text(
        "id: bad\ntitle: 壞掉的練習\nlearning_goals: [2024 年的觀念]\ninitial_cash: 1000\n"
        "start_month_options: ['2024-01']\nrounds: 2\ninstruments: [ETF1, CASH]\n"
        "blind: true\naliases: {}\nintro: 買 ETF1\n",
        encoding="utf-8",
    )
    with pytest.raises(ExerciseError) as info:
        read_exercise(path)
    assert len(info.value.problems) == 3


def test_display_helpers() -> None:
    """盲測顯示代稱與「第 n 個月」；現金顯示「現金」；非盲測顯示代號與名稱。"""
    blind = _blind()
    assert display_name(blind, "ETF1") == "ETF A"
    assert display_name(blind, "CASH") == "現金"
    assert display_month(3) == "第 3 個月"
    open_exercise = fixture_exercise()
    assert display_name(open_exercise, "ETF1", MARKET) == f"ETF1 {MARKET.instrument('ETF1').name}"


def test_amount_digits_not_treated_as_year() -> None:
    """金額中的數字（例如 102020 元、120000 元）不算年份。"""
    assert validate_exercise(_blind(intro="你有 102020 元，目標 120000 元")) == []
