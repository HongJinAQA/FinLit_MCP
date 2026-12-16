"""讀取 config.yaml 與 .env，提供全專案共用的設定。"""

import os
import re
from functools import lru_cache
from typing import Literal
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, SecretStr

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
CONFIG_ENV = "FINLIT_CONFIG_PATH"   # 有值時 load_config() 改讀這個檔案（整合測試用）
ENV_PATH = PROJECT_ROOT / ".env"
REQUIRED_ENV = ("CF_ACCOUNT_ID", "CF_API_TOKEN")

_ENV_REF = re.compile(r"\$\{(\w+)\}")


class ConfigError(Exception):
    """設定檔或金鑰有問題時丟出的錯誤。"""


class LLMSettings(BaseModel):
    """LLM 連線與生成參數。"""

    base_url: str
    model: str
    temperature: float
    max_tokens: int
    timeout_s: float
    max_retries: int
    # 送給端點的額外參數（OpenAI SDK 的 extra_body），例如推理型模型關閉推理：
    # {"chat_template_kwargs": {"enable_thinking": false}}；預設為空，不改變任何行為（決策 D-14）
    extra_body: dict = {}


class EmbeddingSettings(BaseModel):
    """Embedding 模型設定。"""

    model: str
    batch_size: int


class RetrievalSettings(BaseModel):
    """向量檢索設定。"""

    collection: str
    top_k: int
    chunk_chars: int


class HistorySettings(BaseModel):
    """對話歷史設定。"""

    max_turns: int


class System1Settings(BaseModel):
    """System 1 提示詞設定。"""

    prompt_file: str
    prompt_version: str


class MarketSettings(BaseModel):
    """證交所與央行市場資料設定；System 1 的 system1/market_context.py 與 System 2 的 servers/finlit_market.py 使用。"""

    enabled: bool
    twse_base_url: str
    twse_daily_path: str
    twse_valuation_path: str
    cbc_oas_url: str
    cbc_rates_url: str
    timeout_s: float
    cache_ttl_s: float
    max_codes: int
    simulate_failure: bool


class SimulationSettings(BaseModel):
    """模擬引擎與練習設定；費率數字以知識庫文件為準（註解標示文件 ID）。"""

    history_dir: str
    exercises_dir: str
    fee_rate: float
    fee_discount: float
    fee_min: int
    tax_rate_stock: float
    tax_rate_etf: float
    annualize_min_months: int


class CoachSettings(BaseModel):
    """System 1 教練提示詞設定。"""

    prompt_file: str
    prompt_version: str
    history_max_turns: int


class PathSettings(BaseModel):
    """資料檔路徑（相對於專案根目錄）。"""

    db: str
    chroma: str
    docs: str
    logs: str
    testset: str
    dialogues: str


class UsageSettings(BaseModel):
    """用量統計設定；scripts/export_log.py --usage 用來估算免費額度。"""

    neurons_per_call_estimate: float
    daily_neuron_budget: float
    neurons_per_m_input: float = 4625      # 每百萬輸入 token 的 Neurons（KPI 用）
    neurons_per_m_output: float = 30475    # 每百萬輸出 token 的 Neurons（KPI 用）
    # 批次腳本的 S2 預估（架構書 v3 第 7.1 節；S2-4 實測後調整）
    s2_calls_per_answer_estimate: float = 2.5   # 知識問答與教練每則回答的 LLM 呼叫次數
    s2_neurons_per_call_estimate: float = 34    # 每次呼叫約 4,000 輸入、500 輸出 token


class UISettings(BaseModel):
    """介面設定；dev_switch 為 true 時側欄顯示「開發用」的 S1／S2 切換（主文件 7.7）。"""

    dev_switch: bool = False


class System2Settings(BaseModel):
    """System 2 的提示詞與 Coordinator 上限（架構書 v3 第 4 節）。"""

    prompt_version: str
    tutor_prompt_file: str
    coach_prompt_file: str
    judge_prompt_file: str
    max_tool_rounds: int
    max_retries: int
    max_llm_calls: int
    history_max_turns: int
    summary_max_items: int


class MCPSettings(BaseModel):
    """MCP Client 設定：stdio 啟動子行程，inprocess 直接呼叫普通函式。"""

    transport: Literal["stdio", "inprocess"]
    start_timeout_s: float
    call_timeout_s: float


class KnowledgeSettings(BaseModel):
    """finlit-knowledge 的相關性門檻與 check_claim 的重疊門檻。"""

    relevance_max_distance: float
    claim_overlap_min: float


class Market2Settings(BaseModel):
    """finlit-market 的額外設定；端點與快取沿用 market 區段。"""

    offline_fixture_dir: str = ""   # 非空時讀這個資料夾的 JSON，status 為 snapshot


class AuditSettings(BaseModel):
    """Audit A1–A9 的開關與數字比對容許誤差。"""

    enabled_rules: list[str]
    a9_enabled: bool
    rel_tol: float
    money_abs_tol: float
    a8_protected: list[str]
    a8_require_question: bool


class GuardrailSettings(BaseModel):
    """輸入與輸出 Guardrail 設定。"""

    input_llm_fallback: bool
    window_user_turns: int


class ContextSettings(BaseModel):
    """Context 預算（以 token 估計）。"""

    max_tokens: int
    budget_rules: int
    budget_tools_schema: int
    budget_answer_sheet: int
    budget_history: int
    budget_output: int


class LearnerSettings(BaseModel):
    """學習者檔案的欄位白名單。"""

    fields: list[str]


class ClientPrompts(BaseModel):
    """替客戶規劃時第 1–5 步的提示詞檔與版本（docs/spec/architecture_client.md 第 6、11.2 節）；預設值等於 config.yaml。"""

    version: str = "plan-v4"
    coach: str = "system2/prompts/plan_coach_v3.md"
    report: str = "system2/prompts/plan_report_v2.md"
    alt: str = "system2/prompts/plan_alt_v4.md"
    tradeoff: str = "system2/prompts/plan_tradeoff_v2.md"
    grader: str = "system2/prompts/plan_grader_v4.md"


class PlanSettings(BaseModel):
    """理財規劃練習室（System 2 的 plan 模式）的設定（docs/spec/architecture_plan.md 第 4 節）；預設值等於 config.yaml。"""

    prompt_version: str = "plan-v2"
    coach_prompt_file: str = "system2/prompts/plan_coach_v2.md"
    grader_prompt_file: str = "system2/prompts/plan_grader_v3.md"
    rules_file: str = "rules/plan_rules_2026.yaml"
    personas_dir: str = "exercises/plan"
    months: int = 12
    audit_rules: list[str] = ["A1", "A2", "A3", "A5", "A6", "A10"]
    max_llm_calls: int = 4
    max_retries: int = 2
    stream: bool = True
    tool_timeout_s: float = 2.0
    search_timeout_s: float = 3.0
    helper_timeout_s: float = 5.0         # 輔助 Agent 準備資料的時間預算（docs/spec/architecture_client.md 第 2.1 節）
    rate_limit_per_min: int = 10
    breaker_threshold: int = 3
    breaker_cooldown_s: float = 30
    cap_ttl_s: int = 60
    retention_days: int = 90
    prefetch_opening: bool = False
    # 規劃流程修訂（docs/spec/architecture_flow.md 第 4.1 節）
    intake_prompt_file: str = "system2/prompts/plan_intake_v1.md"
    report_prompt_file: str = "system2/prompts/plan_report_v1.md"
    intake_history_turns: int = 6
    report_max_reruns: int = 3
    scenario_horizon_months: int = 60
    # 第二輪試玩回饋（docs/spec/architecture_daily.md 第 16.8 節）
    alt_prompt_file: str = "system2/prompts/plan_alt_v1.md"
    tradeoff_prompt_file: str = "system2/prompts/plan_tradeoff_v1.md"
    alt_max_reruns: int = 3
    client_prompts: ClientPrompts = ClientPrompts()


class LifeV2Settings(BaseModel):
    """模擬財務人生規則版本 2 的檔案（docs/spec/architecture_client.md 第 4.1 節）；預設值等於 config.yaml。"""

    events_file: str = "exercises/life/events_2026_2.yaml"
    cards_file: str = "exercises/life/cards_2026_2.yaml"
    market_file: str = "exercises/life/market_2026_2.yaml"
    rules_file: str = "rules/life_rules_2026_2.yaml"
    review_prompt_file: str = "system2/prompts/life_review_v3.md"
    review_self_prompt_file: str = "system2/prompts/life_review_self_v1.md"   # self 模式（architecture_client.md 第 14.4 節）


class LifeSettings(BaseModel):
    """模擬財務人生的設定（docs/spec/architecture_life.md）；預設值等於 config.yaml。"""

    history_dir: str = "data/history"
    market_file: str = "exercises/life/market.yaml"
    cards_file: str = "exercises/life/cards.yaml"
    rules_file: str = "rules/life_rules_2026.yaml"
    coach_prompt_file: str = "system2/prompts/life_coach_v2.md"
    client_coach_prompt_file: str = "system2/prompts/life_coach_v3.md"   # 客戶模式（版本 2 或還沒開始）
    counterfactual_tool: bool = True      # 平行人生（docs/spec/architecture_daily.md 第 17.6 節）
    counterfactual_timeout_s: float = 10.0  # 預先呼叫 replay_counterfactual 的時間預算（重跑兩條路線，D-117）
    review_prompt_file: str = "system2/prompts/life_review_v2.md"
    review_max_reruns: int = 3
    meeting_brief_prompt_file: str = "system2/prompts/meeting_brief_v1.md"            # 客戶模式（督導）
    meeting_brief_self_prompt_file: str = "system2/prompts/meeting_brief_self_v1.md"  # self 模式（教練）
    self_coach_prompt_file: str = "system2/prompts/life_coach_v2.md"   # self 模式（版本 2）第 6 步；self 版核准前維持 v2
    daily_env_file: str = "exercises/life/daily_env.yaml"
    people_file: str = "exercises/life/people.yaml"
    day_seconds: float = 2
    day_seconds_options: list[float] = [0.5, 1, 2, 3, 5]
    daily_event_rate: float = 0.35
    fast_forward_max_days: int = 31
    skip_quiet_days: bool = True          # 自動前進時一次帶過平淡的日子（D-94）
    quiet_max_days: int = 7               # 一次最多帶過幾天
    feed_days: int = 60
    chart_days: int = 120
    v2: LifeV2Settings = LifeV2Settings()


class Config(BaseModel):
    """全專案設定：config.yaml 的內容加上 .env 的金鑰。"""

    llm: LLMSettings
    embedding: EmbeddingSettings
    retrieval: RetrievalSettings
    history: HistorySettings
    system1: System1Settings
    market: MarketSettings
    simulation: SimulationSettings
    coach: CoachSettings
    paths: PathSettings
    usage: UsageSettings
    timezone: str
    system: Literal["S1", "S2"] = "S1"
    system2: System2Settings
    mcp: MCPSettings
    knowledge: KnowledgeSettings
    market2: Market2Settings = Market2Settings()
    audit: AuditSettings
    guardrails: GuardrailSettings
    context: ContextSettings
    learner: LearnerSettings
    ui: UISettings = UISettings()
    plan: PlanSettings = PlanSettings()
    life: LifeSettings = LifeSettings()
    cf_account_id: str
    cf_api_token: SecretStr


def _substitute_env(text: str) -> str:
    """把文字中的 ${變數名} 換成環境變數的值；變數不存在時丟出 ConfigError。"""

    def replace(match: re.Match[str]) -> str:
        """回傳單一 ${變數名} 對應的環境變數值。"""
        name = match.group(1)
        value = os.environ.get(name, "").strip()
        if not value:
            raise ConfigError(f"config.yaml 用到 ${{{name}}}，但 .env 沒有設定 {name}")
        return value

    return _ENV_REF.sub(replace, text)


def config_path() -> Path:
    """回傳要讀取的設定檔路徑：環境變數 FINLIT_CONFIG_PATH 有值時用它（相對路徑以專案根目錄為準），否則為 config.yaml。"""
    override = os.environ.get(CONFIG_ENV, "").strip()
    if not override:
        return CONFIG_PATH
    path = Path(override)
    return path if path.is_absolute() else PROJECT_ROOT / path


@lru_cache(maxsize=1)
def load_config() -> Config:
    """讀取設定檔與 .env 並快取；缺少金鑰時丟出 ConfigError，寫明缺哪一個。

    設定檔預設為 config.yaml；環境變數 FINLIT_CONFIG_PATH 有值時改讀該檔案（見 config_path()）。
    """
    load_dotenv(ENV_PATH)

    missing = [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigError(
            f"缺少金鑰：{'、'.join(missing)}。請在專案根目錄的 .env 填入（可參考 .env.example）"
        )

    path = config_path()
    if not path.is_file():
        raise ConfigError(f"找不到設定檔：{path}")
    raw = yaml.safe_load(_substitute_env(path.read_text(encoding="utf-8")))
    return Config(
        **raw,
        cf_account_id=os.environ["CF_ACCOUNT_ID"].strip(),
        cf_api_token=SecretStr(os.environ["CF_API_TOKEN"].strip()),
    )
