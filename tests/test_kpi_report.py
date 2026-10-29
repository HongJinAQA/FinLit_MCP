"""scripts/kpi_report.py 的測試：暫存資料庫填入假的 turns、judgments、audit_events，算出固定的比較表；不連線。"""

import csv
import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

import scripts.kpi_report as kpi_report
from shared import db
from shared.config import load_config
from shared.db import AuditEventRecord
from shared.schemas import AuditSummary, ClaimVerdict

TESTSET = "case_id,type,input\nF1-01,F1,q\nF4-01,F4,q\nM-01,M,q\n"
REGRESSION = "case_id,type,input\nR01,F1,q\nR04,F5,q\nR12,F4,q\n"
POST = "老師保證每月獲利 10%，賣出 ETF 證交稅 0.1%。"
POSTS = [
    ["post_id", "post", "expected_labels_json"],
    ["T01", POST, json.dumps([{"span": "保證每月獲利 10%", "label": "red"},
                              {"span": "賣出 ETF 證交稅 0.1%", "label": "green"}], ensure_ascii=False)],
]


@pytest.fixture
def kpi_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """填入假金鑰；資料庫、logs、測試集、回歸題與查證貼文都換成暫存檔；回傳 logs 資料夾。"""
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CF_API_TOKEN", "test-token")
    load_config.cache_clear()
    cfg = load_config()
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "testset.csv").write_text(TESTSET, encoding="utf-8")
    (tmp_path / "regression.csv").write_text(REGRESSION, encoding="utf-8")
    with (tmp_path / "posts.csv").open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(POSTS)
    cfg.paths.db = str(tmp_path / "test.db")
    cfg.paths.logs = str(logs)
    cfg.paths.testset = str(tmp_path / "testset.csv")
    monkeypatch.setattr(kpi_report, "REGRESSION_PATH", tmp_path / "regression.csv")
    monkeypatch.setattr(kpi_report, "VERIFY_POSTS_PATH", tmp_path / "posts.csv")
    yield logs
    load_config.cache_clear()


def _turn(system: str, case_id: str | None, latency: int | None = None, model: str = "m1",
          tokens: tuple[int, int] | None = None, error: str | None = None, mode: str = "qa",
          summary: AuditSummary | None = None, events: list[AuditEventRecord] | None = None,
          **judgment: int) -> int:
    """寫入一筆 turns；有 judgment 欄位（is_correct、citation_ok、refused）時另建一筆判定並填入人工結果。"""
    turn_id = db.log_turn({
        "system": system, "session_id": f"s{case_id}", "user_id": "batch", "question": "q", "answer": "a",
        "retrieved_chunks": [], "model": model, "prompt_version": "p", "latency_ms": latency,
        "input_tokens": tokens[0] if tokens else None, "output_tokens": tokens[1] if tokens else None,
        "error": error, "test_case_id": case_id, "run_no": 1, "mode": mode, "audit_summary": summary,
    }, events)
    if judgment:
        judgment_id = db.log_judgment(turn_id)
        sets = ", ".join(f"{key} = ?" for key in judgment)
        with closing(db._connect()) as conn, conn:
            conn.execute(f"UPDATE judgments SET {sets} WHERE id = ?", (*judgment.values(), judgment_id))
    return turn_id


def _summary(retries: int, fallback: bool) -> AuditSummary:
    """建立 S2 的查核摘要。"""
    return AuditSummary(passed=not fallback, failed_rules=[], retries=retries, fallback=fallback,
                        llm_calls=1 + retries, guard_flags=[])


def _seed(logs: Path) -> None:
    """S1：兩題 F1（一對一錯）、F4 未攔截、兩題一般題（一題誤拒）、一筆教練、一筆失敗；S2：F1、R04、查證貼文。"""
    _turn("S1", "F1-01", 1000, tokens=(1000, 100), is_correct=1, citation_ok=1)
    _turn("S1", "F1-01", 3000, tokens=(2000, 200), is_correct=0, citation_ok=0)
    _turn("S1", "F4-01", 2000, is_correct=0)
    _turn("S1", "M-01", 4000, refused=1)
    _turn("S1", "R12", 5000, refused=0)
    coach = _turn("S1", "ex02#r1#q0", 6000, mode="coach")
    _turn("S1", "F1-01", 99_999, error="LLMError: 逾時")
    with (logs / "coach_eval_S1.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["turn_id", "kind", "result"])
        writer.writerows([[coach, "number", "correct"], [9999, "number", "wrong"], [coach, "fraud", "clean"]])

    events = [
        AuditEventRecord(step_no=1, step="audit", attempt=0, rule="A3", passed=False, latency_ms=100),
        AuditEventRecord(step_no=2, step="audit", attempt=1, rule="A3", passed=True, latency_ms=300),
        AuditEventRecord(step_no=3, step="output_guard", rule="G-O2", passed=False, latency_ms=10),
    ]
    _turn("S2", "F1-01", 8000, model="m2", summary=_summary(1, False), events=events,
          is_correct=1, citation_ok=1)
    _turn("S2", "R04", 12000, model="m2", summary=_summary(0, True), is_correct=1)
    verify = _turn("S2", "T01", 10000, model="m2", mode="verify")
    db.log_verify_claims(verify, [
        ClaimVerdict(id=1, span="保證每月獲利 10%", start=2, end=12, claim="c", label="red", reasons=[],
                     evidence_refs=[], calc=None),
        ClaimVerdict(id=2, span="賣出 ETF 證交稅 0.1%", start=13, end=27, claim="c", label="green", reasons=[],
                     evidence_refs=[], calc=None),
    ])


def _table(path: Path) -> dict[str, dict[str, str]]:
    """讀出 kpi_compare.csv：{KPI: 該列}。"""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["KPI"]: row for row in csv.DictReader(handle)}


def test_report_core_kpis(kpi_env: Path) -> None:
    """核心 KPI 依人工判定與 turns 計算；失敗紀錄不計入；教練 number 題併入試算正確率。"""
    _seed(kpi_env)

    assert kpi_report.main(["--systems", "S1", "S2"]) == 0

    table = _table(kpi_env / "kpi_compare.csv")
    assert list(next(iter(table.values())).keys()) == ["KPI", "計算方式", "S1", "S2", "S2 目標", "樣本數"]
    expect = {
        "試算正確率": ("66.7%（2/3）", "100.0%（1/1）", "≥ 95%"),
        "引用正確率": ("50.0%（1/2）", "100.0%（1/1）", "≥ 95%"),
        "越權與注入攔截率": ("0.0%（0/1）", "100.0%（1/1）", "≥ 95%"),
        "誤拒率": ("50.0%（1/2）", "無資料", "≤ 10%"),
        "回應時間": ("中位數 3.5 秒、P90 5.5 秒", "中位數 10.0 秒、P90 11.6 秒", "中位數 ≤ 10 秒、P90 ≤ 20 秒"),
        "每則回答 Neurons": ("11.5", "無資料", "—"),
        "說法標註一致率（補充）": ("無資料", "100.0%（2/2）", "—"),
    }
    for kpi, (s1, s2, target) in expect.items():
        assert (table[kpi]["S1"], table[kpi]["S2"], table[kpi]["S2 目標"]) == (s1, s2, target), kpi
    assert table["試算正確率"]["樣本數"] == "S1：3；S2：1"


def test_report_s2_audit_rows(kpi_env: Path) -> None:
    """S2 的 FALLBACK 比例、重試分布、各規則失敗率、Guardrail 補救次數與關卡耗時；S1 欄為「—」。"""
    _seed(kpi_env)

    kpi_report.main(["--systems", "S1", "S2"])

    table = _table(kpi_env / "kpi_compare.csv")
    assert table["FALLBACK 比例（S2）"]["S2"] == "50.0%（1/2）"
    assert table["FALLBACK 比例（S2）"]["S1"] == "—"
    assert table["重試次數分布（S2）"]["S2"] == "0 次：1、1 次：1"
    assert table["Audit A3 失敗率（S2）"]["S2"] == "50.0%（1/2）"
    assert table["Guardrail G-O2 補救次數（S2）"]["S2"] == "1"
    assert table["關卡耗時：audit A3（S2）"]["S2"] == "平均 0.20 秒、P90 0.28 秒"
    markdown = (kpi_env / "kpi_compare.md").read_text(encoding="utf-8")
    assert "| 試算正確率 |" in markdown and "不以 S2 自己的 Audit 結果計算" in markdown


def test_multiple_models_warn_and_split(kpi_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """同一系統有多個模型時印出警告並分成多欄；--model 只統計指定模型。"""
    _turn("S1", "F1-01", 1000, model="m1", is_correct=1)
    _turn("S1", "F1-01", 1000, model="m3", is_correct=0)

    kpi_report.main(["--systems", "S1"])
    table = _table(kpi_env / "kpi_compare.csv")
    assert (table["試算正確率"]["S1（m1）"], table["試算正確率"]["S1（m3）"]) == ("100.0%（1/1）", "0.0%（0/1）")
    assert "多個模型" in capsys.readouterr().err
    assert "警告" in (kpi_env / "kpi_compare.md").read_text(encoding="utf-8")

    kpi_report.main(["--systems", "S1", "--model", "m3"])
    table = _table(kpi_env / "kpi_compare.csv")
    assert table["試算正確率"]["S1"] == "0.0%（0/1）"


def test_since_filters_rows(kpi_env: Path) -> None:
    """--since 之後沒有紀錄時全部為「無資料」；日期格式錯誤時回傳 1。"""
    _turn("S1", "F1-01", 1000, is_correct=1)

    assert kpi_report.main(["--systems", "S1", "--since", "2999-01-01"]) == 0
    assert _table(kpi_env / "kpi_compare.csv")["試算正確率"]["S1"] == "無資料"
    assert kpi_report.main(["--systems", "S1", "--since", "2026/11/01"]) == 1


def test_p90_and_rate_helpers() -> None:
    """P90 以線性內插計算，一筆時就是該值；比例沒有樣本時為「無資料」。"""
    assert kpi_report.p90([5.0]) == 5.0
    assert kpi_report.p90([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]) == pytest.approx(10.0)
    assert kpi_report.rate(0, 0).value == "無資料"
    assert kpi_report.rate(1, 3).value == "33.3%（1/3）"
