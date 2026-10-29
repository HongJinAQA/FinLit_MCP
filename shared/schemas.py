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
