"""畫面共用的輸入元件（docs/spec/architecture_daily.md 第 16.2 節）；只負責畫面。

- money_input：顯示千分位的金額輸入框。st.number_input 不支援千分位格式，所以改用 st.text_input（決策 D-90）。
- stat_cards：數字一定完整顯示的指標卡（第 18.1 節，決策 D-114）。st.metric 在欄位變窄時會把數字截成「52,623…」。
- run_with_progress：等待 AI 時的進度條與文字說明（試玩回饋，決策 D-144）。
- scroll_to_top、scroll_to：換頁後捲回頂端、捲到指定的容器（決策 D-145；architecture_client.md 第 7 節第 4 點）。
  按鈕處理完通常馬上 st.rerun()，所以先用 request_scroll 記下來，下一次畫面再由 run_scroll_top／run_scroll_to 執行。
- info_cards：初步分析報告的卡片（決策 D-138）。
- ai_name：AI 在畫面上的稱呼，客戶模式「督導」、self「教練」（architecture_client.md 第 9.2 節）。
"""

import html
import json
import math
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, TypeVar

import streamlit as st

if TYPE_CHECKING:
    from shared.plan.models import PlanProfile

T = TypeVar("T")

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


_MARKDOWN_CHARS = re.compile(r"([\\`*_{}\[\]()#+!$~|<>:-])")


def plain_text(text: str) -> str:
    """使用者自己寫的文字放進 Markdown 之前先跳脫，並把換行併成一行（避免變成格式、公式或連結）。"""
    return _MARKDOWN_CHARS.sub(r"\\\1", " ".join(text.split()))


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

PROGRESS_TICK = 0.25   # 進度條更新間隔（秒）


def progress_value(elapsed: float, expected: float) -> float:
    """等待中的進度（0–0.95）：依經過時間逼近 95%，在 expected 秒時約 63%；真正完成時才到 100%。"""
    return 0.95 * (1 - math.exp(-max(elapsed, 0.0) / max(expected, 0.1)))


def progress_stage(value: float, stages: list[str]) -> str:
    """依進度挑選目前的步驟說明（stages 依序平均分配在 0–95%）。"""
    index = min(int(value / 0.95 * len(stages)), len(stages) - 1)
    return stages[index]


def run_with_progress(call: Callable[[], T], stages: list[str], expected: float = 8.0) -> T:
    """在背景執行 call（通常是呼叫 AI），畫面上顯示進度條與目前在做什麼；完成後移除進度條並回傳結果。

    AI 回應的時間無法事先知道，進度依經過時間估算（不會在完成前到 100%），文字說明會依序換成 stages 的步驟。
    call 裡不能呼叫 Streamlit（它在另一個執行緒）；call 丟出的例外照樣丟給呼叫端。
    """
    box = st.empty()
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(call)
        while not future.done():
            elapsed = time.monotonic() - start
            value = progress_value(elapsed, expected)
            box.progress(value, text=f"{progress_stage(value, stages)}（{value * 100:.0f}%，已經過 {elapsed:.0f} 秒）")
            time.sleep(PROGRESS_TICK)
        box.progress(1.0, text="完成")
        try:
            return future.result()
        finally:
            box.empty()


SCROLL_TOP = "plan_scroll_top"
SCROLL_TO = "plan_scroll_to"


def request_scroll(key: str | None = None) -> None:
    """記下「下一次畫面要捲動」：key 為 None 時捲回頂端，否則捲到 st.container(key=key)。"""
    if key is None:
        st.session_state[SCROLL_TOP] = True
    else:
        st.session_state[SCROLL_TO] = key


def run_scroll_top() -> None:
    """有人要求捲回頂端時執行一次。"""
    if st.session_state.pop(SCROLL_TOP, False):
        scroll_to_top()


def run_scroll_to(key: str) -> None:
    """有人要求捲到 key 這個容器時執行一次（畫完那個容器之後呼叫）。"""
    if st.session_state.get(SCROLL_TO) == key:
        del st.session_state[SCROLL_TO]
        scroll_to(key)


def scroll_to(key: str) -> None:
    """把畫面捲到 st.container(key=key) 的位置；容器還沒畫好時每 0.1 秒再找一次，最多 3 秒。"""
    nonce = time.time_ns()
    selector = json.dumps(f".st-key-{key}")
    st.html(f"""<script>/* {nonce} */
(() => {{
  let left = 30;
  const go = () => {{
    const el = document.querySelector({selector});
    if (!el) {{ if (left-- > 0) setTimeout(go, 100); return; }}
    el.style.scrollMarginTop = "4.5rem";
    el.scrollIntoView({{block: "start"}});
  }};
  go();
}})();
</script>""", unsafe_allow_javascript=True)


def scroll_to_top() -> None:
    """把頁面捲回頂端（換步驟後呼叫）；Streamlit 沒有內建的捲動功能，所以用一小段 JavaScript。"""
    nonce = time.time_ns()   # 每次內容都不同，重跑時才會重新執行
    st.html(f"""<script>/* {nonce} */
for (const el of document.querySelectorAll('[data-testid="stMain"], [data-testid="stAppViewContainer"], section.main')) {{
  el.scrollTo({{top: 0}});
}}
window.scrollTo({{top: 0}});
</script>""", unsafe_allow_javascript=True)


CARD_CSS = """<style>
.fl-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr)); gap: 0.8rem;
            margin: 0.4rem 0 1rem; }
.fl-card { border: 1px solid rgba(128, 128, 128, 0.25); border-left: 6px solid #9aa0a6; border-radius: 0.6rem;
           padding: 0.7rem 0.9rem; min-width: 0; }
.fl-card.red { border-left-color: #e5484d; } .fl-card.yellow { border-left-color: #f5a524; }
.fl-card.green { border-left-color: #30a46c; } .fl-card.blue { border-left-color: #3e8ed0; }
.fl-card .fl-card-head { display: flex; justify-content: space-between; gap: 0.5rem; align-items: baseline;
                         flex-wrap: wrap; }
.fl-card .fl-card-title { font-weight: 600; }
.fl-card .fl-card-value { font-size: 1.35rem; font-weight: 700; overflow-wrap: anywhere; }
.fl-card .fl-card-text { margin-top: 0.35rem; line-height: 1.55; white-space: pre-line; }
.fl-card .fl-card-ref { margin-top: 0.35rem; font-size: 0.8rem; opacity: 0.7; }
</style>"""


def _esc(text: str) -> str:
    """跳脫 HTML，並把 $ 換成實體字元（Streamlit 的 Markdown 會把成對的 $ 當成 LaTeX，金額會被吃掉）。"""
    return html.escape(text).replace("$", "&#36;")


def info_card_html(title: str, text: str, value: str = "", tone: str = "", ref: str = "") -> str:
    """一張資訊卡的 HTML（全部文字先跳脫）：標題、右側的數值、說明與小字參考；tone 為 red／yellow／green／blue。"""
    value_html = f'<span class="fl-card-value">{_esc(value)}</span>' if value else ""
    ref_html = f'<div class="fl-card-ref">{_esc(ref)}</div>' if ref else ""
    tone = tone if tone in ("red", "yellow", "green", "blue") else ""
    return (f'<div class="fl-card {tone}"><div class="fl-card-head"><span class="fl-card-title">{_esc(title)}'
            f'</span>{value_html}</div><div class="fl-card-text">{_esc(text)}</div>{ref_html}</div>')


def info_cards(cards: list[dict]) -> None:
    """一組自動換列的資訊卡；每張卡為 info_card_html 的參數（title、text、value、tone、ref）。"""
    body = "".join(info_card_html(**c) for c in cards)
    st.markdown(f'{CARD_CSS}<div class="fl-cards">{body}</div>', unsafe_allow_html=True)


def ai_name(profile: "PlanProfile") -> str:
    """AI 在畫面上的稱呼：替客戶規劃（profile.is_client）時是「督導」，self 模式是「教練」。"""
    return "督導" if profile.is_client else "教練"
