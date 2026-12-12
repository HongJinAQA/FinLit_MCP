"""system2/calc_intent.py 的測試：從學生訊息抽出計算工具的參數（D-119），不連網、不呼叫 LLM。"""

import pytest

from system2.calc_intent import detect_calcs

D7 = "我每個月月底存 5,000 元，年利率 2%、按月複利，存 3 年後本利和大約是多少？"


def test_d7_fv_monthly() -> None:
    """案例一：每月 5,000 元、2%、3 年 → fv_monthly 參數（月底投入不寫 timing）。"""
    assert detect_calcs(D7) == [("fv_monthly", {"payment": 5000, "annual_rate": 0.02, "years": 3})]


@pytest.mark.parametrize("message, args", [
    ("每月月初定期定額 3000 元，年報酬率 6%，存 24 個月會有多少錢？",
     {"payment": 3000, "annual_rate": 0.06, "years": 2, "timing": "begin"}),
    ("每月存 1.5 萬元，年利率 1.5%，10 年後本利和？", {"payment": 15000, "annual_rate": 0.015, "years": 10}),
    ("每個月存 2,000 塊，利率 1.2%，存 18 個月後總共有多少？", {"payment": 2000, "annual_rate": 0.012, "years": 1.5}),
])
def test_fv_monthly_variants(message: str, args: dict) -> None:
    """月初、萬元、塊、以月數表示的期間。"""
    assert detect_calcs(message) == [("fv_monthly", args)]


def test_recovery_gain() -> None:
    """「跌 20% 要漲多少才回本」→ recovery_gain(-0.2)。"""
    assert detect_calcs("跌 20% 之後要漲多少才回本？") == [("recovery_gain", {"drawdown": -0.2})]
    assert detect_calcs("下跌了 50% 要多少漲幅才能回到原點？") == [("recovery_gain", {"drawdown": -0.5})]


@pytest.mark.parametrize("message", [
    "我每月存 5000 元，3 年後想存到 20 萬，需要多少報酬率？",   # 求報酬率，不是期末金額
    "每月存 5,000 元，存 3 年後本利和是多少？",                 # 缺利率
    "重貼現率是多少？",
    "自 2026 年起存款保險最高保額 1,000 萬元，每月利息多少？",
    "跌 20% 是不是很嚴重？",                                    # 沒有問回本
    "定期定額是什麼？",
])
def test_not_detected(message: str) -> None:
    """參數不完整或不是這兩種計算：回傳空清單，交給 Agent 自己判斷。"""
    assert detect_calcs(message) == []
