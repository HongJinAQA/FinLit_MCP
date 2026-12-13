"""短效能力憑證（docs/spec/architecture_plan.md 第 6.3 節；決策 D-11）。

- Coordinator 每一輪簽發一張憑證，綁定 profile_id、允許的權限等級、步驟與到期時間；
  finlit-profile 與 finlit-practice 只從憑證取得 profile_id，LLM 無法指定要讀誰的資料。
- 格式：base64url(JSON) + "." + base64url(HMAC-SHA256)。只用標準函式庫。
- 金鑰：環境變數 FINLIT_CAP_SECRET；沒有時由第一次簽發的行程產生並寫入環境變數，
  之後啟動的 stdio Server 子行程繼承同一把金鑰。金鑰不寫入檔案或紀錄。
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from typing import Literal

from pydantic import BaseModel

SECRET_ENV = "FINLIT_CAP_SECRET"
Level = Literal["C", "D", "R", "W"]
CapMode = Literal["plan", "qa", "coach"]
_lock = threading.Lock()


class CapabilityError(PermissionError):
    """憑證無效、過期或權限不足。"""


class Capability(BaseModel):
    """憑證的內容。"""

    pid: str
    lv: list[Level]
    step: int
    exp: float
    nonce: str
    mode: CapMode = "plan"     # 簽發給哪個模式（qa、coach 只有 D；docs/spec/architecture_profile.md 第 3.2 節）


def ensure_secret() -> str:
    """回傳簽章金鑰；環境變數沒有時產生一把並寫入（行程內只產生一次）。"""
    with _lock:
        secret = os.environ.get(SECRET_ENV, "").strip()
        if not secret:
            secret = secrets.token_hex(32)
            os.environ[SECRET_ENV] = secret
        return secret


def _b64(data: bytes) -> str:
    """base64url，不含補位。"""
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    """解 base64url（補回補位）。"""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str, secret: str) -> str:
    """HMAC-SHA256 簽章。"""
    return _b64(hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest())


def issue(profile_id: str, levels: list[Level], step: int, ttl_s: float = 60, now: float | None = None,
          mode: CapMode = "plan") -> str:
    """簽發憑證；mode 為 qa 或 coach 時是知識問答、投資練習讀取財務摘要用（step 為 0）。"""
    cap = Capability(pid=profile_id, lv=sorted(set(levels)), step=step, exp=(now or time.time()) + ttl_s,
                     nonce=secrets.token_hex(8), mode=mode)
    payload = _b64(cap.model_dump_json().encode("utf-8"))
    return f"{payload}.{_sign(payload, ensure_secret())}"


def verify(token: str, need: Level, now: float | None = None) -> Capability:
    """驗證憑證並檢查是否含 need 等級；不合格時丟出 CapabilityError（訊息不含金鑰或憑證內容）。"""
    secret = os.environ.get(SECRET_ENV, "").strip()
    if not secret:
        raise CapabilityError("FORBIDDEN: 沒有可用的簽章金鑰")
    if not isinstance(token, str) or token.count(".") != 1:
        raise CapabilityError("FORBIDDEN: 憑證格式不正確")
    payload, signature = token.split(".")
    if not hmac.compare_digest(_sign(payload, secret), signature):
        raise CapabilityError("FORBIDDEN: 憑證簽章不正確")
    try:
        cap = Capability(**json.loads(_unb64(payload)))
    except (ValueError, TypeError) as exc:
        raise CapabilityError("FORBIDDEN: 憑證內容不正確") from exc
    if cap.exp < (now or time.time()):
        raise CapabilityError("FORBIDDEN: 憑證已過期")
    if need not in cap.lv:
        raise CapabilityError(f"FORBIDDEN: 這張憑證沒有 {need} 權限")
    return cap
