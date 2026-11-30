"""shared/sim/history.py 與 scripts/import_history.py 的測試：只用 tests/fixtures/history 與暫存的 SQLite 檔。"""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

import scripts.import_history as import_history
from shared import db
from shared.config import load_config
from shared.sim.history import (
    HistoryFormatError,
    MarketData,
    month_add,
    read_history_csv,
    validate_history,
)
from shared.sim.models import PriceRow

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "history"


@pytest.fixture
def db_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰，並把資料庫換成暫存檔；回傳該檔案路徑。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    path = tmp_path / "test.db"
    cfg = load_config()
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"db": str(path)})})
    monkeypatch.setattr(db, "load_config", lambda: cfg)
    yield path
    load_config.cache_clear()


@pytest.fixture
def broken_dir(tmp_path: Path) -> Path:
    """複製一份假資料到暫存資料夾，讓測試修改後再匯入。"""
    target = tmp_path / "history"
    shutil.copytree(FIXTURES, target)
    return target


def _edit(path: Path, old: str, new: str) -> None:
    """把 CSV 中的 old 換成 new；old 必須存在。"""
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _history_is_empty() -> bool:
    """hist_* 四張表都沒有資料時回傳 True。"""
    return db.load_history() == ([], [], [], [])


def test_fixtures_pass_validation() -> None:
    """假資料可以讀取，且沒有任何驗證問題。"""
    instruments, prices, dividends, _ = read_history_csv(FIXTURES)
    assert [i.code for i in instruments] == ["ETF1", "STK1", "BOND1", "IDX1", "CASH"]
    assert len(prices) == 16
    assert validate_history(instruments, prices, dividends) == []


def test_import_fixtures_round_trip(db_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """匯入假資料成功，load_history() 讀回相同內容；重複匯入是覆蓋而不是累加。"""
    assert import_history.main(["--dir", str(FIXTURES)]) == 0
    assert "標的 5 筆、價格 16 筆、股利 1 筆、分割 0 筆" in capsys.readouterr().out
    assert import_history.main(["--dir", str(FIXTURES)]) == 0

    instruments, prices, dividends, _ = db.load_history()
    expected = read_history_csv(FIXTURES)
    assert sorted(instruments, key=lambda i: i.code) == sorted(expected[0], key=lambda i: i.code)
    assert sorted(prices, key=lambda p: (p.code, p.month)) == sorted(
        expected[1], key=lambda p: (p.code, p.month)
    )
    assert dividends == expected[2]

    market = MarketData.from_db()
    assert market.price("ETF1", "2024-03") == 110.0
    assert market.dividend("ETF1", "2024-03") == 2.0
    assert market.instrument("IDX1").tradable is False


def test_missing_month_fails_and_writes_nothing(
    db_path: Path, broken_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ETF1 缺 2024-02 的價格時驗證失敗、結束碼非零，資料庫維持空的。"""
    _edit(broken_dir / "prices.csv", "2024-02,ETF1,90,fixture\n", "")
    assert import_history.main(["--dir", str(broken_dir)]) == 1
    assert "ETF1 缺少 2024-02 的價格" in capsys.readouterr().err
    assert _history_is_empty()


def test_failed_import_keeps_previous_data(db_path: Path, broken_dir: Path) -> None:
    """已有資料時，驗證失敗的匯入不會清空或改動原本的資料。"""
    assert import_history.main(["--dir", str(FIXTURES)]) == 0
    before = db.load_history()
    _edit(broken_dir / "prices.csv", "2024-04,STK1,55,", "2024-04,STK1,-55,")
    assert import_history.main(["--dir", str(broken_dir)]) == 1
    assert db.load_history() == before


def test_negative_price_fails_and_writes_nothing(
    db_path: Path, broken_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """負價格驗證失敗，不寫入資料庫。"""
    _edit(broken_dir / "prices.csv", "2024-03,STK1,45,", "2024-03,STK1,-45,")
    assert import_history.main(["--dir", str(broken_dir)]) == 1
    assert "STK1 在 2024-03 的價格必須大於 0" in capsys.readouterr().err
    assert _history_is_empty()


def test_dividend_with_unknown_code_fails(
    db_path: Path, broken_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """dividends 的代號不在 instruments 時驗證失敗，不寫入資料庫。"""
    _edit(broken_dir / "dividends.csv", "2024-03,ETF1,2.0", "2024-03,XXX9,2.0")
    assert import_history.main(["--dir", str(broken_dir)]) == 1
    assert "dividends：代號 XXX9 不在 instruments 中" in capsys.readouterr().err
    assert _history_is_empty()


def test_bad_month_format_fails_with_line_number(
    db_path: Path, broken_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """月份格式錯誤時列出檔名與行號，不寫入資料庫。"""
    _edit(broken_dir / "prices.csv", "2024-01,STK1,50,", "2024/01,STK1,50,")
    assert import_history.main(["--dir", str(broken_dir)]) == 1
    assert "prices.csv 第 6 行：月份格式錯誤" in capsys.readouterr().err
    assert _history_is_empty()


def test_read_collects_all_format_problems(broken_dir: Path) -> None:
    """多個格式問題一次全部列出，而不是遇到第一個就停止。"""
    _edit(broken_dir / "prices.csv", "2024-02,STK1,60,", "2024-13,STK1,abc,")
    _edit(broken_dir / "instruments.csv", "STK1,測試股票,stock,TWSE,1", "STK1,測試股票,fund,TWSE,2")
    (broken_dir / "dividends.csv").write_text("month,code\n2024-03,ETF1\n", encoding="utf-8")

    with pytest.raises(HistoryFormatError) as info:
        read_history_csv(broken_dir)
    problems = info.value.problems
    assert any("instruments.csv 第 3 行" in p and "type 不合法" in p and "tradable" in p for p in problems)
    assert any("prices.csv 第 7 行" in p and "月份格式錯誤" in p and "close 不是數字" in p for p in problems)
    assert any("dividends.csv：缺少欄位 cash_dividend" in p for p in problems)


def test_reads_utf8_bom(broken_dir: Path) -> None:
    """Excel 存出的 UTF-8 BOM 檔案也能讀取。"""
    path = broken_dir / "instruments.csv"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    instruments, _, _, _ = read_history_csv(broken_dir)
    assert instruments[0].code == "ETF1"


def test_validate_reports_every_missing_month_and_duplicates() -> None:
    """缺好幾個月時每個月都列出；重複的 (month, code) 也列出；不可交易的指數與 cash 不要求價格。"""
    instruments, prices, dividends, _ = read_history_csv(FIXTURES)
    kept = [p for p in prices if not (p.code in ("STK1", "IDX1") and p.month in ("2024-02", "2024-03"))]
    kept.append(PriceRow(month="2024-01", code="ETF1", close=100, source="dup"))
    problems = validate_history(instruments, kept, dividends)
    assert "prices：可交易標的 STK1 缺少 2024-02 的價格" in problems
    assert "prices：可交易標的 STK1 缺少 2024-03 的價格" in problems
    assert "prices：ETF1 在 2024-01 有重複的價格" in problems
    assert not any("IDX1" in p or "CASH" in p for p in problems)
    assert len(problems) == 3


def test_market_data_lookups() -> None:
    """price、dividend、instrument、months 的行為；CASH 價格恆為 1.0。"""
    market = MarketData.from_csv(FIXTURES)
    assert market.months() == ["2024-01", "2024-02", "2024-03", "2024-04"]
    assert market.price("ETF1", "2024-01") == 100.0
    assert market.price("STK1", "2024-04") == 55.0
    assert market.price("CASH", "2024-02") == 1.0
    assert market.price("CASH", "2030-01") == 1.0
    assert market.dividend("ETF1", "2024-03") == 2.0
    assert market.dividend("ETF1", "2024-02") == 0.0
    assert market.dividend("STK1", "2024-03") == 0.0
    assert market.instrument("BOND1").type == "bond_etf"
    with pytest.raises(KeyError, match="ETF1 在 2024-05"):
        market.price("ETF1", "2024-05")
    with pytest.raises(KeyError, match="NOPE"):
        market.instrument("NOPE")


def test_cash_price_without_instruments_row() -> None:
    """instruments 沒有 CASH 這一列時，CASH 的價格仍為 1.0。"""
    assert MarketData([], [], []).price("CASH", "2024-01") == 1.0


def test_month_add() -> None:
    """跨年與負數月份都正確；格式錯誤丟出 ValueError。"""
    assert month_add("2024-11", 3) == "2025-02"
    assert month_add("2024-01", 0) == "2024-01"
    assert month_add("2024-01", -1) == "2023-12"
    assert month_add("2024-12", 1) == "2025-01"
    assert month_add("2024-03", 24) == "2026-03"
    with pytest.raises(ValueError):
        month_add("2024-1", 1)


SPLIT_FIXTURES = FIXTURES.parent / "history_split"


def test_case_d_split_import_succeeds(db_path: Path) -> None:
    """案例 D：2024-02 一拆四，26 × 4 ÷ 100 − 1 = +4%，跳動檢查通過並寫入 hist_splits。"""
    assert import_history.main(["--dir", str(SPLIT_FIXTURES)]) == 0
    splits = db.load_history()[3]
    assert [(s.month, s.code, s.ratio) for s in splits] == [("2024-02", "ETF1", 4)]
    assert MarketData.from_db().split("ETF1", "2024-02") == 4
    assert MarketData.from_db().split("ETF1", "2024-03") == 1


def test_case_d_without_split_row_fails(
    db_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """刪除分割紀錄後，2024-02 變動 −74% 被視為疑似未登錄的分割，驗證失敗且不寫入。"""
    target = tmp_path / "no_split"
    shutil.copytree(SPLIT_FIXTURES, target)
    (target / "splits.csv").write_text("month,code,ratio,note\n", encoding="utf-8")
    assert import_history.main(["--dir", str(target)]) == 1
    err = capsys.readouterr().err
    assert "疑似未登錄的分割或資料錯誤：ETF1、2024-02、變動 -74%" in err
    assert _history_is_empty()


def test_allow_jump_skips_confirmed_change(db_path: Path, tmp_path: Path) -> None:
    """--allow-jump 代號:YYYY-MM 可排除已確認無誤的大幅波動。"""
    target = tmp_path / "no_split"
    shutil.copytree(SPLIT_FIXTURES, target)
    (target / "splits.csv").unlink()
    assert import_history.main(["--dir", str(target), "--allow-jump", "ETF1:2024-02"]) == 0


def test_bad_split_ratio_fails(db_path: Path, tmp_path: Path) -> None:
    """ratio 必須是大於等於 2 的整數。"""
    target = tmp_path / "bad_ratio"
    shutil.copytree(SPLIT_FIXTURES, target)
    _edit(target / "splits.csv", "ETF1,4,", "ETF1,1.5,")
    assert import_history.main(["--dir", str(target)]) == 1
    assert _history_is_empty()
