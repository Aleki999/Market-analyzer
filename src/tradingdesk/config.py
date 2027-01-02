"""Settings: config/settings.yaml for tunables, environment or .env for secrets."""

import os
from datetime import date, time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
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


class WebLimits(Strict):
    searches: int = Field(gt=0, le=20)
    pages: int = Field(gt=0, le=20)
    page_tokens: int = Field(gt=0)


class AgentConfig(Strict):
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(default=16000, gt=0, le=20000)  # larger replies need streaming
    web: WebLimits | None = None  # set only for agents that may search the web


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


class Topic(Strict):
    gdelt: str
    x: str = Field(max_length=450)  # X allows 512, and the collector adds filters
    keywords: list[str]


class CollectorConfig(Strict):
    enabled: bool = True
    interval_minutes: int = Field(gt=0)
    quiet_hours: int | None = Field(default=None, gt=0)
    lookback_days: int = Field(gt=0)


class DailyConfig(Strict):
    start: time
    until: time
    retry_minutes: int = Field(gt=0)
    limit_retry_minutes: int = Field(gt=0)
    trade: bool


class NewsConfig(Strict):
    words: list[str]
    stories_per_hour: int = Field(gt=0)
    hacker_news_points: int = Field(gt=0)


class TriageConfig(Strict):
    batch_size: int = Field(gt=0, le=50)
    text_chars: int = Field(gt=0)
    lookback_days: int = Field(gt=0)
    skip_titles: list[str]


class SignalConfig(Strict):
    baseline_days: int = Field(ge=14)
    min_baseline_days: int = Field(ge=5)
    rising_z: float = Field(gt=0)
    copied_by: int = Field(ge=2)
    max_followed: int = Field(ge=0, le=500)


class MacroConfig(Strict):
    max_evidence: int = Field(gt=0, le=200)
    research_chars: int = Field(gt=0)
    write_up_chars: int = Field(gt=0)
    calendar_days: int = Field(gt=0)
    history_days: int = Field(gt=0)


class ChainConfig(Strict):
    themes_per_day: int = Field(gt=0)
    candidates_per_day: int = Field(gt=0)
    bearish_per_day: int = Field(ge=0)
    indirect_per_day: int = Field(ge=0)
    candidates_per_theme: int = Field(gt=0)
    max_evidence: int = Field(gt=0, le=200)
    max_map_rows: int = Field(ge=0)
    filings_per_day: int = Field(ge=0)
    filing_chars: int = Field(gt=0)


class ResearchConfig(Strict):
    refresh_days: int = Field(gt=0)
    news_days: int = Field(gt=0)
    max_evidence: int = Field(gt=0, le=100)
    filing_chars: int = Field(gt=0)


class TradingConfig(Strict):
    entry_limit_above_close_pct: float = Field(ge=0, le=10)
    stop_atr: float = Field(gt=0)
    min_order_usd: float = Field(ge=0)
    commission_per_share_usd: float = Field(ge=0)
    commission_min_usd: float = Field(ge=0)
    slippage_pct: float = Field(ge=0, lt=100)
    small_risky_slippage_pct: float = Field(ge=0, lt=100)


class BrokerConfig(Strict):
    host: str
    ports: list[int] = Field(min_length=1)  # tried in this order
    client_id: int = Field(gt=0)
    timeout_seconds: float = Field(gt=0)
    practice_ports: list[int] = Field(min_length=1)  # the only ones that orders are sent to
    practice_client_id: int = Field(gt=0)

    @field_validator("practice_ports")
    @classmethod
    def _never_real(cls, ports: list[int]) -> list[int]:
        if real := {7496, 4001} & set(ports):
            raise ValueError(f"{sorted(real)} are the ports of real accounts")
        return ports


class AskConfig(Strict):
    rounds: int = Field(ge=1, le=5)  # how often it may look something up before it has to answer
    max_evidence: int = Field(gt=0, le=100)
    text_chars: int = Field(gt=0)
    remembered: int = Field(ge=0, le=20)  # earlier questions of the same chat


MARKETS = ("crypto", "futures", "stocks", "options")
Market = Literal["crypto", "futures", "stocks", "options"]
MOST_X_ACCOUNTS = 20  # as many as fit into one question to X


class WorldConfig(Strict):
    words: list[str] = Field(min_length=1)
    ignore: list[str]
    min_sites: int = Field(ge=2)
    times_usual: float = Field(ge=1)
    max_age_hours: float = Field(gt=0, le=24)
    again_hours: float = Field(gt=0)
    per_day: int = Field(ge=0)
    headlines: int = Field(gt=0, le=20)
    companies: int = Field(gt=0)


class MonitorConfig(Strict):
    enabled: bool
    keep_awake: bool
    seconds: dict[str, Annotated[int, Field(ge=60)]]
    quiet_seconds: int = Field(ge=60)
    max_age_hours: float = Field(gt=0, le=24)
    words: list[str] = Field(min_length=1)
    common_names: list[str]
    filing_items: list[str]
    min_dollar_volume: float = Field(ge=0)
    min_price: float = Field(ge=0)
    headlines_per_hour: int = Field(gt=0)
    items_per_day: int = Field(ge=0)
    batch_size: int = Field(gt=0, le=20)
    text_chars: int = Field(gt=0)
    same_event_hours: float = Field(gt=0)
    alerts_per_day: int = Field(ge=0)
    world: WorldConfig
    x_accounts: dict[Market, list[Annotated[str, Field(pattern=r"^\w{1,15}$")]]]
    x_daily_post_cap: int = Field(ge=0)
    x_alert_markets: list[Market]
    x_alerts_per_day: int = Field(ge=0)

    @field_validator("x_accounts")
    @classmethod
    def _each_once(cls, groups: dict) -> dict:
        everyone = [a.lower() for accounts in groups.values() for a in accounts]
        if len(everyone) > MOST_X_ACCOUNTS:
            raise ValueError(f"at most {MOST_X_ACCOUNTS} accounts in all")
        if len(set(everyone)) < len(everyone):
            raise ValueError("an account can be in one group only")
        return groups


class CanadaConfig(Strict):
    eodhd_calls_per_day: int = Field(ge=2)
    history_days: int = Field(gt=0)


class Settings(Strict):
    account: Account
    budget: Budget
    limits: Limits
    watchlist: list[str]
    known_as: dict[str, list[str]]
    daily: DailyConfig
    topics: dict[str, Topic]
    collectors: dict[str, CollectorConfig]
    feeds: dict[str, str]
    news: NewsConfig
    monitor: MonitorConfig
    x_daily_post_cap: int = Field(ge=0)
    social_text_days: int = Field(gt=0)
    benchmarks: list[str]
    fred_series: list[str]
    fred_market_series: list[str]
    fred_vintages_from: date
    triage: TriageConfig
    signals: SignalConfig
    macro: MacroConfig
    chains: ChainConfig
    research: ResearchConfig
    trading: TradingConfig
    broker: BrokerConfig
    ask: AskConfig
    canada: CanadaConfig
    market_holidays: list[date]
    agents: dict[str, AgentConfig]
    prices: dict[str, ModelPrice]
    web_search_usd: float = Field(ge=0)  # per search


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_ignore_empty=True)

    database_url: SecretStr
    claude_billing: Literal["plan", "api"] = "plan"  # who pays for the agents: see the README
    anthropic_api_key: SecretStr | None = None
    massive_api_key: SecretStr | None = None
    sec_user_agent: str | None = None
    fred_api_key: SecretStr | None = None
    eodhd_api_key: SecretStr | None = None  # only for prices from Toronto itself
    x_bearer_token: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    trading_mode: Literal["paper", "approve", "auto"] = "paper"


def load_settings(path: Path | None = None) -> Settings:
    text = (path or ROOT / "config" / "settings.yaml").read_text()
    settings = Settings.model_validate(yaml.safe_load(text))
    unpriced = {a.model for a in settings.agents.values()} - settings.prices.keys()
    if unpriced:
        raise ValueError(f"no price configured for: {', '.join(sorted(unpriced))}")
    return settings
