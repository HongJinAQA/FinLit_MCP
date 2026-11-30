"""學習角落：依步驟推薦知識庫文件（docs/spec/architecture_plan.md 第 9 節）。

直接讀 paths.docs 底下的 .md 檔（不經 Chroma、不需要 embedding）；文件 id 只接受清單中的值，不把輸入當成檔名。
"""

import re
from pathlib import Path

from pydantic import BaseModel

from shared.config import PROJECT_ROOT

DEFAULT_DOCS_DIR = "data/docs"
STEP_DOCS: dict[int, list[str]] = {
    1: ["A-01-emergency-fund"],
    2: ["A-01-emergency-fund", "credit-card-student-01"],
    3: ["A-01-emergency-fund", "credit-card-student-01", "deposit-insurance-01"],
    4: ["A-01-emergency-fund", "A-02-risk-tolerance"],
    5: ["A-01-emergency-fund", "E-02-dca-vs-lump-sum"],
    6: ["A-02-risk-tolerance", "labor-pension-01"],
    7: ["A-01-emergency-fund", "F-01-investment-scam-red-flags"],
}
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


class LearningDoc(BaseModel):
    """一份教材。"""

    doc_id: str
    title: str
    body: str


def _docs_dir() -> Path:
    """知識庫文件資料夾（config 的 paths.docs）。"""
    try:
        from shared.config import load_config

        folder = load_config().paths.docs
    except Exception:  # noqa: BLE001
        folder = DEFAULT_DOCS_DIR
    return PROJECT_ROOT / folder


def read_doc(doc_id: str) -> LearningDoc | None:
    """讀一份教材；doc_id 必須出現在 STEP_DOCS 中，檔案不存在時回傳 None。"""
    allowed = {d for ids in STEP_DOCS.values() for d in ids}
    if doc_id not in allowed:
        return None
    path = _docs_dir() / f"{doc_id}.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    front = _FRONT.match(text)
    title = doc_id
    if front:
        found = re.search(r"^title:\s*(.+)$", front.group(1), re.M)
        if found:
            title = found.group(1).strip()
        text = text[front.end():]
    return LearningDoc(doc_id=doc_id, title=title, body=text.strip())


def docs_for_step(step: int) -> list[LearningDoc]:
    """某一步推薦的教材（略過不存在的檔案）。"""
    return [doc for doc in (read_doc(d) for d in STEP_DOCS.get(step, [])) if doc is not None]
