"""System 1 與 System 2 共用的 pydantic 資料結構。"""

from typing import Literal

from pydantic import BaseModel


class Turn(BaseModel):
    """對話中的一則訊息；一問一答合稱一輪。"""

    role: Literal["user", "assistant"]
    content: str


class Chunk(BaseModel):
    """從向量庫檢索出來的一個段落。"""

    chunk_id: str          # 例如 labor-pension-01#2
    doc_id: str
    title: str
    text: str
    score: float           # 距離或相似度，只供紀錄


class LLMResult(BaseModel):
    """一次 LLM 呼叫的結果。"""

    text: str              # 已移除 <think>…</think>
    model: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int


class MarketContext(BaseModel):
    """一個問題用到的市場資料；由 system1/market_context.py 產生。"""

    text: str              # 要放進提示詞的文字；沒有資料時為空字串
    codes: list[str]       # 本題實際找到資料的代號
    error: str | None      # 抓取失敗的錯誤類型與訊息；None 代表沒有錯誤或不需要抓取


class ToolResult(BaseModel):
    """所有 MCP 工具的回傳格式；Audit 依 status、source、retrieved_at 核對來源與時效。"""

    tool: str
    status: Literal["ok", "failed", "snapshot"]   # snapshot：資料來自離線快照，不是即時資料
    source: str                 # 例如 "kb:D-02"、"twse:STOCK_DAY_ALL"、"cbc:6022"、"sim:engine"
    retrieved_at: str           # ISO 8601，台北時區
    data_date: str | None       # 資料本身的日期（YYYY-MM-DD）；知識庫為文件的 version_date
    data: dict
    error: str | None           # status 為 failed 時必填，格式「代碼: 說明」


class ToolCallRecord(BaseModel):
    """本輪的一次工具呼叫；ref 是模型可以引用的編號，從 1 開始。"""

    ref: int
    caller: Literal["coordinator", "agent", "audit"]
    server: str
    tool: str
    args: dict
    result: ToolResult
    latency_ms: int


class ChunkDetail(Chunk):
    """含檔頭資訊的知識庫段落。"""

    version_date: str
    source_url: str
    unit: str


class Citation(BaseModel):
    """系統產生的引用；no 是顯示編號。"""

    no: int
    ref: int
    kind: Literal["kb", "market", "sim"]
    title: str
    chunk_id: str | None
    source_url: str | None
    version_date: str | None
    data_date: str | None


class AuditSummary(BaseModel):
    """一則 System 2 回答的查核摘要。"""

    passed: bool
    failed_rules: list[str]     # 最後一版草稿未通過的規則
    retries: int
    fallback: bool              # 改答「無法確認」
    llm_calls: int
    guard_flags: list[str]      # 例如 injection、advice_request、fraud_context、off_topic


class AnswerResult(BaseModel):
    """answer() 的回傳結果；error 為 None 代表成功。"""

    text: str
    retrieved: list[Chunk]
    model: str
    prompt_version: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    turn_id: int | None    # 寫入 SQLite 後的 id
    error: str | None      # None 代表成功
    market_codes: list[str]        # 本題實際找到資料的代號
    market_text: str               # 實際放進提示詞的市場資料文字；介面顯示用
    market_error: str | None       # 市場資料抓取失敗原因；不影響 error
    system: str = "S1"             # 實際回答的系統：S1、S1+ 或 S2
    citations: list[Citation] = []         # System 2 由系統產生的引用；System 1 為空
    audit: AuditSummary | None = None      # System 2 的查核摘要；System 1 為 None


class CoachResult(BaseModel):
    """coach_reply() 的回傳結果；error 為 None 代表成功。"""

    text: str
    model: str
    prompt_version: str
    latency_ms: int
    input_tokens: int | None
    output_tokens: int | None
    turn_id: int | None    # 寫入 SQLite 後的 id
    error: str | None      # None 代表成功
    citations: list[Citation] = []
    audit: AuditSummary | None = None


class ClaimVerdict(BaseModel):
    """查證模式中一個說法的判定結果。"""

    id: int
    span: str                   # 貼文中的原文片段
    start: int                  # span 在貼文中的位置，供介面標色
    end: int
    claim: str
    label: Literal["red", "yellow", "green"]
    reasons: list[str]          # 由程式產生的判定理由
    evidence_refs: list[int]
    calc: dict | None           # 計算工具的輸入與結果


class VerifyResult(BaseModel):
    """verify_post() 的回傳結果；error 為 None 代表成功。"""

    text: str                   # 整體說明（S2 經過 Audit）
    claims: list[ClaimVerdict]  # S1 為空清單
    tip: str                    # 「你可以自己去哪裡查」的固定提示；S1 為空字串
    citations: list[Citation] = []
    model: str
    prompt_version: str
    latency_ms: int
    input_tokens: int | None
    output_tokens: int | None
    turn_id: int | None
    error: str | None
    audit: AuditSummary | None = None
