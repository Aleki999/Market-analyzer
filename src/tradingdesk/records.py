"""What agents return. Ids, timestamps and run links are added by code, not by agents."""

from datetime import date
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
    theme_id: int | None = Field(description="Id of the earlier theme this continues, null if new")
    name: str
    summary: str = Field(description="The cause, and who has to change their behavior")
    gains: list[str] = Field(description="Industries that gain")
    loses: list[str] = Field(description="Industries that lose")
    expected_signs: list[str] = Field(description="What to expect within two weeks if it is real")
    disproof: str = Field(description="What would show that it is not real")
    change: str = Field(description="What changed since the earlier list, and why")
    stage: Literal["emerging", "building", "crowded", "fading"]
    direction: Literal["bullish", "bearish", "mixed"]
    horizon_days: int = Field(gt=0)
    confidence: Probability
    claims: list[Claim]


Area = Literal["growth_inflation_jobs_credit", "central_banks", "trade_and_foreign_affairs",
               "regulation_spending_courts", "technology_and_events", "industry_trends"]


class AreaReview(Record):
    area: Area
    claims: list[Claim] = Field(description="What changed, one claim per fact. Empty if nothing did.")


class Upcoming(Record):
    day: date
    event: str
    claims: list[Claim]


class EndedTheme(Record):
    theme_id: int
    reason: str


class MacroReport(Record):
    overview: list[AreaReview]
    upcoming: list[Upcoming] = Field(description="Events that the supplied calendar lacks")
    themes: list[Theme] = Field(description="At most 8, most important first")
    ended: list[EndedTheme] = Field(description="Earlier themes left out this time")


class ResearchNotes(Record):
    text: str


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
    revenue_exposure_pct: float | None = Field(
        ge=0, le=100, description="Share of the company's revenue, null unless a quote shows the number")
    effect: Literal["results", "sentiment", "unknown"] = Field(
        description="Whether it would show in reported results or mainly in how traders feel")
    confidence: Probability
    claims: list[Claim]


class Relation(Record):
    """`other` is a supplier, customer or substitute of `company`, or a material it needs."""

    company: str
    ticker: str | None
    relation: Literal["supplier", "customer", "substitute", "material"]
    other: str
    other_ticker: str | None
    revenue_pct: float | None = Field(
        ge=0, le=100, description="For a customer, its share of the company's revenue if the quote says")
    claims: list[Claim]


class ChainReport(Record):
    links: list[ChainLink] = Field(description="At most 30, each parent before its children")
    relations: list[Relation] = Field(description="Lasting business ties that the evidence states")


class CompanyMapReport(Record):
    relations: list[Relation]


class Thesis(Record):
    ticker: str
    stance: Literal["bullish", "bearish", "no_view"]
    trade_type: Literal["fundamental", "sentiment", "event"]
    probability: Probability
    benchmark: str
    horizon_days: int = Field(gt=0, description="Trading days")
    summary: str = Field(description="The case in three sentences at most, without your probability")
    catalysts: list[str]
    counterargument: str
    invalidation: str
    crowding_risk: Literal["low", "medium", "high", "unknown"]
    claims: list[Claim]


class Verdict(Record):
    verdict: Literal["pass", "weaken", "reject"]
    adjusted_probability: Probability
    reasons: list[str] = Field(description="The finding that mattered most comes first")
    failed_claims: list[int] = Field(description="Numbers of the thesis claims that do not hold up")
    claims: list[Claim] = Field(description="Facts behind your reasons, if they rest on the evidence")


class Proposal(Record):
    thesis_id: int
    ticker: str
    action: Literal["buy", "sell", "hold"]
    priority: int = Field(ge=1)
    rationale: str = Field(description="Three sentences: why this, why now, what would prove it wrong")
    claims: list[Claim] = Field(description="The facts it rests on, copied from the forecasts' claims")


class ProposalReport(Record):
    proposals: list[Proposal] = Field(description="At most 3 buys and sells. Empty is a normal answer.")


EventType = Literal["policy", "economic_data", "earnings", "product", "supply", "demand", "legal",
                    "security_incident", "personnel", "opinion", "other"]


Sentiment = Literal["bullish", "bearish", "mixed", "neutral"]
Industry = Literal["materials", "communication", "energy", "financials", "industrials", "technology", "consumer_staples",
                   "real_estate", "utilities", "health_care", "consumer_discretionary", "none"]


class TriagedItem(Record):
    evidence_id: int
    topics: list[str] = Field(description="At most 3")
    tickers: list[str]
    event_type: EventType
    real_world_action: bool
    relevance: int = Field(ge=0, le=3)
    manipulation_risk: Literal["low", "medium", "high"]
    sentiment: Sentiment
    industry: Industry


class TriageReport(Record):
    items: list[TriagedItem]


BreakingType = Literal["takeover", "results", "outlook", "contract", "regulator", "legal", "product", "money_trouble",
                       "leadership", "security_incident", "supply", "policy", "other"]


class BreakingCompany(Record):
    company: str
    ticker: str
    direction: Literal["bullish", "bearish", "unclear"] = Field(description="What the news means for this stock")


class BreakingItem(Record):
    evidence_id: int
    headline: str = Field(description="What happened, in one plain sentence of at most 25 words")
    event_type: BreakingType
    is_new: bool = Field(description="False for opinion, a recap, a preview or old news")
    importance: int = Field(ge=0, le=3)
    manipulation_risk: Literal["low", "medium", "high"]
    companies: list[BreakingCompany] = Field(description="At most 3, the most affected first")
    claims: list[Claim] = Field(description="The one or two facts that the headline rests on")


class BreakingReport(Record):
    items: list[BreakingItem]


class WorldEffect(Record):
    company: str
    ticker: str
    direction: Literal["bullish", "bearish", "unclear"]
    why: str = Field(description="How the event reaches this company, in one plain sentence of at most 25 words")
    tie: Literal["direct", "indirect"]


class WorldReport(Record):
    headline: str = Field(description="What happened, in one plain sentence of at most 25 words")
    is_new: bool
    importance: int = Field(ge=0, le=3)
    effects: list[WorldEffect] = Field(description="At most 8, the clearest first")
    claims: list[Claim] = Field(description="The one to three facts that the headline rests on")


class SmokeReport(Record):
    summary: str
    claims: list[Claim]
