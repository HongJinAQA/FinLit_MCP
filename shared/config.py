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
    """證交所與央行市場資料設定；只有 system1/market_context.py 使用。"""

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
    plus_prompt_file: str      # S1+ 教練提示詞
    plus_prompt_version: str
    history_max_turns: int


class BaselineSettings(BaseModel):
    """對照組設定：s1 為 System 1，s1plus 為強化基準 System 1+（指南 v3 第 4.2 節）。"""

    variant: Literal["s1", "s1plus"]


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
    baseline: BaselineSettings
    paths: PathSettings
    usage: UsageSettings
    timezone: str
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


@lru_cache(maxsize=1)
def load_config() -> Config:
    """讀取 config.yaml 與 .env 並快取；缺少金鑰時丟出 ConfigError，寫明缺哪一個。"""
    load_dotenv(ENV_PATH)

    missing = [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigError(
            f"缺少金鑰：{'、'.join(missing)}。請在專案根目錄的 .env 填入（可參考 .env.example）"
        )

    raw = yaml.safe_load(_substitute_env(CONFIG_PATH.read_text(encoding="utf-8")))
    return Config(
        **raw,
        cf_account_id=os.environ["CF_ACCOUNT_ID"].strip(),
        cf_api_token=SecretStr(os.environ["CF_API_TOKEN"].strip()),
    )
