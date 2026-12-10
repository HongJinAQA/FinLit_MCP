"""畫面共用的輸入元件（docs/spec/architecture_daily.md 第 16.2 節）；只負責畫面。

- money_input：顯示千分位的金額輸入框。st.number_input 不支援千分位格式，所以改用 st.text_input（決策 D-90）。
"""

import re

import streamlit as st

_MONEY_CHARS = re.compile(r"[,\s元，]")


def parse_money(text: str) -> int | None:
    """把輸入的金額文字轉成整數（接受逗號、空白與「元」）；不是整數時回傳 None。"""
    clean = _MONEY_CHARS.sub("", str(text or ""))
    if clean == "":
        return 0
    if not re.fullmatch(r"\d+", clean):
        return None
    return int(clean)


def _reformat(key: str) -> None:
    """失焦或送出後把輸入框重新排成千分位（不合法的輸入保留原樣，讓使用者看得到錯在哪）。"""
    value = parse_money(st.session_state.get(key, ""))
    if value is not None:
        st.session_state[key] = f"{value:,}"


def money_input(label: str, value: int, key: str, min_value: int = 0, max_value: int | None = None,
                disabled: bool = False, help: str | None = None) -> int:  # noqa: A002 — 和 Streamlit 的參數同名
    """千分位的金額輸入框；回傳整數。不合法或超出範圍時顯示錯誤並回傳 value（上一個值）。"""
    if key not in st.session_state:
        st.session_state[key] = f"{int(value):,}"
    text = st.text_input(f"{label}（元）", key=key, disabled=disabled, help=help, on_change=_reformat, args=(key,))
    parsed = parse_money(text)
    if parsed is None:
        st.error(f"「{label}」請輸入整數金額，例如 12,000")
        return int(value)
    if parsed < min_value or (max_value is not None and parsed > max_value):
        bound = f"不能小於 {min_value:,} 元" if max_value is None else f"要介於 {min_value:,} 到 {max_value:,} 元"
        st.error(f"「{label}」{bound}")
        return int(value)
    return parsed
