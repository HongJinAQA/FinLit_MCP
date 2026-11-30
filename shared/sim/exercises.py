"""讀取與驗證練習情境 YAML（exercises/*.yaml），並提供盲測顯示用的代稱與月份轉換。"""

import random
import re
from pathlib import Path
from typing import Protocol

import yaml

from shared.config import PROJECT_ROOT, load_config
from shared.sim.history import month_add
from shared.sim.models import CASH_CODE, Exercise, Instrument

CASH_DISPLAY = "現金"
# 前後都不是數字的 19xx、20xx 才算年份，避免誤判金額（例如 102020 元）
_YEAR = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")


class ExerciseError(ValueError):
    """練習 YAML 有問題時丟出；problems 收集全部問題。"""

    def __init__(self, exercise_id: str, problems: list[str]) -> None:
        """記下練習 id 與全部問題，訊息逐行列出。"""
        self.problems = problems
        super().__init__(f"練習 {exercise_id} 有 {len(problems)} 個問題：\n" + "\n".join(f"- {p}" for p in problems))


class _Market(Protocol):
    """驗證用的行情介面；shared.sim.history.MarketData 符合這個介面。"""

    def price(self, code: str, month: str) -> float:
        """回傳某標的某月的收盤價，找不到時丟出 KeyError。"""

    def instrument(self, code: str) -> Instrument:
        """回傳標的資料，找不到時丟出 KeyError。"""


def exercises_dir() -> Path:
    """回傳練習 YAML 所在資料夾的絕對路徑。"""
    return PROJECT_ROOT / load_config().simulation.exercises_dir


def _texts(exercise: Exercise) -> list[tuple[str, str]]:
    """列出要檢查是否洩漏真實資訊的文字：（位置說明, 文字）。"""
    texts = [("intro", exercise.intro)]
    texts += [(f"learning_goals[{i}]", goal) for i, goal in enumerate(exercise.learning_goals)]
    texts += [(f"events 第 {e.round} 回合", e.text) for e in exercise.events]
    texts += [(f"events 第 {e.round} 回合 sender", e.sender) for e in exercise.events]
    for scripted in exercise.scripted_student:
        texts += [(f"scripted_student 第 {scripted.round} 回合提問", ask.text) for ask in scripted.asks]
    return texts


def validate_exercise(exercise: Exercise, market: _Market | None = None) -> list[str]:
    """檢查練習設定並回傳全部問題（空清單代表通過）。

    - 必須有 start_month 或 start_month_options。
    - 盲測時：每個非現金標的都有代稱且不重複；文字中不得出現真實代號、真實名稱（需要 market）
      或 19xx、20xx 形式的年份。
    - 提供 market 時：每個起始月份都有連續 rounds 個月的價格資料。
    """
    problems: list[str] = []
    options = start_month_options(exercise)
    if not options:
        problems.append("缺少 start_month 或 start_month_options")
    if exercise.rounds <= 0:
        problems.append("rounds 必須大於 0")

    non_cash = [code for code in exercise.instruments if code != CASH_CODE]
    if exercise.blind:
        for code in non_cash:
            if not exercise.aliases.get(code):
                problems.append(f"盲測標的 {code} 沒有代稱")
        aliases = [exercise.aliases[c] for c in non_cash if exercise.aliases.get(c)]
        duplicated = sorted({a for a in aliases if aliases.count(a) > 1})
        if duplicated:
            problems.append(f"代稱重複：{'、'.join(duplicated)}")

        forbidden = list(non_cash)
        if market is not None:
            for code in non_cash:
                try:
                    forbidden.append(market.instrument(code).name)
                except KeyError:
                    pass
        for where, text in _texts(exercise):
            for word in forbidden:
                if word and word in text:
                    problems.append(f"{where} 出現真實代號或名稱「{word}」")
            if _YEAR.search(text):
                problems.append(f"{where} 出現年份「{_YEAR.search(text).group(0)}」")

    if market is not None:
        for start in options:
            for round_no in range(1, exercise.rounds + 1):
                month = month_add(start, round_no - 1)
                missing = []
                for code in non_cash:
                    try:
                        market.price(code, month)
                    except KeyError:
                        missing.append(code)
                if missing:
                    problems.append(f"起始月份 {start} 的第 {round_no} 回合（{month}）缺少 {'、'.join(missing)} 的價格")
    return problems


def read_exercise(path: Path) -> Exercise:
    """讀取一個練習 YAML，並做不需要行情資料的驗證；有問題時丟出 ExerciseError。"""
    exercise = Exercise(**yaml.safe_load(path.read_text(encoding="utf-8")))
    problems = validate_exercise(exercise)
    if problems:
        raise ExerciseError(exercise.id, problems)
    return exercise


def list_exercises() -> list[Exercise]:
    """依 id 排序列出全部練習。"""
    return sorted(
        (read_exercise(path) for path in exercises_dir().glob("*.yaml")), key=lambda e: e.id
    )


def load_exercise(exercise_id: str) -> Exercise:
    """依 id 讀取練習；找不到時丟出 KeyError。"""
    for exercise in list_exercises():
        if exercise.id == exercise_id:
            return exercise
    raise KeyError(f"找不到練習 {exercise_id}")


def start_month_options(exercise: Exercise) -> list[str]:
    """回傳起始月份選項；非盲測練習只有 start_month 一個選項。"""
    if exercise.start_month_options:
        return list(exercise.start_month_options)
    return [exercise.start_month] if exercise.start_month else []


def choose_start_month(exercise: Exercise, start_month: str | None = None) -> str:
    """決定帳戶的起始月份：有指定時必須是選項之一；沒指定時從選項中隨機選一個。"""
    options = start_month_options(exercise)
    if start_month is not None:
        if start_month not in options:
            raise ValueError(f"起始月份 {start_month} 不在練習 {exercise.id} 的選項中")
        return start_month
    return random.Random().choice(options)


def display_name(exercise: Exercise, code: str, market: _Market | None = None) -> str:
    """回傳畫面與提示詞中的標的名稱：現金顯示「現金」；盲測用代稱；否則為「代號 名稱」。"""
    if code == CASH_CODE:
        return CASH_DISPLAY
    if exercise.blind:
        return exercise.aliases.get(code, "未命名標的")
    if market is not None:
        try:
            return f"{code} {market.instrument(code).name}"
        except KeyError:
            pass
    return code


def display_month(round_no: int) -> str:
    """回傳畫面與提示詞中的月份：一律寫「第 n 個月」，不出現真實年月。"""
    return f"第 {round_no} 個月"
