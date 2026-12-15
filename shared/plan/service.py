"""理財檔案的讀寫與衍生資料（docs/spec/architecture_plan.md 第 6、8.1 節）。

- 資料庫一律透過 shared/db.py；這裡負責 PlanProfile 與 dict 的轉換、樂觀鎖、同意項目與待確認變更。
- 摘要與優先順序以 (profile_id, version, rule_version) 快取；儲存檔案時立即預先計算（事件驅動的預先計算）。
- 介面、MCP Server 與 Coordinator 都經過這裡，數字只有一個來源。
"""

import uuid
from typing import Literal

from shared import db
from shared.db import VersionConflict
from shared.plan import calc
from shared.plan.models import CalcResult, PlanProfile
from shared.plan.personas import load_persona
from shared.plan.resilience import TTLCache
from shared.plan.rules import PlanRules, load_rules

CONSENT_RAW = "raw_amounts"          # 允許 AI 教練讀取原始金額
CONSENT_TERMS = "terms"              # 已閱讀服務說明與揭露
CONSENT_ITEMS = (CONSENT_TERMS, CONSENT_RAW)
EXPORT_FORMAT = "finlit-plan-export/1"

# 客戶（練習角色）的檔案中玩家可以寫入的欄位：只有規劃師自己的判斷（docs/spec/architecture_client.md 第 1.4 節）
CLIENT_WRITABLE = frozenset({"priority_ranking", "worries"})
CLIENT_READ_ONLY = "客戶的資料是唯讀的，不能修改"

_cache = TTLCache(maxsize=256, ttl_s=3600)

__all__ = ["VersionConflict"]


class ClientReadOnlyError(ValueError):
    """想修改客戶的數字或目標；訊息可以直接顯示給使用者。"""

    def __init__(self) -> None:
        """固定的訊息。"""
        super().__init__(CLIENT_READ_ONLY)


def rules() -> PlanRules:
    """目前的規則。"""
    return load_rules()


def new_profile_id() -> str:
    """產生匿名的 profile_id（32 個十六進位字元）。"""
    return uuid.uuid4().hex


def create_profile(mode: Literal["persona", "self"], persona_id: str | None = None,
                   profile_id: str | None = None) -> PlanProfile:
    """建立新的理財檔案並寫入資料庫。

    練習角色模式複製角色的數字，並預設同意 AI 讀取原始金額（數字是虛構的）；自己的數字模式從空白開始，
    預設不同意。
    """
    pid = profile_id or new_profile_id()
    if mode == "persona":
        if not persona_id:
            raise ValueError("練習角色模式需要 persona_id")
        profile = load_persona(persona_id).to_profile(pid)
    else:
        profile = PlanProfile(profile_id=pid, mode="self")
    version = db.save_plan_profile(pid, profile.mode, profile.persona_id, _data(profile), -1)
    db.set_plan_consent(pid, CONSENT_RAW, mode == "persona")
    profile = profile.model_copy(update={"version": version})
    _precompute(profile)
    return profile


def _data(profile: PlanProfile) -> dict:
    """存進資料庫的內容。"""
    return profile.model_dump(mode="json")


def load_profile(profile_id: str) -> PlanProfile | None:
    """讀取理財檔案；不存在時回傳 None。"""
    row = db.get_plan_profile(profile_id)
    if row is None:
        return None
    return PlanProfile(**{**row.data, "profile_id": profile_id, "version": row.version})


def require_profile(profile_id: str) -> PlanProfile:
    """讀取理財檔案；不存在時丟出 KeyError。"""
    profile = load_profile(profile_id)
    if profile is None:
        raise KeyError(f"找不到理財檔案：{profile_id}")
    return profile


def _check_client_read_only(profile: PlanProfile) -> None:
    """資料庫中是客戶的檔案時，只有 CLIENT_WRITABLE 的欄位可以改；比較對象是資料庫目前的內容。"""
    stored = load_profile(profile.profile_id)
    if stored is None or not stored.is_client:
        return
    old, new = _data(stored), _data(profile)
    if any(old[key] != new[key] for key in old if key not in CLIENT_WRITABLE | {"version"}):
        raise ClientReadOnlyError


def save_profile(profile: PlanProfile) -> PlanProfile:
    """以樂觀鎖儲存（profile.version 必須等於資料庫目前的版本，否則丟出 VersionConflict），並預先計算摘要。

    客戶的數字與目標不能改（ClientReadOnlyError）。
    """
    PlanProfile.model_validate(profile.model_dump())        # 再驗證一次（model_copy 不會驗證）
    _check_client_read_only(profile)
    version = db.save_plan_profile(profile.profile_id, profile.mode, profile.persona_id, _data(profile),
                                   profile.version)
    saved = profile.model_copy(update={"version": version})
    _precompute(saved)
    return saved


def _key(kind: str, profile: PlanProfile) -> tuple:
    """快取鍵。"""
    return (kind, profile.profile_id, profile.version, rules().version)


def _precompute(profile: PlanProfile) -> None:
    """儲存後立即算好摘要與優先順序，放進快取。"""
    summary(profile)
    priorities(profile)


def summary(profile: PlanProfile) -> CalcResult:
    """財務健檢摘要（快取）。"""
    return _cache.get_or_compute(_key("summary", profile), lambda: calc.summarize(profile, rules()))


def priorities(profile: PlanProfile) -> CalcResult:
    """五個項目的建議順序（快取）。"""
    return _cache.get_or_compute(_key("priority", profile), lambda: calc.priority_check(profile, rules()))


def validate(profile: PlanProfile) -> CalcResult:
    """完整度與異常值。"""
    return calc.validate_profile(profile, rules())


def cache_stats() -> dict[str, int]:
    """快取的命中統計（給測試與 KPI）。"""
    return {"hits": _cache.hits, "misses": _cache.misses}


def clear_cache() -> None:
    """清空快取（測試用）。"""
    _cache.clear()


# ---------------------------------------------------------------- 同意項目


def consents(profile_id: str) -> dict[str, bool]:
    """同意項目（沒有設定過的項目為 False）。"""
    stored = db.get_plan_consents(profile_id)
    return {item: stored.get(item, False) for item in CONSENT_ITEMS}


def set_consent(profile_id: str, item: str, granted: bool) -> None:
    """設定同意項目；item 必須在 CONSENT_ITEMS。"""
    if item not in CONSENT_ITEMS:
        raise ValueError(f"未知的同意項目：{item}")
    db.set_plan_consent(profile_id, item, granted)


def raw_allowed(profile_id: str) -> bool:
    """使用者是否同意 AI 讀取原始金額。"""
    return consents(profile_id)[CONSENT_RAW]


# ---------------------------------------------------------------- 欄位變更


def parse_field(field: str) -> tuple[str, str, str | None]:
    """解析變更欄位：`income:名稱`、`expense:名稱`、`asset:名稱`、`debt:名稱:balance|annual_rate|min_payment`。"""
    parts = field.split(":")
    kind = parts[0]
    if kind in ("income", "expense", "asset") and len(parts) == 2 and parts[1]:
        return kind, parts[1], None
    if kind == "debt" and len(parts) == 3 and parts[1] and parts[2] in ("balance", "annual_rate", "min_payment"):
        return kind, parts[1], parts[2]
    raise ValueError("field 格式為 income:名稱、expense:名稱、asset:名稱或 debt:名稱:balance|annual_rate|min_payment")


def apply_field(profile: PlanProfile, field: str, value: int | float) -> PlanProfile:
    """回傳套用一個欄位變更後的新檔案（不寫入資料庫）；名稱不存在或值不合法時丟出 ValueError。"""
    kind, name, attr = parse_field(field)
    data = profile.model_dump()
    collection = {"income": "incomes", "expense": "expenses", "asset": "assets", "debt": "debts"}[kind]
    items = data[collection]
    target = next((item for item in items if item["name"] == name), None)
    if target is None:
        raise ValueError(f"找不到項目：{name}")
    key = attr or ("value" if kind == "asset" else "monthly")
    target[key] = float(value) if key == "annual_rate" else int(value)
    return PlanProfile.model_validate(data)


def propose_change(profile_id: str, field: str, value: int | float, reason: str) -> int:
    """建立待確認的變更（先檢查能否套用）；回傳 pending_id。客戶的收支、資產與負債不能改（ClientReadOnlyError）。"""
    profile = require_profile(profile_id)
    apply_field(profile, field, value)
    if profile.is_client:
        raise ClientReadOnlyError
    return db.add_pending_change(profile_id, field, value, reason)


def pending_changes(profile_id: str) -> list[dict]:
    """待確認的變更。"""
    return db.list_pending_changes(profile_id)


def decide_change(profile_id: str, change_id: int, accept: bool) -> PlanProfile:
    """使用者確認或拒絕一筆變更；確認時套用並儲存。回傳目前的檔案。

    客戶的舊變更（改版前提出的）只能拒絕，確認時丟出 ClientReadOnlyError，變更留在待確認清單。
    """
    profile = require_profile(profile_id)
    change = next((c for c in db.list_pending_changes(profile_id) if c["id"] == change_id), None)
    if change is None:
        raise KeyError(f"沒有待確認的變更 {change_id}")
    if accept:
        if profile.is_client:
            raise ClientReadOnlyError
        profile = save_profile(apply_field(profile, change["field"], change["value"]))
    db.decide_pending_change(profile_id, change_id, "applied" if accept else "rejected")
    return profile


# ---------------------------------------------------------------- 匯出、匯入、刪除


def export_data(profile_id: str) -> dict:
    """匯出一位使用者的規劃檔（未加密，決策 D-04）。"""
    profile = require_profile(profile_id)
    session = db.get_plan_session(profile_id)
    return {
        "format": EXPORT_FORMAT,
        "profile": _data(profile),
        "consents": consents(profile_id),
        "session": session[1] if session else None,
        "scenarios": db.list_plan_scenarios(profile_id),
        "months": db.list_plan_months(profile_id),
    }


def import_data(data: dict) -> str:
    """匯入規劃檔，建立一份新的 profile（新的 profile_id，不覆蓋任何既有資料）；回傳新的 profile_id。"""
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT:
        raise ValueError("不是理財規劃練習室匯出的檔案")
    pid = new_profile_id()
    profile = PlanProfile.model_validate({**data["profile"], "profile_id": pid, "version": 0})
    db.save_plan_profile(pid, profile.mode, profile.persona_id, _data(profile), -1)
    for item, granted in (data.get("consents") or {}).items():
        if item in CONSENT_ITEMS:
            db.set_plan_consent(pid, item, bool(granted))
    if isinstance(data.get("session"), dict):
        db.save_plan_session(pid, data["session"], -1)
    for sc in data.get("scenarios") or []:
        sid = db.add_plan_scenario(pid, str(sc["label"]), sc["allocation"], sc["result"], sc.get("name"),
                                   sc.get("withdrawal"))
        if sc.get("chosen"):
            db.choose_plan_scenario(pid, sid)
    for m in data.get("months") or []:
        db.insert_plan_month(pid, int(m["month"]), str(m["idem_key"]), m["planned"], m["actual"], m.get("event"),
                             m["balances"])
    return pid


def delete_all(profile_id: str) -> None:
    """刪除一位使用者的全部資料（含教練對話與存取紀錄）。"""
    db.delete_plan_data(profile_id)
