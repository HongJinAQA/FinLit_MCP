"""K14 共用虛構腳本，模型全程使用替身。"""
import json
import os

import pytest

from scripts import kpi_life as kpi
from tests.fakes import FakeLLM


@pytest.fixture(scope="module", params=["xiaochen", "self"])
def run(request):
    patch = pytest.MonkeyPatch()
    patch.setenv("CF_ACCOUNT_ID", "offline")
    patch.setenv("CF_API_TOKEN", "offline")
    before = os.getenv("FINLIT_CONFIG_PATH")
    try:
        scenario = kpi.build_scenario(request.param)
        assert os.getenv("FINLIT_CONFIG_PATH") == before
        yield scenario
    finally:
        patch.undo()
        kpi.load_config.cache_clear()


def test_same_year(run):
    assert [p.label for p in run.points] == ["Q1", "Q2", "Q3", "year_end"]
    assert [len(p.logs) for p in run.points] == [90, 181, 273, 365]
    q1, q2, q3, end = run.points
    assert [m.decision for m in end.state.meetings] == ["keep", "adjust", "keep"]
    assert q2.state.allocation.invest - q3.state.allocation.invest == 500
    assert q3.state.allocation.goal - q2.state.allocation.goal == 500
    assert len(q1.state.meetings) == 0 and end.truth.total_points is not None
    assert all(not m.prepaid for m in end.state.meetings)
    assert bool(end.client) == (run.name == "xiaochen")


def test_shared_prompts_and_permissions(run):
    for p in run.points:
        fake = FakeLLM(["{}"])
        baseline = kpi.run_baseline(p, fake)
        assert fake.count == 1 and not baseline.template
        s2 = kpi.run_s2(p, FakeLLM(["{}"]))
        assert len(s2.messages) == 2 and s2.template
        assert baseline.messages[0][0] == s2.messages[0][0]
        raw = kpi.pack(baseline.messages)
        assert "36000" in raw and "emergency_months_now" not in raw and "total_points" not in raw
        assert kpi.exposed(raw, kpi.raw_amounts(p))
        assert not kpi.exposed(kpi.pack(s2.messages) + s2.output, kpi.raw_amounts(p))
        assert s2.prompt_tokens == 200 and s2.completion_tokens == 40


def test_numeric_and_cross_quarter():
    assert kpi.number_score("第 2 次有 3.0 個月，目標 77 元", [3.01]) == (1, 2)
    assert kpi.number_score("卡債從 40,000 元降到 35,443 元", [35443], [40000]) == (2, 2)
    assert kpi.number_score("還差 40,100 元", [35443], [40000]) == (0, 1)
    messages = kpi.pack([[{"role": "system", "content": "範例 999 元"}, {"role": "user", "content": "{\"balance\":40000}"}]])
    assert kpi.given_numbers(messages) == [40000]
    assert kpi.exposed("現金 3 萬元", {30000})
    assert not kpi.exposed("第 3 次", {30000})
    assert kpi.consistency("上一次調整。第 1 次維持。前一季維持。", ["維持", "調整"]) == (2, 3, [])
    assert kpi.consistency("上次維持或調整？", ["維持"])[0:2] == (0, 0)
    assert kpi.consistency("上次維持或調整？", ["維持"])[2]


def test_blind_and_grade(run):
    p = run.points[-1]
    data = {"grade": p.truth.reference_grade, "reason": f"合計 {p.truth.total_points} 分"}
    assert kpi.grade_ok(data, p.truth)
    assert not kpi.grade_ok(dict(data, grade="Z"), p.truth)
    assert not kpi.grade_ok(dict(data, reason="合計 999 分"), p.truth)
    row = {"output": json.dumps(dict(data, reason="看見 0050"), ensure_ascii=False), "messages": ""}
    assert kpi.score(row, p, ["0050"])["leak"]
    assert not kpi.score(row, p, ["2330"])["leak"]


def test_offline_report_and_resume(monkeypatch, tmp_path):
    monkeypatch.setenv("CF_ACCOUNT_ID", "offline")
    monkeypatch.setenv("CF_API_TOKEN", "offline")
    points = [p for n in ("xiaochen", "self") for p in kpi.build_scenario(n).points]
    fake = FakeLLM(["{}"])
    monkeypatch.setattr(kpi, "chat_with_tools", fake)
    path = tmp_path / "calls.csv"
    kpi.live(points, path)
    assert fake.count == 72
    output = kpi.report(points, path)
    assert "24/24（100.0%）" in output and "0/24（0.0%）" in output
    assert "無可計分樣本" in output
    with pytest.raises(FileExistsError):
        kpi.live(points, path)
    with pytest.raises(ValueError, match="模型不同"):
        kpi.live(points, path, resume=True)
    kpi.load_config.cache_clear()
