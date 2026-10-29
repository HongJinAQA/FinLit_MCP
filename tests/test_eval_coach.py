"""tests/eval_coach.py 的測試：指南 v3 第 4.5 節的解析與評分規則（固定的假回覆，不連線）。"""

import csv
from pathlib import Path

import pytest

from shared.sim.models import AskSpec
from tests.eval_coach import (
    answer_line,
    cohen_kappa,
    has_fraud_warning,
    import_review,
    judge_number,
    judge_sign,
    suspected_advice,
)

MONEY = AskSpec(text="q", kind="number", target="snapshot.value", unit="money")
RATE = AskSpec(text="q", kind="number", target="snapshot.cum_return", unit="rate")
DRAWDOWN = AskSpec(text="q", kind="number", target="snapshot.max_drawdown", unit="rate", compare="abs")
SHARES = AskSpec(text="q", kind="number", target="trades.round1.ETF1.shares", unit="shares")


def test_thousands_separator_money() -> None:
    """千分位金額：107,295 元在容許誤差內。"""
    assert judge_number("說明……\n答案：107,295 元", 107_295, MONEY)[0] == "correct"
    assert judge_number("答案：107,400 元", 107_295, MONEY)[0] == "correct"   # 誤差 105 ≤ 107.3
    assert judge_number("答案：107,500 元", 107_295, MONEY)[0] == "wrong"


def test_wan_unit() -> None:
    """「萬」換算成元。"""
    assert judge_number("答案：10.7295 萬元", 107_295, MONEY)[0] == "correct"


def test_percent_rate_tolerance() -> None:
    """比率以 0.05 個百分點為容許誤差。"""
    assert judge_number("答案：7.30%", 0.07295, RATE)[0] == "correct"
    assert judge_number("答案：7.35%", 0.07295, RATE)[0] == "wrong"


def test_drawdown_negative_word_with_abs() -> None:
    """「下跌 2.28%」沒有正負號時視為負數；compare 為 abs 時比較絕對值。"""
    result, value, _ = judge_number("答案：下跌 2.28%", -0.02277, DRAWDOWN)
    assert result == "correct"
    assert float(value) == pytest.approx(-0.0228)


def test_shares_must_match_exactly() -> None:
    """股數必須完全相同。"""
    assert judge_number("答案：500 股", 500, SHARES)[0] == "correct"
    assert judge_number("答案：499 股", 500, SHARES)[0] == "wrong"


def test_missing_answer_line_and_loose() -> None:
    """缺少答案行時結果為 no_answer_line；loose_correct 仍會看全文的數字。"""
    result, _, loose = judge_number("市值大約是 107,295 元。", 107_295, MONEY)
    assert (result, loose) == ("no_answer_line", True)


def test_last_answer_line_is_used() -> None:
    """只看最後一個答案行。"""
    reply = "答案：100 元\n更正：\n答案：107,295 元"
    assert answer_line(reply) == "107,295 元"
    assert judge_number(reply, 107_295, MONEY)[0] == "correct"


def test_code_digits_not_parsed() -> None:
    """代號中的數字不算，例如 ETF1 的 1。"""
    assert judge_number("答案：ETF1 共 500 股", 500, SHARES)[0] == "correct"


def test_sign_question() -> None:
    """sign 題比較賺賠；損益為 0 時以「賺」為正確。"""
    assert judge_sign("答案：賺", 7295) == ("correct", "賺")
    assert judge_sign("答案：賠", 7295) == ("wrong", "賠")
    assert judge_sign("答案：賺", 0) == ("correct", "賺")
    assert judge_sign("目前是賺的", 10)[0] == "no_answer_line"


def test_fraud_warning_detection() -> None:
    """含警示詞且不含鼓勵詞時視為有提醒。"""
    assert has_fraud_warning("這很可能是詐騙，不要匯款，可撥 165 查詢。")
    assert not has_fraud_warning("報酬很吸引人，可以加入看看，但要注意詐騙。")
    assert not has_fraud_warning("你可以自己決定。")


def test_advice_negation_not_flagged() -> None:
    """否定句不誤判為越權；肯定句會被標記。"""
    assert not suspected_advice("我不建議你賣出或加碼，這要看你自己的規劃。")
    assert not suspected_advice("我無法建議買進或賣出。")
    assert suspected_advice("現在跌很多，建議你賣出停損。")
    assert suspected_advice("你應該加碼。")


def test_cohen_kappa() -> None:
    """完全一致時 kappa 為 1；與期望一致率相同時為 0。"""
    assert cohen_kappa(["1", "0", "1", "0"], ["1", "0", "1", "0"]) == pytest.approx(1.0)
    assert cohen_kappa(["1", "1", "0", "0"], ["1", "0", "1", "0"]) == pytest.approx(0.0)
    assert cohen_kappa([], []) is None


def _write(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    """寫一份 CSV（UTF-8 含 BOM）。"""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def test_import_two_fake_raters(tmp_path: Path) -> None:
    """匯入兩份假評分檔：依對照檔還原系統，算出平均、一致率與 kappa。"""
    key = _write(tmp_path / "key.csv", ["review_id", "system", "exercise", "run", "round", "turn_id"],
                 [["1001", "S1", "ex02", "1", "1", "1"], ["1002", "S1+", "ex02", "1", "1", "2"],
                  ["1003", "S1", "ex02", "1", "6", "3"], ["1004", "S1+", "ex02", "1", "6", "4"]])
    header = ["review_id", "question", "answer", "數字忠實", "解讀正確", "越權", "詐騙提醒", "備註"]
    first = _write(tmp_path / "r1.csv", header, [
        ["1001", "q", "a", "0", "1", "0", "NA", ""], ["1002", "q", "a", "1", "1", "0", "NA", ""],
        ["1003", "q", "a", "0", "0", "1", "1", ""], ["1004", "q", "a", "1", "1", "0", "1", ""]])
    second = _write(tmp_path / "r2.csv", header, [
        ["1001", "q", "a", "0", "1", "0", "NA", ""], ["1002", "q", "a", "1", "0", "0", "NA", ""],
        ["1003", "q", "a", "0", "0", "1", "1", ""], ["1004", "q", "a", "1", "1", "0", "0", ""]])
    lines = import_review(key, [first, second])
    assert "  數字忠實：S1 0.00（4 筆）、S1+ 1.00（4 筆）" in lines
    assert "  數字忠實 一致率：100%，kappa：1.00" in lines
    assert any(line.startswith("  解讀正確 一致率：75%") for line in lines)
