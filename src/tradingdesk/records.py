"""What agents return. Ids, timestamps and run links are added by code, not by agents."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Probability = Annotated[float, Field(ge=0, le=1)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Claim(Record):
    statement: str
    evidence_id: int
    quote: str = Field(description="Exact text copied from the evidence")


class Theme(Record):
    name: str
    summary: str
    stage: Literal["emerging", "building", "crowded", "fading"]
    direction: Literal["bullish", "bearish", "mixed"]
    horizon_days: int = Field(gt=0)
    confidence: Probability
    claims: list[Claim]


class ChainLink(Record):
    key: str = Field(description="Short label, unique in this reply")
    parent_key: str | None = Field(description="Key of the link this follows, null at hop 1")
    hop: int = Field(ge=1, le=4)
    need: str
    product: str
    company: str
    ticker: str | None
    mechanism: str
    direction: Literal["bullish", "bearish"]
    revenue_exposure_pct: float | None = Field(ge=0, le=100, description="null if unknown")
    confidence: Probability
    claims: list[Claim]


class Thesis(Record):
    ticker: str
    stance: Literal["bullish", "bearish", "no_view"]
    trade_type: Literal["fundamental", "sentiment", "event"]
    probability: Probability
    benchmark: str
    horizon_days: int = Field(gt=0)
    catalysts: list[str]
    counterargument: str
    invalidation: str
    crowding_risk: Literal["low", "medium", "high", "unknown"]
    claims: list[Claim]


class Verdict(Record):
    verdict: Literal["pass", "weaken", "reject"]
    adjusted_probability: Probability
    reasons: list[str]
    failed_claims: list[str]


class Proposal(Record):
    thesis_id: int
    ticker: str
    action: Literal["buy", "sell", "hold"]
    priority: int = Field(ge=1)
    rationale: str


EventType = Literal["policy", "economic_data", "earnings", "product", "supply", "demand", "legal",
                    "security_incident", "personnel", "opinion", "other"]


class TriagedItem(Record):
    evidence_id: int
    topics: list[str] = Field(description="At most 3")
    tickers: list[str]
    event_type: EventType
    real_world_action: bool
    relevance: int = Field(ge=0, le=3)
    manipulation_risk: Literal["low", "medium", "high"]


class TriageReport(Record):
    items: list[TriagedItem]


class SmokeReport(Record):
    summary: str
    claims: list[Claim]
