"""讀取練習情境 YAML（exercises/*.yaml）。"""

from pathlib import Path

import yaml

from shared.config import PROJECT_ROOT, load_config
from shared.sim.models import Exercise


def exercises_dir() -> Path:
    """回傳練習 YAML 所在資料夾的絕對路徑。"""
    return PROJECT_ROOT / load_config().simulation.exercises_dir


def read_exercise(path: Path) -> Exercise:
    """讀取並驗證一個練習 YAML。"""
    return Exercise(**yaml.safe_load(path.read_text(encoding="utf-8")))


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
