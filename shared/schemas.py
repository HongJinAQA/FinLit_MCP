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
