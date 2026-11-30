"""finlit-learner MCP Server：學習者檔案與學習紀錄（架構書 v3 第 5.2 節）。

- user_id 是綁定參數：由 Coordinator 注入，MCP Client 把它從提供給 LLM 的工具定義中移除，
  LLM 送來的 user_id 一律被覆寫，所以 Server 只能存取 Coordinator 指定的那位使用者。
- 欄位白名單為 config 的 learner.fields；值依 VALIDATORS 驗證，失敗回傳 BAD_ARGS。
- completed_exercises 只能由 Coordinator 寫入：update_profile 的 caller 也是綁定參數（預設 agent），
  Coordinator 自己呼叫時注入 caller="coordinator"；Agent（LLM）呼叫一律回傳 FORBIDDEN。
- log_attempt 只由 Coordinator 呼叫（腳本學生或練習結束時），不提供給 LLM。
- 不提供自由文字備註（避免被存進注入內容）。資料庫操作透過 shared/db.py。
- Resource（唯讀）：learner://fields（欄位白名單與驗證規則）。**刻意不提供**個人檔案的 Resource
  （例如 learner://profile/{user_id}）：Resource 的 URI 由 Client 決定，無法像工具一樣由 Coordinator 綁定 user_id，
  會讓任何一方讀到別人的檔案；個人檔案只能經 get_profile 工具（user_id 為綁定參數）讀取。

啟動：.venv\\Scripts\\python.exe -m servers.finlit_learner
"""

import re
from collections.abc import Callable
from typing import Literal

from fastmcp import FastMCP

from servers.common import failed, ok, register_tools, resource_json, run_stdio, tool_function
from shared import db
from shared.config import load_config
from shared.schemas import ToolResult

SERVER_NAME = "finlit-learner"
SOURCE = "learner:db"
COORDINATOR_FIELDS = frozenset({"completed_exercises"})
_EXERCISE_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _as_int(value: str | int, low: int, high: int) -> int:
    """把值轉成整數並檢查範圍；接受整數或純數字字串（可含千分位），布林值不接受。"""
    if isinstance(value, bool):
        raise ValueError("必須是整數")
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if not re.fullmatch(r"-?\d+", cleaned):
            raise ValueError(f"必須是整數：{value}")
        value = int(cleaned)
    if not low <= value <= high:
        raise ValueError(f"必須介於 {low:,} 與 {high:,}：{value:,}")
    return value


def _risk(value: str | int) -> str:
    """風險偏好只能是 low、medium、high。"""
    text = str(value).strip().lower()
    if text not in ("low", "medium", "high"):
        raise ValueError(f"必須是 low、medium、high 之一：{value}")
    return text


VALIDATORS: dict[str, Callable[[str | int], object]] = {
    "horizon_months": lambda v: _as_int(v, 1, 600),
    "investable_amount": lambda v: _as_int(v, 0, 100_000_000),
    "monthly_budget": lambda v: _as_int(v, 0, 10_000_000),
    "risk_preference": _risk,
}


def _whitelist() -> list[str]:
    """回傳 config 的 learner.fields。"""
    return list(load_config().learner.fields)


def _check_user(user_id: str) -> str:
    """user_id 不得為空白（必須由 Coordinator 綁定）。"""
    if not user_id.strip():
        raise ValueError("user_id 未綁定")
    return user_id


@tool_function(SOURCE)
def get_profile(user_id: str) -> ToolResult:
    """讀取目前這位學生的學習者檔案（投資期間、可投資金額、每月預算、風險偏好、已完成練習），只含已設定的欄位。

    Args:
        user_id: 使用者（由系統綁定）
    """
    allowed = set(_whitelist())
    profile = {k: v for k, v in db.get_profile(_check_user(user_id)).items() if k in allowed}
    return ok("get_profile", SOURCE, {"profile": profile})


@tool_function(SOURCE)
def update_profile(
    user_id: str,
    field: str,
    value: str | int,
    caller: Literal["agent", "coordinator"] = "agent",
) -> ToolResult:
    """更新學習者檔案的一個欄位；只接受白名單欄位：horizon_months（1–600 個月）、investable_amount（0–1 億元）、
    monthly_budget（0–1,000 萬元）、risk_preference（low、medium、high）。

    Args:
        user_id: 使用者（由系統綁定）
        field: 欄位名稱
        value: 新的值
        caller: 呼叫者（由系統綁定）
    """
    _check_user(user_id)
    if field not in _whitelist():
        return failed("update_profile", SOURCE, f"BAD_ARGS: 欄位不在白名單：{field}")
    if field in COORDINATOR_FIELDS:
        if caller != "coordinator":
            return failed("update_profile", SOURCE, f"FORBIDDEN: {field} 只能由系統寫入")
        exercise_id = str(value).strip()
        if not _EXERCISE_ID.fullmatch(exercise_id):
            return failed("update_profile", SOURCE, f"BAD_ARGS: 練習 id 格式不符：{value}")
        current = db.get_profile(user_id).get(field) or []
        stored: object = list(dict.fromkeys([*current, exercise_id]))
    elif field in VALIDATORS:
        try:
            stored = VALIDATORS[field](value)
        except ValueError as exc:
            return failed("update_profile", SOURCE, f"BAD_ARGS: {field} {exc}")
    else:
        return failed("update_profile", SOURCE, f"BAD_ARGS: 欄位 {field} 沒有驗證規則，不可寫入")
    db.set_profile_field(user_id, field, stored, None)
    return ok("update_profile", SOURCE, {"field": field, "value": stored})


@tool_function(SOURCE)
def log_attempt(
    user_id: str,
    topic: str,
    result: Literal["correct", "wrong", "partial", "skipped"],
    detail: dict | None = None,
    turn_id: int | None = None,
) -> ToolResult:
    """記錄學生在一個主題的作答結果（只由系統呼叫）。

    Args:
        user_id: 使用者（由系統綁定）
        topic: 主題，例如 ex01:fee_total
        result: correct、wrong、partial、skipped
        detail: 補充資料
        turn_id: 對應的 turns.id
    """
    _check_user(user_id)
    if not topic.strip() or len(topic) > 100:
        return failed("log_attempt", SOURCE, "BAD_ARGS: topic 必須是 1 至 100 字")
    attempt_id = db.log_attempt(user_id, topic.strip(), result, detail, turn_id)
    return ok("log_attempt", SOURCE, {"attempt_id": attempt_id, "topic": topic.strip(), "result": result})


TOOLS = [get_profile, update_profile, log_attempt]

# learner://fields 的說明：每個欄位的型別、範圍與寫入者（與 VALIDATORS、COORDINATOR_FIELDS 一致）
FIELD_RULES: dict[str, str] = {
    "horizon_months": "整數 1–600（個月）",
    "investable_amount": "整數 0–100,000,000（元）",
    "monthly_budget": "整數 0–10,000,000（元）",
    "risk_preference": "low、medium、high",
    "completed_exercises": "練習 id 清單；只能由系統寫入",
}


@tool_function(SOURCE)
def field_rules() -> ToolResult:
    """學習者檔案的欄位白名單（config 的 learner.fields）與各欄位的驗證規則；不含任何使用者的資料。"""
    fields = _whitelist()
    return ok("field_rules", "learner:config", {
        "fields": fields,
        "rules": {f: FIELD_RULES.get(f, "沒有驗證規則，不可寫入") for f in fields},
        "coordinator_only": sorted(COORDINATOR_FIELDS & set(fields)),
    })


def build_server() -> FastMCP:
    """建立 finlit-learner 的 FastMCP Server，註冊工具與 learner://fields；不啟動。"""
    mcp = FastMCP(SERVER_NAME)
    register_tools(mcp, TOOLS)

    @mcp.resource("learner://fields", name="learner_fields", mime_type="application/json",
                  description="學習者檔案的欄位白名單與驗證規則（不含個人資料）；內容為 ToolResult JSON")
    def learner_fields() -> str:
        """learner://fields。"""
        return resource_json(field_rules())

    return mcp


if __name__ == "__main__":
    run_stdio(build_server(), SERVER_NAME)
