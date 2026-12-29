"""The owner's goals. Their numbers can only make the limits in the settings stricter, never looser."""

from typing import Annotated, Literal

from pydantic import Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .records import Record
from .tables import OwnerGoals

Percent = Annotated[float, Field(gt=0, le=100)]
Words = Annotated[list[Annotated[str, Field(min_length=1, max_length=60)]], Field(max_length=20)]


class Goals(Record):
    # Enforced by code
    max_position_pct: Percent | None = None
    min_cash_pct: float | None = Field(default=None, ge=0, lt=100)
    max_drawdown_pct: Percent | None = None  # new trades stop this far below the account's highest value
    never_buy: Words = []  # tickers
    # Read by the agents
    risk: Literal["cautious", "balanced", "bold"] | None = None
    target_return_pct: float | None = Field(default=None, gt=0, le=1000)  # a year
    years: float | None = Field(default=None, gt=0, le=60)
    prefer: Words = []  # industries
    avoid: Words = []
    notes: str = Field(default="", max_length=1000)

    @field_validator("never_buy")
    @classmethod
    def _tickers(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(t.upper() for t in value))


def current_goals(session: Session) -> Goals | None:
    row = session.scalars(select(OwnerGoals).order_by(OwnerGoals.id.desc()).limit(1)).first()
    return Goals.model_validate(row.goals) if row else None


def with_goals(settings: Settings, goals: Goals | None) -> Settings:
    """The settings with every limit that the goals make stricter."""
    if goals is None:
        return settings
    rules, stricter = settings.limits, {}

    def lower(name: str, value: float | None) -> None:
        if value is not None and value < getattr(rules, name):
            stricter[name] = value

    lower("max_position_pct", goals.max_position_pct)
    lower("small_risky_max_position_pct", goals.max_position_pct)
    lower("kill_switch_drawdown_pct", goals.max_drawdown_pct)
    lower("max_invested_pct", None if goals.min_cash_pct is None else 100 - goals.min_cash_pct)
    return settings.model_copy(update={"limits": rules.model_copy(update=stricter)})
