"""System 2 的 MCP Client：啟動四個 Server、同步包裝工具呼叫（架構書 v3 第 5.3 節）。

兩種實作，介面相同（ToolCaller）：
- StdioCaller：以 `sys.executable -m servers.finlit_xxx` 啟動 Server 子行程（fastmcp.Client + StdioTransport），
  在常駐背景執行緒的 asyncio 迴圈中維持連線；call() 是同步函式。
- InProcessCaller：直接呼叫 servers/*.py 的普通函式，不啟動子行程；單元測試與 mcp.transport 為 inprocess 時使用。

綁定參數（servers/common.BOUND_PARAMS：user_id、account_id、caller）：
- openai_tools() 把它們從提供給 LLM 的工具定義中移除。
- call(tool, args, bound) 先丟掉 args 中所有綁定參數名稱，再放入 bound 中該工具接受的鍵，
  所以 LLM 送來的同名參數一律無效；bound 中工具不接受的鍵會被忽略（Coordinator 可以每次都傳同一組 bound）。

call() 永遠不丟例外：未知工具為 UNKNOWN_TOOL，參數驗證失敗為 BAD_ARGS，逾時為 MCP_TIMEOUT，
子行程結束或協定錯誤為 MCP_ERROR；逾時或連線中斷後，下一次呼叫會重新啟動該 Server。
"""

import asyncio
import atexit
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, Protocol

from servers.common import BOUND_PARAMS, COORDINATOR_ONLY, failed
from shared.config import PROJECT_ROOT, load_config
from shared.schemas import ToolCallRecord, ToolResult

# Server 名稱 → 模組（python -m 的參數）
SERVER_MODULES: dict[str, str] = {
    "finlit-knowledge": "servers.finlit_knowledge",
    "finlit-market": "servers.finlit_market",
    "finlit-sim": "servers.finlit_sim",
    "finlit-learner": "servers.finlit_learner",
}
ALL_SERVERS = list(SERVER_MODULES)
CLIENT_SOURCE = "mcp"

CallerRole = Literal["coordinator", "agent", "audit"]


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


def _list_tools_in_memory(server: Any) -> list[Any]:
    """以 fastmcp 的 in-memory Client 列出 Server 的工具定義（與 stdio 版看到的定義完全相同）。

    在獨立執行緒中執行 asyncio.run()，呼叫端已有事件迴圈（例如 Streamlit、pytest-asyncio）時也能使用。
    """
    from fastmcp import Client

    async def listed() -> list[Any]:
        """連線並列出工具。"""
        async with Client(server) as client:
            return await client.list_tools()

    box: dict[str, Any] = {}

    def run() -> None:
        """在新的事件迴圈中執行。"""
        try:
            box["tools"] = asyncio.run(listed())
        except BaseException as exc:  # noqa: BLE001 — 交回呼叫端的執行緒再丟出
            box["error"] = exc

    thread = threading.Thread(target=run, name="finlit-mcp-list-tools")
    thread.start()
    thread.join()
    if "error" in box:
        raise MCPStartError(f"無法列出工具：{box['error']}") from box["error"]
    return box["tools"]


class InProcessCaller:
    """直接呼叫 servers/*.py 的普通函式，不啟動子行程；單元測試與 transport 為 inprocess 時使用。

    工具定義由各模組的 build_server() 經 in-memory Client 列出，與 stdio 版 Server 提供的定義相同。
    """

    def __init__(self, servers: list[str] | None = None) -> None:
        """載入指定的 Server 模組（預設四個），建立工具對照表；工具名稱重複時丟出 MCPStartError。"""
        self._functions: dict[str, Callable[..., ToolResult]] = {}
        self._accepted: dict[str, set[str]] = {}
        self._schemas: dict[str, dict] = {}
        names_by_server: dict[str, list[str]] = {}
        for server in servers or ALL_SERVERS:
            module = import_module(SERVER_MODULES[server])
            names_by_server[server] = [fn.__name__ for fn in module.TOOLS]
            self._functions.update({fn.__name__: fn for fn in module.TOOLS})
            for tool in _list_tools_in_memory(module.build_server()):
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


class StdioCaller:
    """以 stdio 啟動 Server 子行程，並在背景執行緒的 asyncio 迴圈中維持 fastmcp Client 連線。

    每個 Server 一個常駐的 worker task：在同一個 task 內 `async with Client(...)`，依序處理佇列中的請求
    （anyio 的 cancel scope 必須在同一個 task 進出）。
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
        """worker：連線、列出工具，之後依序處理佇列中的 (tool, args, future)；連線中斷就結束。"""
        from fastmcp import Client

        queue: asyncio.Queue = asyncio.Queue()
        session.queue = queue
        try:
            async with Client(self._transport(session.name), timeout=self.call_timeout_s,
                              init_timeout=self.start_timeout_s) as client:
                session.tools = await client.list_tools()
                session.alive = True
                if not ready.done():
                    ready.set_result(True)
                while True:
                    job = await queue.get()
                    if job is None:
                        return
                    tool, args, future = job
                    try:
                        result = await client.call_tool(tool, args, raise_on_error=False,
                                                        timeout=self.call_timeout_s)
                    except Exception as exc:  # 連線中斷或協定錯誤：回報後結束這個 worker
                        if not future.done():
                            future.set_exception(exc)
                        raise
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
                if job is not None and not job[2].done():
                    job[2].set_exception(ConnectionError(f"{session.name} 已結束"))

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
        """把請求放進 worker 的佇列並等待結果。"""
        if not session.alive or session.queue is None:
            raise ConnectionError(f"{session.name} 未連線")
        future: asyncio.Future = self._loop.create_future()
        await session.queue.put((tool, args, future))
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
