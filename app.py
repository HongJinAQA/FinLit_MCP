"""FinLit 理財助教（System 1）的 Streamlit 介面；只負責畫面，問答邏輯都交給 answer()。

啟動方式（專案根目錄）：.venv\\Scripts\\python.exe -m streamlit run app.py
"""

import uuid
from typing import Literal

import streamlit as st
from pydantic import BaseModel

from shared.schemas import Turn
from system1.answer import answer

DEMO_USERS = ["demo-ya", "demo-che"]
QUOTA_MESSAGE = "今日免費額度已用完，請於台灣時間早上 8 點後再試。"


class ChatMessage(BaseModel):
    """畫面上的一則訊息；助教訊息另外帶引用段落與耗時。"""

    role: Literal["user", "assistant"]
    content: str
    sources: list[str] = []
    latency_ms: int | None = None
    ok: bool = True        # 助教回答是否成功；失敗的那一輪不送進對話歷史


def new_session() -> None:
    """開始新的對話：產生新的 session_id 並清空訊息。"""
    st.session_state.session_id = uuid.uuid4().hex
    st.session_state.messages = []


def history_turns(messages: list[ChatMessage]) -> list[Turn]:
    """把畫面訊息轉成送給 answer() 的歷史；只保留回答成功的一問一答。"""
    turns: list[Turn] = []
    for question, reply in zip(messages[::2], messages[1::2]):
        if reply.ok:
            turns.append(Turn(role="user", content=question.content))
            turns.append(Turn(role="assistant", content=reply.content))
    return turns


def render(message: ChatMessage) -> None:
    """顯示一則訊息；助教訊息下方加上可收合的引用段落與耗時。"""
    with st.chat_message(message.role):
        # Streamlit 會把成對的 $ 當成 LaTeX，金額會被吃掉，所以先跳脫
        st.markdown(message.content.replace("$", "\\$"))
        if message.role == "assistant" and message.latency_ms is not None:
            with st.expander("引用段落與耗時"):
                if message.sources:
                    st.markdown("\n".join(f"- {source}" for source in message.sources))
                else:
                    st.markdown("（沒有引用段落）")
                st.caption(f"耗時 {message.latency_ms / 1000:.1f} 秒")


def main() -> None:
    """畫出整個頁面並處理一次提問。"""
    st.set_page_config(page_title="FinLit 理財助教", page_icon="💰")
    if "session_id" not in st.session_state:
        new_session()

    with st.sidebar:
        st.header("設定")
        user_id = st.radio("展示帳號", DEMO_USERS, key="user_id")
        if st.button("清除對話"):
            new_session()
        st.caption(f"對話 ID：{st.session_state.session_id[:8]}")

    st.title("FinLit 理財助教")
    st.caption("System 1 · 教育用途，不提供個人化投資建議")

    for message in st.session_state.messages:
        render(message)

    question = st.chat_input("輸入理財問題…")
    if not question:
        return

    history = history_turns(st.session_state.messages)
    asked = ChatMessage(role="user", content=question)
    st.session_state.messages.append(asked)
    render(asked)

    with st.spinner("助教思考中…"):
        result = answer(user_id, question, history, st.session_state.session_id)

    quota_used_up = result.error is not None and result.error.startswith("QuotaExceededError")
    reply = ChatMessage(
        role="assistant",
        content=QUOTA_MESSAGE if quota_used_up else result.text,
        sources=[f"{chunk.title}（{chunk.chunk_id}）" for chunk in result.retrieved],
        latency_ms=result.latency_ms,
        ok=result.error is None,
    )
    st.session_state.messages.append(reply)
    render(reply)


main()
