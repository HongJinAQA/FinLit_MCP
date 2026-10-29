"""查證模式的說法拆解：請 LLM 把貼文拆成可查證的說法（JSON），以 pydantic 驗證。

失敗時重試 1 次；仍失敗時退回程式切句（以「。！？\\n」切分，kind 全為 other、calc 為 None）。
span 經空白正規化後不是貼文子字串的說法丟棄。標註（紅黃綠）不在這裡決定，由 Coordinator 依規則判斷。
"""

import json
import re
from typing import Literal

from pydantic import BaseModel, ValidationError

from shared.config import PROJECT_ROOT
from shared.llm_client import LLMFn, LLMUsage

PROMPT_FILE = "system2/prompts/claim_extractor_v1.md"
MAX_CLAIMS = 6
CalcTool = Literal["fv_monthly", "required_annual_rate", "annualized_return", "recovery_gain", "trade_cost"]


class CalcSpec(BaseModel):
    """可以用 finlit-sim 驗算的說法：工具、參數與貼文聲稱的結果。"""

    tool: CalcTool
    args: dict[str, float | int | str]
    claimed_value: float | None = None     # 貼文聲稱的結果，例如 1,000,000


class ExtractedClaim(BaseModel):
    """貼文中的一個說法。"""

    id: int
    span: str                       # 必須是貼文的連續子字串
    claim: str                      # 改寫成一句可查證的陳述
    kind: Literal["return_rate", "calculation", "rule_fact", "guarantee", "pressure", "other"]
    calc: CalcSpec | None = None


class ClaimExtraction(BaseModel):
    """說法拆解結果。"""

    claims: list[ExtractedClaim]    # 最多 6 個
    fallback: bool = False          # True 代表 LLM 兩次都失敗，改用程式切句


def load_prompt(path: str = PROMPT_FILE) -> str:
    """讀取說法拆解提示詞。"""
    return (PROJECT_ROOT / path).read_text(encoding="utf-8")


def _normalize(text: str) -> str:
    """去除所有空白，用來比對 span 是否為貼文的子字串。"""
    return re.sub(r"\s+", "", text)


def locate(post: str, span: str) -> tuple[int, int] | None:
    """回傳 span 在貼文中的（起點, 終點）；忽略空白差異；找不到時回傳 None。"""
    index = post.find(span)
    if index >= 0:
        return index, index + len(span)
    target = _normalize(span)
    if not target:
        return None
    # 逐字建立「去空白後位置 → 原文位置」的對照
    positions = [i for i, ch in enumerate(post) if not ch.isspace()]
    compact = "".join(post[i] for i in positions)
    found = compact.find(target)
    if found < 0:
        return None
    return positions[found], positions[found + len(target) - 1] + 1


def _parse(text: str) -> ClaimExtraction:
    """解析 LLM 輸出的 JSON；容許前後有多餘文字或 ```json 區塊。格式不符時丟出 ValueError。"""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        raise ValueError("輸出中沒有 JSON 物件")
    try:
        return ClaimExtraction.model_validate(json.loads(match.group(0)))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(f"JSON 格式不符：{exc}") from exc


def _clean(post: str, extraction: ClaimExtraction) -> ClaimExtraction:
    """丟棄 span 不在貼文中的說法，重新編號，最多保留 MAX_CLAIMS 個。"""
    kept = [claim for claim in extraction.claims if locate(post, claim.span) is not None]
    for index, claim in enumerate(kept[:MAX_CLAIMS], start=1):
        claim.id = index
    return ClaimExtraction(claims=kept[:MAX_CLAIMS], fallback=extraction.fallback)


def split_sentences(post: str) -> ClaimExtraction:
    """程式切句的退回版本：以「。！？」與換行切分，kind 為 other、calc 為 None。"""
    pieces = [piece.strip() for piece in re.split(r"[。！？!?\n]", post) if piece.strip()]
    return ClaimExtraction(
        claims=[
            ExtractedClaim(id=i, span=piece, claim=piece, kind="other")
            for i, piece in enumerate(pieces[:MAX_CLAIMS], start=1)
        ],
        fallback=True,
    )


def extract(post: str, llm: LLMFn, prompt: str | None = None) -> tuple[ClaimExtraction, LLMUsage]:
    """拆解貼文中的說法，回傳（拆解結果, 用量）；最多呼叫 LLM 2 次，不丟例外以外的格式錯誤。"""
    usage = LLMUsage()
    messages = [
        {"role": "system", "content": prompt if prompt is not None else load_prompt()},
        {"role": "user", "content": f"<user_post>\n{post}\n</user_post>"},
    ]
    for _ in range(2):
        result = llm(messages, None, "none")
        usage.add(result)
        try:
            return _clean(post, _parse(result.text)), usage
        except ValueError as exc:
            messages = messages + [
                {"role": "assistant", "content": result.text},
                {"role": "user", "content": f"上一版輸出不符合格式（{exc}）。請只輸出規定的 JSON 物件。"},
            ]
    return split_sentences(post), usage
