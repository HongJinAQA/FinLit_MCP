"""畫面共用的輸入元件（docs/spec/architecture_daily.md 第 16.2 節）；只負責畫面。

- money_input：顯示千分位的金額輸入框。st.number_input 不支援千分位格式，所以改用 st.text_input（決策 D-90）。
- stat_cards：數字一定完整顯示的指標卡（第 18.1 節，決策 D-114）。st.metric 在欄位變窄時會把數字截成「52,623…」。
"""

import html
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


STAT_CSS = """<style>
.fl-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr)); gap: 0.6rem 1.2rem;
            margin: 0.2rem 0 0.8rem; }
.fl-stat { min-width: 0; }
.fl-stat .fl-label { font-size: 0.875rem; opacity: 0.75; }
.fl-stat .fl-value { font-size: clamp(1.25rem, 2.1vw, 1.9rem); font-weight: 600; line-height: 1.25;
                     white-space: normal; overflow-wrap: anywhere; }
.fl-stat .fl-sub { font-size: 0.8rem; opacity: 0.75; overflow-wrap: anywhere; }
</style>"""


def stat_card_html(label: str, value: str, sub: str | None = None, tip: str | None = None) -> str:
    """一張指標卡的 HTML（全部文字先跳脫）。"""
    title = f' title="{html.escape(tip)}"' if tip else ""
    mark = " ⓘ" if tip else ""
    sub_html = f'<div class="fl-sub">{html.escape(sub)}</div>' if sub else ""
    return (f'<div class="fl-stat"{title}><div class="fl-label">{html.escape(label)}{mark}</div>'
            f'<div class="fl-value">{html.escape(value)}</div>{sub_html}</div>')


def stat_cards(items: list[tuple[str, str] | tuple[str, str, str | None] | tuple[str, str, str | None, str | None]]
               ) -> None:
    """一排指標卡：（名稱, 數值[, 小字說明[, 滑鼠提示]]）。

    不用 st.metric：它在欄位變窄時把數字截斷成「…」。這裡用自動換行的格線，視窗變窄時卡片自動排成多列，
    數字先在單位前換行，仍放不下時才在數字中間換行，任何寬度都看得到完整的數字（D-114）。
    """
    cards = "".join(stat_card_html(*item) for item in items)
    st.markdown(f'{STAT_CSS}<div class="fl-stats">{cards}</div>', unsafe_allow_html=True)
