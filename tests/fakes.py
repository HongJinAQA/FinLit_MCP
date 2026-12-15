"""System 2 測試共用的替身（架構書 v3 第 8 節）：FakeLLM、FakeRetriever、市場資料假回應、暫存設定檔。

全部不連網、不呼叫 Cloudflare。
"""

import json
from collections.abc import Iterable
from pathlib import Path

import httpx
import yaml

from shared.config import CONFIG_PATH
from shared.llm_client import LLMToolResult, ToolCall
from shared.schemas import ChunkDetail

MARKET_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "market"
FAKE_MODEL = "@cf/qwen/qwen3-30b-a3b-fp8"


# ---------- LLM ----------


def tool_call(name: str, arguments: dict, call_id: str | None = None) -> ToolCall:
    """建立一個模型要求的工具呼叫。"""
    raw = json.dumps(arguments, ensure_ascii=False)
    return ToolCall(id=call_id or f"call_{name}", name=name, arguments=arguments, raw_arguments=raw)


def llm_reply(text: str = "", tool_calls: list[ToolCall] | None = None,
              input_tokens: int = 100, output_tokens: int = 20) -> LLMToolResult:
    """建立一個假的 chat_with_tools 回應。"""
    return LLMToolResult(text=text, model=FAKE_MODEL, input_tokens=input_tokens, output_tokens=output_tokens,
                         latency_ms=1, tool_calls=tool_calls or [])


class FakeLLM:
    """符合 LLMFn 介面的假 LLM：依序回傳腳本中的回應，並記下每次呼叫的參數。

    腳本的元素可以是字串（純文字回答）、LLMToolResult，或 Exception（被呼叫時丟出，用來模擬額度用完等錯誤）。
    腳本用完時重複最後一個元素；腳本為空時回傳空字串。
    """

    def __init__(self, script: Iterable[str | LLMToolResult | Exception] = ()) -> None:
        """記下腳本。"""
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, messages: list[dict], tools: list[dict] | None = None,
                 tool_choice: str = "auto") -> LLMToolResult:
        """記下呼叫並回傳下一個腳本回應。"""
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if not self.script:
            return llm_reply("")
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        return llm_reply(item) if isinstance(item, str) else item

    @property
    def count(self) -> int:
        """已被呼叫的次數。"""
        return len(self.calls)


# ---------- 知識庫 ----------


def chunk(chunk_id: str, text: str, distance: float = 0.1, title: str = "測試文件",
          version_date: str = "2026-01-01", source_url: str = "https://example.com", unit: str = "D") -> ChunkDetail:
    """建立一個知識庫段落；doc_id 取 chunk_id 中 # 之前的部分。"""
    return ChunkDetail(chunk_id=chunk_id, doc_id=chunk_id.split("#")[0], title=title, text=text, score=distance,
                       version_date=version_date, source_url=source_url, unit=unit)


class FakeRetriever:
    """符合 servers.finlit_knowledge.Retriever 介面的假檢索器：一律依 distance 排序回傳前 k 段。"""

    def __init__(self, chunks: list[ChunkDetail]) -> None:
        """記下全部段落。"""
        self.chunks = chunks
        self.queries: list[tuple[str, int]] = []

    def retrieve_detailed(self, query: str, k: int) -> list[ChunkDetail]:
        """回傳 distance 最小的前 k 段（不看 query）。"""
        self.queries.append((query, k))
        return sorted(self.chunks, key=lambda c: c.score)[:k]

    def get_chunks(self, chunk_ids: list[str]) -> list[ChunkDetail]:
        """依 id 取出段落；不存在的略過。"""
        by_id = {c.chunk_id: c for c in self.chunks}
        return [by_id[i] for i in chunk_ids if i in by_id]


# ---------- 市場資料 ----------


def market_fixture(name: str) -> list[dict]:
    """讀取 tests/fixtures/market/<name>.json。"""
    return json.loads((MARKET_FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


class FakeGet:
    """假的 httpx.get：依網址回傳 tests/fixtures/market 的資料，並記下每次請求的網址。

    error 有值時每次都丟出該例外；可在測試中途改變 error 來模擬「之後抓取失敗」。
    """

    def __init__(self, error: Exception | None = None) -> None:
        """error 有值時，每次呼叫都丟出該例外。"""
        self.urls: list[str] = []
        self.error = error

    def __call__(self, url: str, timeout: float) -> httpx.Response:
        """模擬一次 GET 請求。"""
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        if url.endswith("STOCK_DAY_ALL"):
            data = market_fixture("STOCK_DAY_ALL")
        elif url.endswith("BWIBBU_ALL"):
            data = market_fixture("BWIBBU_ALL")
        else:
            data = market_fixture("cbc_6022")
        return httpx.Response(200, json=data, request=httpx.Request("GET", url))


# ---------- 設定檔 ----------


def write_config(path: Path, overrides: dict[str, dict | str]) -> Path:
    """以 config.yaml 為底、套用 overrides（區段 → 欄位覆寫，或整個值）寫出暫存設定檔；搭配 FINLIT_CONFIG_PATH 使用。"""
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    for section, value in overrides.items():
        if isinstance(value, dict) and isinstance(raw.get(section), dict):
            raw[section] = {**raw[section], **value}
        else:
            raw[section] = value
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path



def use_temp_config(monkeypatch: object, tmp_path: Path, overrides: dict[str, dict | str] | None = None) -> Path:
    """填入假金鑰，寫出暫存設定檔（資料庫預設為 tmp_path/test.db）並以 FINLIT_CONFIG_PATH 指向它；回傳設定檔路徑。

    mcp.transport 預設為 inprocess：輔助 Agent 沒有傳 caller 時會用 get_caller()，單元測試不啟動 Server 子行程
    （要測 stdio 的測試自行覆寫或直接建立 StdioCaller）。

    呼叫端必須在測試結束時執行 load_config.cache_clear()（通常放在 fixture 的 yield 之後）。
    """
    from shared.config import load_config

    merged: dict[str, dict | str] = {"paths": {"db": str(tmp_path / "test.db")},
                                          "mcp": {"transport": "inprocess"}}
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}  # type: ignore[dict-item]
        else:
            merged[key] = value
    path = write_config(tmp_path / "config.yaml", merged)
    monkeypatch.setenv("CF_ACCOUNT_ID", "test-account")  # type: ignore[attr-defined]
    monkeypatch.setenv("CF_API_TOKEN", "test-token")  # type: ignore[attr-defined]
    monkeypatch.setenv("FINLIT_CONFIG_PATH", str(path))  # type: ignore[attr-defined]
    load_config.cache_clear()
    return path
