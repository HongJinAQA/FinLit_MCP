"""四個 MCP Server 的 Resources 與 Prompts：以 fastmcp 的 in-memory Client 連上各 build_server()；不連網。

- finlit-knowledge：kb://index、kb://doc/{doc_id}（直接讀 data/docs/*.md）、explain_concept（v1）
- finlit-market：market://quote/{code}、market://valuation/{code}（離線資料夾，與工具結果相同）
- finlit-sim：sim://rules/costs、sim://exercise/{exercise_id}（盲測安全）、coach_review（v1）
- finlit-learner：learner://fields（不提供個人檔案的 Resource）
另外檢查 InProcessCaller 的 list_resources／read_resource／list_prompts／get_prompt 不丟例外。
"""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from servers import finlit_knowledge, finlit_learner, finlit_market, finlit_sim
from shared import db
from shared.config import load_config
from shared.sim.history import read_history_csv
from system2.mcp_client import MCP_PROTOCOL, InProcessCaller
from tests.fakes import MARKET_FIXTURE_DIR, use_temp_config
from tests.sim_helpers import fixture_exercise

DEMO_HISTORY = Path(__file__).parent / "fixtures" / "history_demo"
# ex02 的真實代號、名稱（history_demo 的 instruments.csv）與起始月份，盲測的 Resource 都不得出現
EX02_REAL = ("ETF_A", "STK_A", "台股大盤型 ETF 模擬", "上市個股模擬", "2022", "2019", "start_month")


@pytest.fixture
def temp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """暫存設定檔與資料庫（匯入 history_demo 行情，讓盲測遮蔽也檢查真實名稱）；市場資料改讀離線資料夾。"""
    use_temp_config(monkeypatch, tmp_path, {"market2": {"offline_fixture_dir": str(MARKET_FIXTURE_DIR)}})
    db.replace_history(*read_history_csv(DEMO_HISTORY))
    yield
    load_config.cache_clear()


def _run(server: Any, fn: Any) -> Any:
    """以 in-memory Client 連上 Server 並執行 fn(client)。"""

    async def go() -> Any:
        """連線並執行。"""
        async with Client(server, mode=MCP_PROTOCOL) as client:
            return await fn(client)

    return asyncio.run(go())


def _read(server: Any, uri: str) -> dict:
    """讀一個 Resource，回傳解析後的 ToolResult JSON。"""
    contents = _run(server, lambda c: c.read_resource(uri))
    assert contents[0].mime_type == "application/json"
    return json.loads(contents[0].text)


def _uris(server: Any) -> set[str]:
    """Server 的全部 Resource URI 與範本。"""

    async def listed(client: Client) -> set[str]:
        """列出 Resources 與範本。"""
        fixed = {str(r.uri) for r in await client.list_resources()}
        return fixed | {t.uri_template for t in await client.list_resource_templates()}

    return _run(server, listed)


def _prompt_text(server: Any, name: str, args: dict) -> str:
    """取得一個 Prompt 的文字（只有一則 user 訊息）。"""
    result = _run(server, lambda c: c.get_prompt(name, args))
    assert [m.role for m in result.messages] == ["user"]
    return result.messages[0].content.text


# ---------- finlit-knowledge ----------


def test_in_memory_uses_protocol_2026_07_28(temp_config: None) -> None:
    """in-memory Client 與四個 Server 都以 2026-07-28 修訂版連線（不退回 initialize 握手）。"""
    for module in (finlit_knowledge, finlit_market, finlit_sim, finlit_learner):

        async def version(client: Any) -> str | None:
            """回傳連線時協商的協定版本。"""
            return client.protocol_version

        assert _run(module.build_server(), version) == MCP_PROTOCOL


def test_knowledge_resources(temp_config: None) -> None:
    """kb://index 列出全部文件（不含全文）；kb://doc/{doc_id} 回傳全文與檔頭；不存在為 NOT_FOUND，格式不符為 BAD_ARGS。"""
    server = finlit_knowledge.build_server()
    assert _uris(server) == {"kb://index", "kb://doc/{doc_id}"}

    index = _read(server, "kb://index")
    assert index["status"] == "ok" and index["tool"] == "doc_index"
    ids = {d["doc_id"] for d in index["data"]["docs"]}
    assert {"labor-pension-01", "deposit-insurance-01", "credit-card-student-01"} <= ids
    assert index["data"]["count"] == len(index["data"]["docs"])
    assert all("text" not in d and "body" not in d for d in index["data"]["docs"])

    doc = _read(server, "kb://doc/labor-pension-01")
    assert doc["status"] == "ok" and doc["source"] == "kb:labor-pension-01"
    data = doc["data"]
    assert data["title"] == "勞工退休金個人自提與稅務"
    assert data["source_url"].startswith("https://") and data["version_date"] == doc["data_date"]
    assert "unit" in data and "6%" in data["text"] and not data["text"].startswith("---")

    missing = _read(server, "kb://doc/no-such-doc")
    assert missing["status"] == "failed" and missing["error"].startswith("NOT_FOUND")
    bad = _read(server, "kb://doc/bad.id")   # doc_id 只接受英數、底線與連字號
    assert bad["status"] == "failed" and bad["error"].startswith("BAD_ARGS")
    with pytest.raises(Exception, match="not found"):   # 路徑字元不會對上 URI 範本
        _run(server, lambda c: c.read_resource("kb://doc/..%2Fconfig"))


def test_explain_concept_prompt(temp_config: None) -> None:
    """explain_concept（v1）：助教提示詞原文 + 任務；概念放在 <user_message>，/no_think 保持在最後；level 不合法時回傳錯誤。"""
    server = finlit_knowledge.build_server()
    prompts = _run(server, lambda c: c.list_prompts())
    assert [p.name for p in prompts] == ["explain_concept"]
    assert "v1" in prompts[0].description and prompts[0].meta["fastmcp"]["version"] == "v1"

    tutor = (Path(__file__).parent.parent / load_config().system2.tutor_prompt_file).read_text(encoding="utf-8")
    text = _prompt_text(server, "explain_concept", {"concept": "複利", "level": "intermediate"})
    rules = tutor.split("## 規則", 1)[1].split("/no_think", 1)[0].strip()
    assert rules in text   # 規則文字原樣保留
    assert "explain_concept v1" in text and "<user_message>複利</user_message>" in text
    assert text.rstrip().endswith("/no_think")

    with pytest.raises(Exception, match="BAD_ARGS"):
        _run(server, lambda c: c.get_prompt("explain_concept", {"concept": "複利", "level": "expert"}))


# ---------- finlit-market ----------


def test_market_resources_match_tools(temp_config: None) -> None:
    """market://quote 與 market://valuation 的內容與 get_quote、get_valuation 相同（retrieved_at 除外）。"""
    server = finlit_market.build_server()
    assert _uris(server) == {"market://quote/{code}", "market://valuation/{code}"}

    def same(resource: dict, tool: Any) -> bool:
        """比較時忽略 retrieved_at。"""
        expected = tool.model_dump(mode="json")
        return {k: v for k, v in resource.items() if k != "retrieved_at"} == \
            {k: v for k, v in expected.items() if k != "retrieved_at"}

    quote = _read(server, "market://quote/2330")
    assert quote["status"] == "snapshot" and same(quote, finlit_market.get_quote("2330"))
    valuation = _read(server, "market://valuation/2330")
    assert same(valuation, finlit_market.get_valuation("2330"))
    etf = _read(server, "market://valuation/0050")
    assert etf["status"] == "failed" and etf["error"].startswith("NOT_COVERED")
    assert _run(server, lambda c: c.list_prompts()) == []


# ---------- finlit-sim ----------


def test_sim_cost_rules(temp_config: None) -> None:
    """sim://rules/costs：config simulation 區段的費率，附知識庫文件 ID（D-01 手續費、D-02 證交稅）。"""
    server = finlit_sim.build_server()
    assert _uris(server) == {"sim://rules/costs", "sim://exercise/{exercise_id}"}
    rules = _read(server, "sim://rules/costs")
    sim = load_config().simulation
    data = rules["data"]
    assert rules["status"] == "ok" and rules["source"] == "sim:config"
    assert (data["fee_rate"], data["fee_min"], data["tax_rate_stock"], data["tax_rate_etf"]) == \
        (sim.fee_rate, sim.fee_min, sim.tax_rate_stock, sim.tax_rate_etf)
    assert data["doc_refs"]["fee_rate"] == "D-01" and data["doc_refs"]["tax_rate_stock"] == "D-02"


def test_sim_exercise_ex02_is_blind_safe(temp_config: None) -> None:
    """sim://exercise/ex02（盲測）：有顯示資訊，但不含真實代號、名稱、年份與起始月份；不存在的練習為 NOT_FOUND。"""
    server = finlit_sim.build_server()
    contents = _run(server, lambda c: c.read_resource("sim://exercise/ex02"))
    raw = contents[0].text
    result = json.loads(raw)
    assert result["status"] == "ok"
    data = result["data"]
    assert data["blind"] is True and data["rounds"] == 12 and data["title"]
    assert data["learning_goals"] and "ETF A" in data["intro"]
    assert set(data) == {"exercise_id", "title", "learning_goals", "intro", "rounds", "blind", "initial_cash",
                         "monthly_contribution"}
    for word in EX02_REAL:
        assert word not in raw, word

    missing = _read(server, "sim://exercise/ex99")
    assert missing["status"] == "failed" and missing["error"].startswith("NOT_FOUND")


def test_blind_text_masks_codes_names_and_months() -> None:
    """blind_text：真實名稱與代號換成代稱、年月換成「期間於練習結束後揭曉」；非盲測原樣保留。"""
    blind = fixture_exercise(blind=True, aliases={"ETF1": "ETF A", "STK1": "股票 B", "BOND1": "債券 C"},
                             start_month=None, start_month_options=["2024-01"])
    text = "從 2024-01 開始買 ETF1（測試ETF），2023 年 5 月也買 STK1；民國 113 年"
    masked = finlit_sim.blind_text(text, blind, {"ETF1": "測試ETF"})
    for word in ("ETF1", "STK1", "測試ETF", "2024", "2023", "113"):
        assert word not in masked, word
    assert "ETF A" in masked and "股票 B" in masked and finlit_sim.PERIOD_HIDDEN in masked
    assert finlit_sim.blind_text(text, fixture_exercise()) == text


def test_coach_review_prompt(temp_config: None) -> None:
    """coach_review（v1）：教練提示詞原文 + 「第 n 個月」的檢討任務；不含帳戶數字或真實年月；round_no 超出範圍時回傳錯誤。"""
    server = finlit_sim.build_server()
    prompts = _run(server, lambda c: c.list_prompts())
    assert [p.name for p in prompts] == ["coach_review"]
    assert "v1" in prompts[0].description and prompts[0].meta["fastmcp"]["version"] == "v1"

    text = _prompt_text(server, "coach_review", {"round_no": 3})
    assert "FinLit 投資練習教練" in text and "coach_review v1" in text and "第 3 個月" in text
    assert "get_snapshot" in text and text.rstrip().endswith("/no_think")
    assert "20" not in text.split("## 本次任務", 1)[1]   # 任務段沒有年份

    with pytest.raises(Exception, match="BAD_ARGS"):
        _run(server, lambda c: c.get_prompt("coach_review", {"round_no": 0}))


# ---------- finlit-learner ----------


def test_learner_fields_only(temp_config: None) -> None:
    """learner://fields 為 config 的白名單與驗證規則；沒有個人檔案的 Resource（user_id 無法綁定在 URI 上）。"""
    db.set_profile_field("someone", "monthly_budget", 3000, None)
    server = finlit_learner.build_server()
    assert _uris(server) == {"learner://fields"}
    fields = _read(server, "learner://fields")
    assert fields["data"]["fields"] == load_config().learner.fields
    assert fields["data"]["coordinator_only"] == ["completed_exercises"]
    assert "someone" not in json.dumps(fields, ensure_ascii=False)
    assert _run(server, lambda c: c.list_prompts()) == []


# ---------- InProcessCaller ----------


def test_inprocess_caller_primitives(temp_config: None) -> None:
    """InProcessCaller：列出四個 Server 的 Resources 與 Prompts；讀取與取得 Prompt；錯誤以回傳值表示、不丟例外。"""
    caller = InProcessCaller()
    listing = caller.list_resources()
    assert listing.errors == []
    by_server = {(i.server, i.uri) for i in listing.items}
    assert ("finlit-knowledge", "kb://doc/{doc_id}") in by_server
    assert ("finlit-learner", "learner://fields") in by_server
    assert {i.uri for i in listing.items if i.template} >= {"market://quote/{code}", "sim://exercise/{exercise_id}"}

    read = caller.read_resource("sim://rules/costs")
    assert read.error is None and read.server == "finlit-sim" and read.data["data"]["fee_min"] == 20
    assert caller.read_resource("ftp://x").error.startswith("UNKNOWN_RESOURCE")
    assert caller.read_resource("kb://nothing/here").error.startswith("NOT_FOUND")

    prompts = caller.list_prompts()
    assert {(p.server, p.name, p.version) for p in prompts.items} == {
        ("finlit-knowledge", "explain_concept", "v1"), ("finlit-sim", "coach_review", "v1")}
    rendered = caller.get_prompt("coach_review", {"round_no": 2})
    assert rendered.error is None and rendered.server == "finlit-sim" and "第 2 個月" in rendered.messages[0]["text"]
    assert caller.get_prompt("coach_review", {"round_no": 999}).error.startswith("BAD_ARGS")
    assert caller.get_prompt("no_such_prompt").error.startswith("UNKNOWN_PROMPT")
