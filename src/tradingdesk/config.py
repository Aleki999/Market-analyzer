"""Settings: config/settings.yaml for tunables, environment or .env for secrets."""

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(os.environ.get("TRADINGDESK_ROOT", Path(__file__).resolve().parents[2]))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Account(Strict):
    paper_equity_usd: float = Field(gt=0)


class Budget(Strict):
    daily_cap_usd: float = Field(ge=0)


class Limits(Strict):
    risk_per_trade_pct: float = Field(gt=0, le=100)
    max_position_pct: float = Field(gt=0, le=100)
    small_risky_max_position_pct: float = Field(gt=0, le=100)
    small_risky_price_below_usd: float = Field(ge=0)
    small_risky_market_value_below_usd: float = Field(ge=0)
    max_theme_exposure_pct: float = Field(gt=0, le=100)
    max_invested_pct: float = Field(gt=0, le=100)  # above 100 would mean borrowing
    max_new_positions_per_day: int = Field(ge=0)
    max_order_pct_of_daily_dollar_volume: float = Field(gt=0, le=100)
    sentiment_max_5day_gain_pct: float = Field(gt=0)
    sentiment_max_holding_days: int = Field(gt=0)
    daily_loss_halt_pct: float = Field(gt=0, le=100)
    kill_switch_drawdown_pct: float = Field(gt=0, le=100)


class AgentConfig(Strict):
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(default=16000, gt=0, le=20000)  # larger replies need streaming


class ModelPrice(Strict):
    input: float
    output: float
    cache_read: float
    cache_write: float
    long_prompt_tokens: int | None = None
    long_input: float = 0
    long_output: float = 0
    long_cache_read: float = 0
    long_cache_write: float = 0


class Settings(Strict):
    account: Account
    budget: Budget
    limits: Limits
    watchlist: list[str]
    schedules: dict[str, str]
    agents: dict[str, AgentConfig]
    prices: dict[str, ModelPrice]


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_ignore_empty=True)

    database_url: SecretStr
    anthropic_api_key: SecretStr | None = None
    trading_mode: Literal["paper", "approve", "auto"] = "paper"


def load_settings(path: Path | None = None) -> Settings:
    text = (path or ROOT / "config" / "settings.yaml").read_text()
    settings = Settings.model_validate(yaml.safe_load(text))
    unpriced = {a.model for a in settings.agents.values()} - settings.prices.keys()
    if unpriced:
        raise ValueError(f"no price configured for: {', '.join(sorted(unpriced))}")
    return settings
