"""K14 無工具組。只接受腳本建立的虛構資料，排除引擎指標及規劃試算。"""
import json

from shared.config import PROJECT_ROOT, load_config
from system2.context import wrap_data


def messages(point):
    cfg = load_config().life
    own = point.name == "self"
    raw = {
        "profile": point.profile.model_dump(exclude={"profile_id", "version", "persona_id"}),
        "client": point.client,
        "accounts": point.state.life.model_dump(include={"cash", "goal", "other_assets", "holdings", "debts"}),
        "allocation": point.state.allocation.model_dump(),
        "meetings": [m.model_dump(include={"quarter", "decision", "reason", "allocation", "prepaid"})
                     for m in point.state.meetings],
        "journal": [[log.day, [line.text for line in log.lines]] for log in point.logs],
    }
    if point.label == "year_end":
        file = cfg.v2.review_self_prompt_file if own else cfg.v2.review_prompt_file
        data = {} if own else {"client": point.profile.display_name}
        data.update(indicators=raw, behaviors=point.reason, reference_grade="", allowed_grades=[],
                    thresholds={}, must_mention="", strength_candidates="")
    else:
        file = cfg.meeting_brief_self_prompt_file if own else cfg.meeting_brief_prompt_file
        data = dict(quarter_review=raw, plan_reason=point.reason, must_mention="")
    text = "\n".join(f"<{key}>\n{wrap_data(json.dumps(value, ensure_ascii=False, separators=(',', ':')))}\n</{key}>"
                     for key, value in data.items())
    return [{"role": "system", "content": (PROJECT_ROOT / file).read_text(encoding="utf-8")}, {"role": "user", "content": text}]
