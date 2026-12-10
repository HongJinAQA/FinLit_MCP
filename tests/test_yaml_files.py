"""練習 YAML 的格式檢查：flow mapping（{...}）裡沒加引號的千分位逗號會把文字切斷。

例如 `{id: big, label: 借他 5,000 元}` 會被讀成 label「借他 5」與一個多出來的鍵「000 元」（值為 None）；
pydantic 模型忽略多出來的鍵，所以載入不會失敗，只有畫面上的文字被切斷。
"""

import re
from pathlib import Path

import yaml

from shared.config import PROJECT_ROOT

_SPLIT_KEY = re.compile(r"^\d")


def _split_keys(node: object, path: str) -> list[str]:
    """找出值為 None、以數字開頭的鍵（被逗號切斷的文字後半段）。"""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if value is None and _SPLIT_KEY.match(str(key)):
                found.append(f"{path}.{key}")
            found.extend(_split_keys(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            found.extend(_split_keys(item, f"{path}[{i}]"))
    return found


def test_no_text_split_by_thousands_comma() -> None:
    """exercises/ 底下所有 YAML 都沒有被千分位逗號切斷的文字。"""
    files = sorted(Path(PROJECT_ROOT, "exercises").rglob("*.yaml"))
    assert files
    problems = [p for f in files for p in _split_keys(yaml.safe_load(f.read_text(encoding="utf-8")), f.name)]
    assert problems == []
