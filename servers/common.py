"""四個 MCP Server 共用的工具：ToolResult 的建立函式、時間戳記、錯誤攔截與 FastMCP 註冊。

共同規則（架構書 v3 第 5.2 節）：
- 每個 Server 模組分兩層：模組層級的普通函式（回傳 ToolResult，可直接 import 測試）與 build_server()。
- 普通函式永遠不丟例外：參數驗證失敗回傳 BAD_ARGS，其他錯誤回傳 INTERNAL（都是 status="failed"）。
- stdout 只給 MCP 協定使用；紀錄一律寫 stderr（log()）。
- 綁定參數（BOUND_PARAMS）由 Coordinator 注入，MCP Client 會把它們從提供給 LLM 的工具定義中移除，
  LLM 送來的同名參數一律被丟棄或覆寫。
"""

import functools
import inspect
import logging
import os
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import ValidationError, validate_call

from shared.schemas import ToolResult

DEFAULT_TZ = "Asia/Taipei"

# 由 Coordinator 注入、LLM 看不到也改不了的參數：
# - user_id：finlit-learner 只能存取這位使用者
# - account_id：finlit-sim 的練習工具只能查這個帳戶
# - caller：finlit-learner 的 update_profile 用來分辨 Coordinator 與 Agent（預設 agent，Agent 不能寫 completed_exercises）；
#   finlit-profile、finlit-practice 用來記錄存取者
# - cap：理財規劃的短效能力憑證（docs/spec/architecture_plan.md 第 6.3 節），profile 類工具只從憑證取得 profile_id
# - view：輔助 Agent 的檢視方式，只決定回傳內容的格式，不放寬權限（docs/spec/architecture_client.md 第 2.1 節）
BOUND_PARAMS: frozenset[str] = frozenset({"user_id", "account_id", "caller", "cap", "view"})

# 只能由 Coordinator 呼叫、不提供給 LLM 的工具（MCP Client 的 openai_tools() 一律排除）
COORDINATOR_ONLY: frozenset[str] = frozenset({"compare_strategies", "log_attempt"})

ToolFn = Callable[..., ToolResult]


def now_iso() -> str:
    """回傳目前時間的 ISO 8601 字串（台北時區，取 config 的 timezone，讀不到時用 Asia/Taipei）。"""
    try:
        from shared.config import load_config

        tz = load_config().timezone
    except Exception:
        tz = DEFAULT_TZ
    return datetime.now(ZoneInfo(tz)).isoformat(timespec="seconds")


def ok(
    tool: str,
    source: str,
    data: dict,
    data_date: str | None = None,
    status: Literal["ok", "snapshot"] = "ok",
) -> ToolResult:
    """建立成功的 ToolResult；status 為 snapshot 代表資料來自離線快照。"""
    return ToolResult(
        tool=tool, status=status, source=source, retrieved_at=now_iso(), data_date=data_date,
        data=data, error=None,
    )


def failed(tool: str, source: str, error: str) -> ToolResult:
    """建立失敗的 ToolResult；error 格式為「代碼: 說明」，例如 NOT_FOUND: 找不到 9999。"""
    return ToolResult(
        tool=tool, status="failed", source=source, retrieved_at=now_iso(), data_date=None, data={},
        error=error,
    )


def error_code(result: ToolResult) -> str | None:
    """取出失敗結果的錯誤代碼（冒號前的部分）；成功時回傳 None。"""
    if result.error is None:
        return None
    return result.error.split(":", 1)[0].strip()


def log(server: str, message: str) -> None:
    """把一行紀錄寫到 stderr（stdout 保留給 MCP 協定）。"""
    print(f"[{server}] {message}", file=sys.stderr, flush=True)


def _short_validation(exc: ValidationError) -> str:
    """把 pydantic 驗證錯誤整理成一行：「參數: 原因」以分號串接。"""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg', '')}")
    return "；".join(parts)


def tool_function(source: str) -> Callable[[ToolFn], ToolFn]:
    """把普通函式包成「永遠不丟例外」的工具函式。

    - 先以 pydantic validate_call 依型別註記驗證與轉換參數（與 MCP 層的驗證一致），
      型別不符、缺少或多出參數時回傳 failed（BAD_ARGS）。
    - 函式內丟出的 ValueError 視為參數不合法（BAD_ARGS），其他例外回傳 failed（INTERNAL）。
    source 是失敗時 ToolResult.source 的值。
    """

    def decorate(fn: ToolFn) -> ToolFn:
        """回傳包裝後的函式；保留原函式的名稱、docstring 與簽名（FastMCP 依此產生工具定義）。"""
        validated = validate_call(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> ToolResult:
            """執行工具並攔截所有例外。"""
            try:
                return validated(*args, **kwargs)
            except ValidationError as exc:
                return failed(fn.__name__, source, f"BAD_ARGS: {_short_validation(exc)}")
            except ValueError as exc:
                return failed(fn.__name__, source, f"BAD_ARGS: {exc}")
            except Exception as exc:  # noqa: BLE001 — 工具不得丟例外
                return failed(fn.__name__, source, f"INTERNAL: {type(exc).__name__}: {exc}")

        return wrapper

    return decorate


def as_mcp_tool(fn: ToolFn) -> Callable[..., dict]:
    """把回傳 ToolResult 的普通函式包成回傳 dict 的函式，供 FastMCP 註冊（MCP 層回傳 model_dump(mode="json")）。"""

    @functools.wraps(fn)
    def tool(**kwargs: Any) -> dict:
        """呼叫普通函式並把 ToolResult 轉成 JSON 相容的 dict。"""
        return fn(**kwargs).model_dump(mode="json")

    # FastMCP 依簽名產生工具定義：保留參數、把回傳型別改成 dict（不跟隨 __wrapped__，避免輸出被當成 ToolResult 序列化）
    tool.__signature__ = inspect.signature(fn).replace(return_annotation=dict)  # type: ignore[attr-defined]
    tool.__annotations__ = {**getattr(fn, "__annotations__", {}), "return": dict}
    del tool.__wrapped__  # type: ignore[attr-defined]
    return tool


def resource_json(result: ToolResult) -> str:
    """Resource 的內容：ToolResult 的 JSON 字串（與工具回傳相同的欄位，附 source、retrieved_at、data_date）。"""
    return result.model_dump_json()


NO_THINK = "/no_think"


def with_task(template: str, task: str) -> str:
    """Prompt 的內容：提示詞範本原文加上本次任務；範本結尾的 /no_think 移到最後（範本的規則文字不變）。"""
    body = template.rstrip()
    tail = ""
    if body.endswith(NO_THINK):
        body, tail = body[: -len(NO_THINK)].rstrip(), f"\n\n{NO_THINK}"
    return f"{body}\n\n{task.strip()}{tail}\n"


def render_prompt(build: Callable[..., str], **kwargs: Any) -> str:
    """執行 Prompt 的內容函式；ValueError 轉成 fastmcp 的 PromptError（訊息為「BAD_ARGS: 說明」，只記 DEBUG 紀錄）。"""
    from fastmcp.exceptions import PromptError

    try:
        return build(**kwargs)
    except ValueError as exc:
        raise PromptError(f"BAD_ARGS: {exc}", log_level=logging.DEBUG) from exc


def register_tools(mcp: Any, tools: list[ToolFn]) -> None:
    """把普通函式逐一註冊成 FastMCP 工具；工具名稱等於函式名稱。"""
    for fn in tools:
        mcp.tool(name=fn.__name__)(as_mcp_tool(fn))


def run_stdio(server: Any, name: str) -> None:
    """以 stdio 啟動 Server；先在 stderr 記下 pid（整合測試用來模擬 Server 被終止）。"""
    log(name, f"start pid={os.getpid()}")
    server.run(transport="stdio", show_banner=False)
