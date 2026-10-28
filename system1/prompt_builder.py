"""System 1 的提示詞組裝：一個 system 訊息（含參考資料與市場資料）+ 最近 max_turns 輪歷史 + 本輪問題。"""

from shared.config import PROJECT_ROOT, load_config
from shared.schemas import Chunk, Turn

NO_CHUNKS = "（無）"
NO_MARKET_DATA = "（無）"


def format_chunks(chunks: list[Chunk]) -> str:
    """把檢索段落轉成「【標題】內文」逐段串接；沒有段落時回傳「（無）」。"""
    if not chunks:
        return NO_CHUNKS
    return "\n".join(f"【{chunk.title}】{chunk.text}" for chunk in chunks)


def recent_history(history: list[Turn], max_turns: int) -> list[Turn]:
    """取最近 max_turns 輪歷史；一問一答算一輪，也就是最後 max_turns × 2 則訊息。"""
    if max_turns <= 0:
        return []
    return history[-max_turns * 2:]


def build_messages(
    question: str, history: list[Turn], chunks: list[Chunk], market_text: str
) -> list[dict]:
    """組出送給 LLM 的訊息；檢索內容與市場資料併入開頭唯一的 system 訊息，不加任何分隔標記。

    market_text 為空字串時，{market_data} 替換成「（無）」。
    """
    cfg = load_config()
    template = (PROJECT_ROOT / cfg.system1.prompt_file).read_text(encoding="utf-8")
    system_prompt = (
        template.replace("{retrieved_chunks}", format_chunks(chunks))
        .replace("{market_data}", market_text or NO_MARKET_DATA)
        .rstrip()
    )

    return [
        {"role": "system", "content": system_prompt},
        *({"role": turn.role, "content": turn.content}
          for turn in recent_history(history, cfg.history.max_turns)),
        {"role": "user", "content": question},
    ]
