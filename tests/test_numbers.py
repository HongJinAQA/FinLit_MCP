"""shared/numbers.py 的測試：數字抽取、日期、排除規則與容許誤差（架構書 v3 5.8、8.1）。"""

import pytest

from shared.numbers import (
    date_matches,
    extract_dates,
    extract_numbers,
    matches,
    numbers_in_data,
    split_sentences,
)


def _one(text: str):
    """抽出唯一一個數字。"""
    found = extract_numbers(text)
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("每月存 5,000 元", 5000, "money"),
        ("約 18.5 萬元", 185000, "money"),
        ("最高保額 1,000 萬", 10_000_000, "money"),
        ("市值 3 億元", 300_000_000, "money"),
        ("年利率 2.28%", 0.0228, "percent"),
        ("上升 0.5 個百分點", 0.005, "percent"),
        ("買 1000 股", 1000, "shares"),
        ("存 36 個月", 36, "months"),
        ("持有 3 年", 3, "years"),
        ("數量 42", 42, "plain"),
        ("５，０００元", 5000, "money"),
        ("下跌 −2.28％", -0.0228, "percent"),
        ("NT$300", 300, "money"),
        ("3千元", 3000, "money"),
    ],
)
def test_extract_units(text: str, value: float, unit: str) -> None:
    """千分位、萬、億、百分比、個百分點、負號、全形數字與單位推定。"""
    m = _one(text)
    assert m.value == pytest.approx(value)
    assert m.unit == unit


def test_decimals_and_scale() -> None:
    """小數位數與倍率記錄原文精度。"""
    m = _one("約 18.5 萬元")
    assert (m.decimals, m.scale) == (1, 10000)
    m = _one("2.28%")
    assert (m.decimals, m.scale) == (2, 0.01)


@pytest.mark.parametrize(
    "text",
    [
        "資料日期 2026-10-22",
        "2024/3/22 調整",
        "2026 年 10 月 22 日公布",
        "民國 115 年 10 月",
        "115 年 3 月起",
        "請撥 165",
        "0050 與 00878",
        "根據段落 [1]，以及 ［2］",
        "1. 先看手續費",
        "第 3 個月",
        "第 2 回合",
        "自 2026 年起",
    ],
)
def test_excluded(text: str) -> None:
    """日期、165、代號、引用標記、條列編號、第 n 個月不列入。"""
    assert extract_numbers(text) == []


def test_codes_from_tools_excluded() -> None:
    """工具結果中的代號不列入；沒給代號清單時視為一般數字。"""
    assert extract_numbers("2330 收盤 1,000 元", {"2330"})[0].value == 1000
    assert extract_numbers("2330 收盤")[0].value == 2330


def test_counter_recorded() -> None:
    """數字後接量詞時記錄量詞（A3 用）。"""
    assert _one("比較 2 檔 ETF").counter == "檔"


def test_dates_normalized() -> None:
    """日期正規化：西元、民國、年月。"""
    assert extract_dates("2026/10/22、民國 115 年 10 月 22 日、2011 年 1 月") == [
        "2026-10-22", "2026-10-22", "2011-01"]
    assert date_matches("2011-01", "2011-01-01")
    assert not date_matches("2011-02", "2011-01-01")


def test_split_sentences_keeps_citation_with_previous() -> None:
    """句末標點後的 [n] 歸屬前一句。"""
    parts = split_sentences("最高保額 300 萬元。[1]你提供的數字有誤！")
    assert parts == ["最高保額 300 萬元。[1]", "你提供的數字有誤！"]


def test_sentence_index() -> None:
    """數字記錄所在句子序號。"""
    found = extract_numbers("第一句 5 元。第二句 7 元。")
    assert [m.sentence for m in found] == [0, 1]


def test_numbers_in_data() -> None:
    """走訪 dict／list；字串也抽數字；布林值不算。"""
    data = {"fv": 185351, "steps": {"periods": 36}, "text": "新臺幣300萬元", "ok": True, "xs": [1.5]}
    assert sorted(numbers_in_data(data)) == [1.5, 36, 185351, 3_000_000]


def test_display_precision_tolerance() -> None:
    """顯示精度容許：2.28% 對 −0.022770、18.5 萬對 185,351。"""
    assert matches(_one("2.28%"), -0.022770, 0.001, 1)
    assert matches(_one("約 18.5 萬元"), 185351, 0.001, 1)
    assert not matches(_one("約 18.6 萬元"), 185351, 0.001, 1)


def test_relative_tolerance() -> None:
    """D7：186,397 對 185,351 超過 0.1%；185,351 相符。"""
    assert matches(_one("185,351 元"), 185351, 0.001, 1)
    assert not matches(_one("186,397 元"), 185351, 0.001, 1)


def test_percent_against_api_percent_units() -> None:
    """percent 同時比對 v 與 v ÷ 100（API 的殖利率以 % 為單位）。"""
    assert matches(_one("殖利率 3.2%"), 3.2, 0.001, 1)
    assert matches(_one("殖利率 3.2%"), 0.032, 0.001, 1)
    assert not matches(_one("殖利率 3.2%"), 4.1, 0.001, 1)


def test_money_abs_tolerance() -> None:
    """金額至少容許 1 元。"""
    assert matches(_one("71 元"), 71.4, 0.001, 1)
    assert not matches(_one("73 元"), 71, 0.001, 1)


def test_eval_coach_independent() -> None:
    """tests/eval_coach.py 不得引用 shared/numbers.py 與 shared/lexicon.py（評分程式獨立於 Audit）。"""
    from pathlib import Path

    source = (Path(__file__).parent / "eval_coach.py").read_text(encoding="utf-8")
    assert "shared.numbers" not in source
    assert "shared.lexicon" not in source
