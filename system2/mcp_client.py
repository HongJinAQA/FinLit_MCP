"""System 2 的 MCP Client：啟動四個 Server、同步包裝工具呼叫（架構書 v3 第 5.3 節）。

兩種實作，介面相同（ToolCaller）：
- StdioCaller：以 `sys.executable -m servers.finlit_xxx` 啟動 Server 子行程（fastmcp.Client + StdioTransport），
  在常駐背景執行緒的 asyncio 迴圈中維持連線；call() 是同步函式。
- InProcessCaller：直接呼叫 servers/*.py 的普通函式，不啟動子行程；單元測試與 mcp.transport 為 inprocess 時使用。

綁定參數（servers/common.BOUND_PARAMS：user_id、account_id、caller、cap、view）：
- openai_tools() 把它們從提供給 LLM 的工具定義中移除。
- call(tool, args, bound) 先丟掉 args 中所有綁定參數名稱，再放入 bound 中該工具接受的鍵，
  所以 LLM 送來的同名參數一律無效；bound 中工具不接受的鍵會被忽略（Coordinator 可以每次都傳同一組 bound）。

call() 永遠不丟例外：未知工具為 UNKNOWN_TOOL，參數驗證失敗為 BAD_ARGS，逾時為 MCP_TIMEOUT，
子行程結束或協定錯誤為 MCP_ERROR；逾時或連線中斷後，下一次呼叫會重新啟動該 Server。

Resources 與 Prompts（PrimitiveCaller，兩種實作都有；Coordinator 目前不使用）：
list_resources()、read_resource(uri)、list_prompts()、get_prompt(name, args) 也永遠不丟例外，
錯誤放在回傳物件的 error／errors（代碼：UNKNOWN_RESOURCE、UNKNOWN_PROMPT、NOT_FOUND、BAD_ARGS、
MCP_TIMEOUT、MCP_ERROR）。read_resource 依 URI 的 scheme（RESOURCE_SCHEMES）決定 Server。
"""

import asyncio
import atexit
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from servers.common import BOUND_PARAMS, COORDINATOR_ONLY, failed
from shared.config import PROJECT_ROOT, load_config
from shared.schemas import HelperName, ToolCallRecord, ToolResult

# Server 名稱 → 模組（python -m 的參數）
SERVER_MODULES: dict[str, str] = {
    "finlit-knowledge": "servers.finlit_knowledge",
    "finlit-market": "servers.finlit_market",
    "finlit-sim": "servers.finlit_sim",
    "finlit-learner": "servers.finlit_learner",
    # 理財規劃練習室（docs/spec/architecture_plan.md 第 6.4 節）
    "finlit-profile": "servers.finlit_profile",
    "finlit-plan": "servers.finlit_plan",
    "finlit-practice": "servers.finlit_practice",
}
ALL_SERVERS = list(SERVER_MODULES)
CLIENT_SOURCE = "mcp"
# 固定使用的 MCP 協定修訂版（無狀態，不退回 initialize 握手；架構書 v3 第 2 節）
MCP_PROTOCOL = "2026-07-28"
# Resource URI 的 scheme → Server（架構書 v3 第 5.2 節「Resources 與 Prompts」）
RESOURCE_SCHEMES: dict[str, str] = {
    "kb": "finlit-knowledge",
    "market": "finlit-market",
    "sim": "finlit-sim",
    "learner": "finlit-learner",
    "plan": "finlit-plan",
}

CallerRole = Literal["coordinator", "agent", "audit"] | HelperName


class MCPStartError(RuntimeError):
    """Server 無法啟動或工具名稱重複時丟出（只在建立 Caller 時發生，call() 不丟例外）。"""


class ToolCaller(Protocol):
    """Coordinator 依賴的介面；stdio 與 inprocess 兩種實作。"""

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """呼叫一個工具；bound 的鍵覆寫 args 的同名鍵。永遠不丟例外。"""

    def openai_tools(self, names: list[str]) -> list[dict]:
        """回傳指定工具的 OpenAI function calling 定義（已移除綁定參數，不含只限 Coordinator 的工具）。"""

    def server_of(self, tool: str) -> str:
        """回傳工具所屬的 Server 名稱；未知工具丟出 KeyError。"""

    def close(self) -> None:
        """釋放資源（stdio 為關閉子行程）。"""


class ResourceInfo(BaseModel):
    """一個 Resource 或 Resource 範本（template 為 true 時 uri 含 {參數}）。"""

    server: str
    uri: str
    name: str
    description: str = ""
    mime_type: str | None = None
    template: bool = False


class ResourceListing(BaseModel):
    """list_resources() 的結果；errors 為無法列出的 Server（「Server: 代碼: 說明」）。"""

    items: list[ResourceInfo] = []
    errors: list[str] = []


class ResourceRead(BaseModel):
    """read_resource() 的結果；成功時 error 為 None，JSON 內容另外解析到 data。"""

    uri: str
    server: str | None = None
    mime_type: str | None = None
    text: str | None = None
    data: Any = None
    error: str | None = None


class PromptInfo(BaseModel):
    """一個 Prompt 的定義；version 取自 fastmcp 的 meta（例如 v1）。"""

    server: str
    name: str
    description: str = ""
    version: str | None = None
    arguments: list[dict] = []


class PromptListing(BaseModel):
    """list_prompts() 的結果；errors 為無法列出的 Server。"""

    items: list[PromptInfo] = []
    errors: list[str] = []


class PromptRendered(BaseModel):
    """get_prompt() 的結果：messages 為 [{role, text}]；失敗時 error 有值、messages 為空。"""

    name: str
    server: str | None = None
    description: str = ""
    messages: list[dict] = []
    error: str | None = None


class PrimitiveCaller(ToolCaller, Protocol):
    """在 ToolCaller 之外另提供 Resources 與 Prompts 的介面（選用；Coordinator 只依賴 ToolCaller）。

    四個方法都永遠不丟例外，錯誤放在回傳物件中。
    """

    def list_resources(self) -> ResourceListing:
        """列出全部 Server 的 Resources 與 Resource 範本。"""

    def read_resource(self, uri: str) -> ResourceRead:
        """讀一個 Resource；依 URI 的 scheme 決定 Server。"""

    def list_prompts(self) -> PromptListing:
        """列出全部 Server 的 Prompts。"""

    def get_prompt(self, name: str, args: dict | None = None) -> PromptRendered:
        """取得一個 Prompt 的內容。"""


# ---------- 兩種實作共用 ----------


def strip_bound(schema: dict) -> dict:
    """從 JSON Schema 移除綁定參數（properties 與 required），回傳新的 dict。"""
    properties = {k: v for k, v in (schema.get("properties") or {}).items() if k not in BOUND_PARAMS}
    result = {**schema, "type": schema.get("type", "object"), "properties": properties}
    required = [name for name in schema.get("required") or [] if name not in BOUND_PARAMS]
    if required:
        result["required"] = required
    else:
        result.pop("required", None)
    return result


def to_openai_tool(name: str, description: str | None, input_schema: dict) -> dict:
    """把 MCP 工具定義轉成 OpenAI function calling 格式，並移除綁定參數。"""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": (description or "").strip(),
            "parameters": strip_bound(input_schema),
        },
    }


def prepare_args(args: dict | None, bound: dict | None, accepted: set[str]) -> dict:
    """組出實際送給工具的參數：args 去掉所有綁定參數名稱，再放入 bound 中工具接受（accepted）的鍵。"""
    payload = {k: v for k, v in (args or {}).items() if k not in BOUND_PARAMS} if isinstance(args, dict) else {}
    for key, value in (bound or {}).items():
        if key in accepted:
            payload[key] = value
    return payload


def _tool_map(tools_by_server: dict[str, list[str]]) -> dict[str, str]:
    """建立「工具名稱 → Server」對照；名稱在 Server 間重複時丟出 MCPStartError。"""
    mapping: dict[str, str] = {}
    for server, names in tools_by_server.items():
        for name in names:
            if name in mapping:
                raise MCPStartError(f"工具名稱重複：{name}（{mapping[name]} 與 {server}）")
            mapping[name] = server
    return mapping


def _openai_tools(names: list[str], schemas: dict[str, dict]) -> list[dict]:
    """依名稱取出 OpenAI 格式的工具定義；只限 Coordinator 的工具一律排除，未知名稱丟出 KeyError。"""
    unknown = [name for name in names if name not in schemas]
    if unknown:
        raise KeyError(f"未知的工具：{'、'.join(unknown)}")
    return [schemas[name] for name in names if name not in COORDINATOR_ONLY]


def call_record(
    caller: ToolCaller, ref: int, tool: str, args: dict, bound: dict, who: CallerRole = "coordinator"
) -> ToolCallRecord:
    """呼叫工具並包成 ToolCallRecord（含 Server 名稱與延遲）；Coordinator 與 Agent 共用。"""
    start = time.perf_counter()
    result = caller.call(tool, args, bound)
    latency_ms = int((time.perf_counter() - start) * 1000)
    try:
        server = caller.server_of(tool)
    except KeyError:
        server = "unknown"
    return ToolCallRecord(ref=ref, caller=who, server=server, tool=tool, args=dict(args or {}),
                          result=result, latency_ms=latency_ms)


# ---------- InProcessCaller ----------


ClientRunner = Callable[[Any], Any]   # 收到已連線的 fastmcp Client，回傳 coroutine


def _run_in_memory(server: Any, runner: ClientRunner) -> Any:
    """以 fastmcp 的 in-memory Client 連上 Server 並執行 runner(client)；runner 的例外原樣丟出。

    在獨立執行緒中執行 asyncio.run()，呼叫端已有事件迴圈（例如 Streamlit、pytest-asyncio）時也能使用。
    """
    from fastmcp import Client

    async def connected() -> Any:
        """連線並執行。"""
        async with Client(server, mode=MCP_PROTOCOL) as client:
            return await runner(client)

    box: dict[str, Any] = {}

    def run() -> None:
        """在新的事件迴圈中執行。"""
        try:
            box["result"] = asyncio.run(connected())
        except BaseException as exc:  # noqa: BLE001 — 交回呼叫端的執行緒再丟出
            box["error"] = exc

    thread = threading.Thread(target=run, name="finlit-mcp-in-memory")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["result"]


def _list_tools_in_memory(server: Any) -> list[Any]:
    """以 fastmcp 的 in-memory Client 列出 Server 的工具定義（與 stdio 版看到的定義完全相同）。"""
    try:
        return _run_in_memory(server, lambda client: client.list_tools())
    except BaseException as exc:  # noqa: BLE001
        raise MCPStartError(f"無法列出工具：{exc}") from exc


# ---------- Resources 與 Prompts（兩種實作共用） ----------


class _OpError(Exception):
    """StdioCaller 內部的請求錯誤；code 為錯誤代碼（MCP_TIMEOUT、MCP_ERROR）。"""

    def __init__(self, code: str, message: str) -> None:
        """記下錯誤代碼與說明。"""
        super().__init__(message)
        self.code = code


def _error_text(exc: BaseException) -> str:
    """把請求的例外轉成「代碼: 說明」：找不到為 NOT_FOUND，Prompt 參數或內容錯誤為 BAD_ARGS，其他為 MCP_ERROR。"""
    if isinstance(exc, _OpError):
        return f"{exc.code}: {exc}"
    message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    if re.match(r"^[A-Z_]+: ", message):   # Server 已附上代碼（例如 Prompt 的 BAD_ARGS）
        return message
    lowered = message.lower()
    if isinstance(exc, TimeoutError) or "timed out" in lowered:
        return f"MCP_TIMEOUT: {message}"
    if "not found" in lowered or "unknown prompt" in lowered or "unknown resource" in lowered:
        return f"NOT_FOUND: {message}"
    if "error rendering prompt" in lowered or "missing required" in lowered or "validation" in lowered:
        return f"BAD_ARGS: {message}"
    return f"MCP_ERROR: {type(exc).__name__}: {message}"


def _text_of(content: Any) -> str:
    """Prompt 訊息或 Resource 內容的文字；非文字內容回傳空字串。"""
    text = getattr(content, "text", None)
    return text if isinstance(text, str) else ""


def _parse_read(uri: str, server: str, contents: list[Any]) -> ResourceRead:
    """把 read_resource 的內容轉成 ResourceRead；取第一個內容，JSON 內容另外解析到 data。"""
    if not contents:
        return ResourceRead(uri=uri, server=server, error="MCP_ERROR: Resource 沒有內容")
    first = contents[0]
    text = getattr(first, "text", None)
    mime = getattr(first, "mime_type", None)
    if not isinstance(text, str):
        return ResourceRead(uri=uri, server=server, mime_type=mime, error="MCP_ERROR: 不支援二進位內容")
    data = None
    if mime == "application/json":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    return ResourceRead(uri=uri, server=server, mime_type=mime, text=text, data=data)


def _prompt_version(prompt: Any) -> str | None:
    """從 Prompt 的 meta 取出 fastmcp 的版本（例如 v1）。"""
    meta = getattr(prompt, "meta", None) or {}
    version = (meta.get("fastmcp") or {}).get("version") if isinstance(meta, dict) else None
    return None if version is None else str(version)


class _PrimitivesMixin:
    """Resources 與 Prompts 的共用實作；子類別提供 _primitive_servers() 與 _with_client(server, runner)。"""

    _prompt_servers: dict[str, str]

    def _primitive_servers(self) -> list[str]:
        """這個 Caller 連到的 Server 名稱。"""
        raise NotImplementedError

    def _with_client(self, server: str, runner: ClientRunner) -> Any:
        """對指定 Server 執行 runner(client)；失敗時丟出例外（由呼叫端轉成錯誤資訊）。"""
        raise NotImplementedError

    def list_resources(self) -> ResourceListing:
        """列出全部 Server 的 Resources 與 Resource 範本；永遠不丟例外。"""
        listing = ResourceListing()
        for server in self._primitive_servers():
            try:
                resources = self._with_client(server, lambda client: client.list_resources())
                templates = self._with_client(server, lambda client: client.list_resource_templates())
            except Exception as exc:  # noqa: BLE001
                listing.errors.append(f"{server}: {_error_text(exc)}")
                continue
            for r in resources:
                listing.items.append(ResourceInfo(server=server, uri=str(r.uri), name=r.name,
                                                  description=r.description or "", mime_type=r.mime_type))
            for t in templates:
                listing.items.append(ResourceInfo(server=server, uri=t.uri_template, name=t.name,
                                                  description=t.description or "", mime_type=t.mime_type,
                                                  template=True))
        return listing

    def read_resource(self, uri: str) -> ResourceRead:
        """讀一個 Resource（依 scheme 決定 Server）；永遠不丟例外。"""
        scheme = uri.split("://", 1)[0] if isinstance(uri, str) and "://" in uri else ""
        server = RESOURCE_SCHEMES.get(scheme)
        if server is None or server not in self._primitive_servers():
            return ResourceRead(uri=str(uri), error=f"UNKNOWN_RESOURCE: 沒有處理 {scheme or '（無 scheme）'}:// 的 Server")
        try:
            contents = self._with_client(server, lambda client: client.read_resource(uri))
        except Exception as exc:  # noqa: BLE001
            return ResourceRead(uri=uri, server=server, error=_error_text(exc))
        return _parse_read(uri, server, contents)

    def list_prompts(self) -> PromptListing:
        """列出全部 Server 的 Prompts，並記下「Prompt 名稱 → Server」；永遠不丟例外。"""
        listing = PromptListing()
        for server in self._primitive_servers():
            try:
                prompts = self._with_client(server, lambda client: client.list_prompts())
            except Exception as exc:  # noqa: BLE001
                listing.errors.append(f"{server}: {_error_text(exc)}")
                continue
            for prompt in prompts:
                self._prompt_servers[prompt.name] = server
                listing.items.append(PromptInfo(
                    server=server, name=prompt.name, description=prompt.description or "",
                    version=_prompt_version(prompt),
                    arguments=[{"name": a.name, "required": bool(a.required), "description": a.description or ""}
                               for a in prompt.arguments or []],
                ))
        return listing

    def get_prompt(self, name: str, args: dict | None = None) -> PromptRendered:
        """取得一個 Prompt 的內容（第一次使用時先列出 Prompts 找到所屬的 Server）；永遠不丟例外。"""
        if name not in self._prompt_servers:
            self.list_prompts()
        server = self._prompt_servers.get(name)
        if server is None:
            return PromptRendered(name=name, error=f"UNKNOWN_PROMPT: 沒有 Prompt {name}")
        arguments = dict(args or {}) if isinstance(args, dict) else {}
        try:
            result = self._with_client(server, lambda client: client.get_prompt(name, arguments))
        except Exception as exc:  # noqa: BLE001
            return PromptRendered(name=name, server=server, error=_error_text(exc))
        return PromptRendered(
            name=name, server=server, description=result.description or "",
            messages=[{"role": m.role, "text": _text_of(m.content)} for m in result.messages],
        )


class InProcessCaller(_PrimitivesMixin):
    """直接呼叫 servers/*.py 的普通函式，不啟動子行程；單元測試與 transport 為 inprocess 時使用。

    工具定義由各模組的 build_server() 經 in-memory Client 列出，與 stdio 版 Server 提供的定義相同；
    Resources 與 Prompts 也經 in-memory Client 存取同一個 FastMCP 物件。
    """

    def __init__(self, servers: list[str] | None = None) -> None:
        """載入指定的 Server 模組（預設四個），建立工具對照表；工具名稱重複時丟出 MCPStartError。"""
        self._functions: dict[str, Callable[..., ToolResult]] = {}
        self._accepted: dict[str, set[str]] = {}
        self._schemas: dict[str, dict] = {}
        self._built: dict[str, Any] = {}
        self._prompt_servers: dict[str, str] = {}
        names_by_server: dict[str, list[str]] = {}
        for server in servers or ALL_SERVERS:
            module = import_module(SERVER_MODULES[server])
            names_by_server[server] = [fn.__name__ for fn in module.TOOLS]
            self._functions.update({fn.__name__: fn for fn in module.TOOLS})
            self._built[server] = module.build_server()
            for tool in _list_tools_in_memory(self._built[server]):
                schema = tool.input_schema or {}
                self._schemas[tool.name] = to_openai_tool(tool.name, tool.description, schema)
                self._accepted[tool.name] = set(schema.get("properties", {}))
        self._servers = _tool_map(names_by_server)

    def tool_names(self) -> list[str]:
        """回傳全部工具名稱。"""
        return list(self._servers)

    def server_of(self, tool: str) -> str:
        """回傳工具所屬的 Server 名稱；未知工具丟出 KeyError。"""
        return self._servers[tool]

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """直接呼叫普通函式；永遠不丟例外。"""
        fn = self._functions.get(tool)
        if fn is None:
            return failed(tool, CLIENT_SOURCE, f"UNKNOWN_TOOL: 沒有工具 {tool}")
        try:
            return fn(**prepare_args(args, bound, self._accepted[tool]))
        except Exception as exc:  # noqa: BLE001 — 普通函式不應丟例外，這裡是最後一道防線
            return failed(tool, CLIENT_SOURCE, f"MCP_ERROR: {type(exc).__name__}: {exc}")

    def openai_tools(self, names: list[str]) -> list[dict]:
        """回傳指定工具的 OpenAI 定義（已移除綁定參數）。"""
        return _openai_tools(names, self._schemas)

    def _primitive_servers(self) -> list[str]:
        """已載入的 Server 名稱。"""
        return list(self._built)

    def _with_client(self, server: str, runner: ClientRunner) -> Any:
        """以 in-memory Client 對該 Server 執行 runner。"""
        return _run_in_memory(self._built[server], runner)

    def close(self) -> None:
        """沒有需要釋放的資源。"""


# ---------- StdioCaller ----------


def parse_call_result(tool: str, result: Any) -> ToolResult:
    """把 fastmcp 的 CallToolResult 轉成 ToolResult：優先讀 structured_content，沒有時解析第一個 text content 的 JSON。

    is_error 為 true 時：參數驗證失敗為 BAD_ARGS，其他為 MCP_ERROR。
    """
    texts = [getattr(block, "text", "") for block in result.content or [] if getattr(block, "text", None)]
    if result.is_error:
        message = texts[0] if texts else "工具回傳錯誤"
        lowered = message.lower()
        code = "BAD_ARGS" if "validation error" in lowered or "invalid arguments" in lowered else "MCP_ERROR"
        return failed(tool, CLIENT_SOURCE, f"{code}: {message.splitlines()[0] if message else ''}")
    payload = result.structured_content
    try:
        if not payload and texts:
            payload = json.loads(texts[0])
        return ToolResult.model_validate(payload)
    except Exception as exc:  # noqa: BLE001
        return failed(tool, CLIENT_SOURCE, f"MCP_ERROR: 無法解析工具結果：{type(exc).__name__}: {exc}")


@dataclass
class _Session:
    """一個 Server 子行程的連線狀態；只在背景事件迴圈中被修改（alive 例外）。"""

    name: str
    queue: asyncio.Queue | None = None
    task: asyncio.Task | None = None
    tools: list[Any] = field(default_factory=list)
    alive: bool = False
    protocol_version: str | None = None


class StdioCaller(_PrimitivesMixin):
    """以 stdio 啟動 Server 子行程，並在背景執行緒的 asyncio 迴圈中維持 fastmcp Client 連線。

    每個 Server 一個常駐的 worker task：在同一個 task 內 `async with Client(...)`，依序處理佇列中的請求
    （anyio 的 cancel scope 必須在同一個 task 進出）。佇列中的請求為 (runner, future, fatal)：
    工具呼叫的任何例外都結束連線（下一次重新啟動）；Resources／Prompts 的協定錯誤（MCPError，例如找不到）
    只回報給呼叫端，不結束連線。
    """

    def __init__(
        self,
        servers: list[str] | None = None,
        *,
        start_timeout_s: float | None = None,
        call_timeout_s: float | None = None,
        log_dir: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """啟動指定的 Server（預設四個）並建立工具對照表。

        逾時預設讀 config 的 mcp 區段；log_dir 有值時，各 Server 的 stderr 寫到 <log_dir>/<server>.log，
        否則寫到本行程的 stderr；env 預設為目前環境變數（子行程因此讀到同一個 FINLIT_CONFIG_PATH）。
        任一 Server 無法啟動或工具名稱重複時，關閉已啟動的 Server 並丟出 MCPStartError。
        """
        cfg = load_config().mcp
        self.start_timeout_s = start_timeout_s if start_timeout_s is not None else cfg.start_timeout_s
        self.call_timeout_s = call_timeout_s if call_timeout_s is not None else cfg.call_timeout_s
        self.log_dir = log_dir
        self.env = {**(env if env is not None else os.environ), "PYTHONIOENCODING": "utf-8"}
        self.env.setdefault("FASTMCP_LOG_LEVEL", "WARNING")   # Server 的 INFO 紀錄不寫進 stderr
        self._names = list(servers or ALL_SERVERS)
        self._sessions = {name: _Session(name) for name in self._names}
        self._prompt_servers: dict[str, str] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="finlit-mcp-client", daemon=True)
        self._thread.start()
        try:
            for name in self._names:
                self._start(name)
            self._servers = _tool_map({name: [t.name for t in self._sessions[name].tools] for name in self._names})
        except Exception as exc:
            self.close()
            raise exc if isinstance(exc, MCPStartError) else MCPStartError(str(exc)) from exc
        self._schemas: dict[str, dict] = {}
        self._accepted: dict[str, set[str]] = {}
        for name in self._names:
            self._index_tools(name)

    # ----- 背景迴圈內執行的協程 -----

    def _transport(self, name: str) -> Any:
        """建立一個 Server 的 StdioTransport（每次啟動都是新的子行程）。"""
        from fastmcp.client.transports import StdioTransport

        log_file = None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_file = self.log_dir / f"{name}.log"
        return StdioTransport(
            command=sys.executable,
            args=["-m", SERVER_MODULES[name]],
            env=self.env,
            cwd=str(PROJECT_ROOT),
            keep_alive=False,
            log_file=log_file,
        )

    async def _serve(self, session: _Session, ready: asyncio.Future) -> None:
        """worker：連線、列出工具，之後依序處理佇列中的 (runner, future, fatal)；連線中斷就結束。"""
        from fastmcp import Client
        from mcp.shared.exceptions import MCPError

        queue: asyncio.Queue = asyncio.Queue()
        session.queue = queue
        try:
            async with Client(self._transport(session.name), mode=MCP_PROTOCOL, timeout=self.call_timeout_s,
                              init_timeout=self.start_timeout_s) as client:
                session.protocol_version = client.protocol_version
                session.tools = await client.list_tools()
                session.alive = True
                if not ready.done():
                    ready.set_result(True)
                while True:
                    job = await queue.get()
                    if job is None:
                        return
                    runner, future, fatal = job
                    try:
                        result = await runner(client)
                    except Exception as exc:  # 回報給呼叫端；工具呼叫或連線錯誤時結束這個 worker
                        if not future.done():
                            future.set_exception(exc)
                        if fatal or not isinstance(exc, MCPError):
                            raise
                        continue
                    if not future.done():
                        future.set_result(result)
        except BaseException as exc:  # noqa: BLE001 — 包含取消；記錄後讓 worker 結束
            if not ready.done():
                ready.set_exception(MCPStartError(f"{session.name} 無法啟動：{type(exc).__name__}: {exc}"))
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            session.alive = False
            while not queue.empty():
                job = queue.get_nowait()
                if job is not None and not job[1].done():
                    job[1].set_exception(ConnectionError(f"{session.name} 已結束"))

    async def _launch(self, session: _Session) -> None:
        """在背景迴圈中建立 worker task 並等待它完成連線（start_timeout_s）。"""
        ready: asyncio.Future = self._loop.create_future()
        session.task = self._loop.create_task(self._serve(session, ready))
        try:
            await asyncio.wait_for(asyncio.shield(ready), timeout=self.start_timeout_s)
        except asyncio.TimeoutError as exc:
            session.task.cancel()
            raise MCPStartError(f"{session.name} 啟動逾時（{self.start_timeout_s} 秒）") from exc

    async def _submit(self, session: _Session, tool: str, args: dict) -> Any:
        """把工具呼叫放進 worker 的佇列並等待結果（任何例外都會結束連線）。"""

        def runner(client: Any) -> Any:
            """呼叫工具。"""
            return client.call_tool(tool, args, raise_on_error=False, timeout=self.call_timeout_s)

        return await self._enqueue(session, runner, fatal=True)

    async def _enqueue(self, session: _Session, runner: ClientRunner, fatal: bool) -> Any:
        """把 (runner, future, fatal) 放進 worker 的佇列並等待結果。"""
        if not session.alive or session.queue is None:
            raise ConnectionError(f"{session.name} 未連線")
        future: asyncio.Future = self._loop.create_future()
        await session.queue.put((runner, future, fatal))
        return await future

    async def _stop(self, session: _Session) -> None:
        """請 worker 結束；逾時就取消 task（會關閉子行程）。"""
        task = session.task
        if task is None or task.done():
            return
        if session.queue is not None and session.alive:
            await session.queue.put(None)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except Exception:  # noqa: BLE001 — 逾時或 worker 異常
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5)
            except BaseException:  # noqa: BLE001
                pass

    # ----- 同步 API -----

    def _run(self, coro: Any, timeout: float) -> Any:
        """在背景迴圈執行協程並同步等待結果。"""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=timeout)

    def _start(self, name: str) -> None:
        """啟動（或重新啟動）一個 Server；失敗時丟出 MCPStartError。"""
        session = self._sessions[name]
        try:
            self._run(self._stop(session), timeout=15)
        except Exception:  # noqa: BLE001
            pass
        self._run(self._launch(session), timeout=self.start_timeout_s + 5)

    def _index_tools(self, name: str) -> None:
        """依 Server 回報的工具建立 OpenAI 定義與可接受參數表。"""
        for tool in self._sessions[name].tools:
            schema = tool.input_schema or {}
            self._schemas[tool.name] = to_openai_tool(tool.name, tool.description, schema)
            self._accepted[tool.name] = set(schema.get("properties", {}))

    def tool_names(self) -> list[str]:
        """回傳全部工具名稱。"""
        return list(self._servers)

    def server_of(self, tool: str) -> str:
        """回傳工具所屬的 Server 名稱；未知工具丟出 KeyError。"""
        return self._servers[tool]

    def openai_tools(self, names: list[str]) -> list[dict]:
        """回傳指定工具的 OpenAI 定義（已移除綁定參數）。"""
        return _openai_tools(names, self._schemas)

    def call(self, tool: str, args: dict, bound: dict) -> ToolResult:
        """同步呼叫一個工具；永遠不丟例外。Server 已結束時先重新啟動一次再呼叫。"""
        server = self._servers.get(tool)
        if server is None:
            return failed(tool, CLIENT_SOURCE, f"UNKNOWN_TOOL: 沒有工具 {tool}")
        if self._closed:
            return failed(tool, CLIENT_SOURCE, "MCP_ERROR: MCP Client 已關閉")
        session = self._sessions[server]
        payload = prepare_args(args, bound, self._accepted.get(tool, set()))
        with self._lock:
            if not session.alive:
                try:
                    self._start(server)
                except Exception as exc:  # noqa: BLE001
                    return failed(tool, CLIENT_SOURCE, f"MCP_ERROR: {server} 重新啟動失敗：{exc}")
            future = asyncio.run_coroutine_threadsafe(self._submit(session, tool, payload), self._loop)
            try:
                result = future.result(timeout=self.call_timeout_s + 1)
            except FutureTimeout:
                future.cancel()
                self._kill(session)
                return failed(tool, CLIENT_SOURCE, f"MCP_TIMEOUT: {tool} 超過 {self.call_timeout_s} 秒")
            except Exception as exc:  # noqa: BLE001
                self._kill(session)
                if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                    return failed(tool, CLIENT_SOURCE, f"MCP_TIMEOUT: {tool} 超過 {self.call_timeout_s} 秒")
                return failed(tool, CLIENT_SOURCE, f"MCP_ERROR: {server}：{type(exc).__name__}: {exc}")
        parsed = parse_call_result(tool, result)
        if parsed.error and "timed out" in parsed.error.lower():
            self._kill(session)
            return failed(tool, CLIENT_SOURCE, f"MCP_TIMEOUT: {tool} 超過 {self.call_timeout_s} 秒")
        return parsed

    def _primitive_servers(self) -> list[str]:
        """已啟動的 Server 名稱。"""
        return list(self._names)

    def _with_client(self, server: str, runner: ClientRunner) -> Any:
        """在該 Server 的連線上執行 runner（Resources／Prompts 用）；Server 已結束時先重新啟動一次。

        協定錯誤（MCPError）原樣丟出且不結束連線；逾時為 MCP_TIMEOUT、連線錯誤為 MCP_ERROR（都會結束連線）。
        """
        from mcp.shared.exceptions import MCPError

        if self._closed:
            raise _OpError("MCP_ERROR", "MCP Client 已關閉")
        session = self._sessions[server]
        with self._lock:
            if not session.alive:
                try:
                    self._start(server)
                except Exception as exc:  # noqa: BLE001
                    raise _OpError("MCP_ERROR", f"{server} 重新啟動失敗：{exc}") from exc
            future = asyncio.run_coroutine_threadsafe(self._enqueue(session, runner, fatal=False), self._loop)
            try:
                return future.result(timeout=self.call_timeout_s + 1)
            except FutureTimeout as exc:
                future.cancel()
                self._kill(session)
                raise _OpError("MCP_TIMEOUT", f"{server} 超過 {self.call_timeout_s} 秒") from exc
            except MCPError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._kill(session)
                raise _OpError("MCP_ERROR", f"{server}：{type(exc).__name__}: {exc}") from exc

    def _kill(self, session: _Session) -> None:
        """標記 Server 已結束並關閉 worker（下一次呼叫會重新啟動）。"""
        session.alive = False
        try:
            self._run(self._stop(session), timeout=15)
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        """關閉全部 Server 子行程與背景迴圈；可重複呼叫。"""
        if self._closed:
            return
        self._closed = True
        for session in self._sessions.values():
            try:
                self._run(self._stop(session), timeout=15)
            except Exception:  # noqa: BLE001
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


# ---------- 行程內單例 ----------

_caller: ToolCaller | None = None
_caller_lock = threading.Lock()


def get_caller() -> ToolCaller:
    """依 config 的 mcp.transport 建立並快取 ToolCaller（行程內單例，Streamlit 每次 rerun 共用）；行程結束時自動關閉。"""
    global _caller
    with _caller_lock:
        if _caller is None:
            transport = load_config().mcp.transport
            # 能力憑證的金鑰要在啟動 Server 子行程之前寫入環境變數，子行程才會繼承（決策 D-11）
            from shared.plan.capability import ensure_secret

            ensure_secret()
            _caller = StdioCaller() if transport == "stdio" else InProcessCaller()
            atexit.register(close_caller)
        return _caller


def close_caller() -> None:
    """關閉並清除單例（測試或切換設定時使用）。"""
    global _caller
    with _caller_lock:
        if _caller is not None:
            _caller.close()
            _caller = None
