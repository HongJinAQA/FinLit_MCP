"""舊存檔（規則版本 1）照原本的規則載入、跑完與重跑（docs/spec/architecture_client.md 第 4.1 節）。

資料由改版前的引擎產生（tests/life_v1_helpers.py），所以這裡比對的是「改版前的結果」，不是目前程式自己的結果。
"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from shared import db
from shared.config import load_config
from shared.life import daily_service as daily
from shared.life import replay
from shared.life import service as life
from shared.plan import service as plan_service
from tests import life_v1_helpers as v1
from tests.fakes import use_temp_config


@pytest.fixture(autouse=True)
def temp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存資料庫。"""
    use_temp_config(monkeypatch, tmp_path)
    plan_service.clear_cache()
    yield
    load_config.cache_clear()


@pytest.fixture(scope="module")
def saved() -> dict:
    """改版前產生的兩個存檔。"""
    return json.loads(v1.FIXTURE.read_text(encoding="utf-8"))


def _same_end(end: dict, pid: str) -> None:
    """資料庫中的年終結果和改版前的引擎完全相同（新版可以多出新增的欄位）。"""
    now = v1.end_of(pid)
    assert v1.same_fields(end["state"], now["state"])
    assert v1.same_fields(end["review"], now["review"])
    assert v1.same_fields([m["log"] for m in end["months"]], [m["log"] for m in now["months"]])
    assert v1.same_fields([m["card"] for m in end["months"]], [m["card"] for m in now["months"]])


def test_half_finished_save_plays_to_the_same_end(saved: dict) -> None:
    """停在半路的舊存檔：沒有 engine_version，用新程式跑完的帳面、月結與年終盤點和改版前完全相同；重跑也一致。"""
    half = saved["half"]
    assert "engine_version" not in half["plan"]
    pid = v1.load_run(half)
    view = daily.today(pid)
    assert view.state.day == half["logs"][-1]["day"] and view.state.pending is not None and len(view.market) == 8
    while v1.step(pid):
        pass
    _same_end(half["end"], pid)
    ctx, day0, logs, stored = daily.replay_inputs(pid)
    route = replay.replay(ctx, day0, logs)
    assert route.states[-1].life == stored.life and route.states[-1].stats == stored.stats
    assert v1.day_digest(route.states, route.logs) == half["end"]["digest"]


def test_finished_save_replays_to_the_stored_end(saved: dict) -> None:
    """過完一年的舊存檔：重跑的每一天（含流水帳）和改版前的雜湊相同；年終盤點與平行人生照常可用。"""
    finished = saved["finished"]
    pid = v1.load_run(finished)
    assert life.finished(pid)
    ctx, day0, logs, stored = daily.replay_inputs(pid)
    route = replay.replay(ctx, day0, logs)
    assert v1.same_fields(finished["end"]["state"], route.states[-1].model_dump())
    assert v1.same_fields([m["log"] for m in finished["end"]["months"]], [m.model_dump() for m in route.months])
    assert v1.day_digest(route.states, route.logs) == finished["end"]["digest"]
    assert v1.same_fields(finished["end"]["review"], life.year_end(pid).model_dump())
    item = next(d for d in daily.choice_days(pid) if d["option_id"] != "free")
    option = replay._pending_on(ctx, day0, route, item["day"]).options[-2]["id"]
    other = option if option != item["option_id"] else replay._pending_on(ctx, day0, route, item["day"]).options[0]["id"]
    assert daily.counterfactual(pid, item["day"], other).exact
    assert len(db.list_life_months(pid)) == 12
