"""Database tables. All timestamps are timezone-aware and stored in UTC."""

from datetime import date, datetime
from decimal import Decimal
from typing import get_args

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Index, MetaData, Numeric, String,
    Text, UniqueConstraint, false, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import MARKETS
from .records import BreakingType, Industry, Sentiment

EVIDENCE_KINDS = ("news", "filing", "macro", "social", "web", "test")


def one_of(column: str, *values: str) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    })
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        str: Text,
        list[str]: ARRAY(Text),
        list[int]: ARRAY(BigInteger),
        list[dict]: JSONB,
        dict: JSONB,
    }

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (
        UniqueConstraint("source", "content_hash"),
        CheckConstraint(one_of("kind", *EVIDENCE_KINDS), name="kind"),
        Index(None, "first_seen_at"),
        Index(None, "source", "external_id"),
        Index("ix_evidence_tickers", "tickers", postgresql_using="gin"),
        Index("ix_evidence_topics", "topics", postgresql_using="gin"),
    )

    source: Mapped[str]
    external_id: Mapped[str | None]  # the source's own id, such as an SEC accession number
    url: Mapped[str | None]
    author: Mapped[str | None]
    kind: Mapped[str]
    published_at: Mapped[datetime | None]
    first_seen_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # True when loaded after the fact, so first_seen_at is reconstructed, not observed.
    backfilled: Mapped[bool] = mapped_column(server_default=false())
    title: Mapped[str]
    text: Mapped[str]
    content_hash: Mapped[str] = mapped_column(String(64))
    # The earlier item this one nearly repeats, so that one wire story counts once.
    duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("evidence.id"))
    # Set when a social post's text was erased, because it was deleted or reached its age limit.
    withdrawn_at: Mapped[datetime | None]
    tickers: Mapped[list[str]] = mapped_column(server_default=text("'{}'"))
    topics: Mapped[list[str]] = mapped_column(server_default=text("'{}'"))


class Observation(Base):
    """One number about one period: an economic figure, a reported result, a count.

    A revision is a new row with a new version, so past runs keep seeing the old figure.
    """

    __tablename__ = "observations"
    __table_args__ = (
        UniqueConstraint("source", "series", "entity", "period_start", "period_end", "version"),
        Index(None, "series", "entity", "first_seen_at"),
    )

    source: Mapped[str]
    series: Mapped[str]
    entity: Mapped[str] = mapped_column(server_default="")  # ticker or topic, if any
    period_start: Mapped[date]
    period_end: Mapped[date]
    version: Mapped[str] = mapped_column(server_default="")
    value: Mapped[Decimal] = mapped_column(Numeric)
    first_seen_at: Mapped[datetime]
    backfilled: Mapped[bool] = mapped_column(server_default=false())


class Bar(Base):
    """Unadjusted prices for one finished interval."""

    __tablename__ = "bars"
    __table_args__ = (UniqueConstraint("symbol", "timeframe", "feed", "start"),)

    symbol: Mapped[str]
    timeframe: Mapped[str]
    feed: Mapped[str]
    start: Mapped[datetime]
    open: Mapped[float]
    high: Mapped[float]
    low: Mapped[float]
    close: Mapped[float]
    volume: Mapped[float]
    trade_count: Mapped[float | None]
    vwap: Mapped[float | None]
    first_seen_at: Mapped[datetime]
    backfilled: Mapped[bool] = mapped_column(server_default=false())


class Asset(Base):
    """A listed US stock or fund, from Massive. Used to reject tickers that don't exist."""

    __tablename__ = "assets"
    __table_args__ = (UniqueConstraint("symbol"),)

    symbol: Mapped[str]
    name: Mapped[str | None]
    kind: Mapped[str | None]  # CS is common stock, ETF a fund
    exchange: Mapped[str | None]
    first_seen_at: Mapped[datetime]


class CompanyEvent(Base):
    """What a filing at the SEC says about results or owners of a company. `data` depends on the kind.

    results: nothing, since the filing's time says it all. insider: name, role, plan and trades. owner: name,
    percent and shares. other: a filing of these forms about another company, kept so that it isn't read again.
    """

    __tablename__ = "company_events"
    __table_args__ = (
        CheckConstraint(one_of("kind", "results", "insider", "owner", "other"), name="kind"),
        UniqueConstraint("ticker", "accession", "kind"), Index(None, "ticker", "kind", "filed_at"))

    ticker: Mapped[str]
    cik: Mapped[int]  # the company's number at the SEC, for the link
    accession: Mapped[str]
    kind: Mapped[str]
    form: Mapped[str]
    filed_at: Mapped[datetime]
    first_seen_at: Mapped[datetime]
    backfilled: Mapped[bool] = mapped_column(server_default=false())
    data: Mapped[dict] = mapped_column(JSONB)


class Dividend(Base):
    """A cash dividend per share as announced, before any later split. Buy before the ex-day to receive it."""

    __tablename__ = "dividends"
    __table_args__ = (UniqueConstraint("ticker", "ex_day", "amount", "currency"),)

    ticker: Mapped[str]
    ex_day: Mapped[date]
    pay_day: Mapped[date | None]
    amount: Mapped[Decimal] = mapped_column(Numeric)
    currency: Mapped[str]
    a_year: Mapped[int | None]  # how many a year the company pays, 0 for a one-off
    first_seen_at: Mapped[datetime]


class CalendarEvent(Base):
    """A scheduled event, such as a data release. A date that moves is withdrawn and a new row added."""

    __tablename__ = "calendar_events"
    __table_args__ = (UniqueConstraint("source", "name", "day", "first_seen_at"), Index(None, "day"))

    source: Mapped[str]
    name: Mapped[str]
    day: Mapped[date]
    first_seen_at: Mapped[datetime]
    withdrawn_at: Mapped[datetime | None]


class CollectorRun(Base):
    __tablename__ = "collector_runs"
    __table_args__ = (
        CheckConstraint(one_of("status", "running", "succeeded", "failed"), name="status"),
        Index(None, "collector", "started_at"),
    )

    collector: Mapped[str]
    since: Mapped[datetime]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    status: Mapped[str]
    received: Mapped[int] = mapped_column(server_default="0")
    added: Mapped[int] = mapped_column(server_default="0")
    billed_items: Mapped[int] = mapped_column(server_default="0")
    error: Mapped[str | None]


class CollectorState(Base):
    """Where a collector left off, such as a stream cursor."""

    __tablename__ = "collector_states"
    __table_args__ = (UniqueConstraint("collector"),)

    collector: Mapped[str]
    state: Mapped[dict]


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(one_of("status", "running", "succeeded", "failed", "blocked"), name="status"),
        CheckConstraint(one_of("billing", "api", "plan"), name="billing"),
        Index(None, "started_at"),
    )

    agent: Mapped[str]
    prompt_version: Mapped[str]
    model: Mapped[str]
    as_of: Mapped[datetime]
    started_at: Mapped[datetime] = mapped_column(server_default=func.clock_timestamp())
    finished_at: Mapped[datetime | None]
    inputs: Mapped[dict]
    input_evidence_ids: Mapped[list[int]]
    output: Mapped[dict | None]
    dropped_claims: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))
    tokens: Mapped[dict | None]
    # The web pages it opened, as evidence ids.
    page_ids: Mapped[list[int]] = mapped_column(server_default=text("'{}'"))
    # "plan" runs are covered by the owner's Claude plan and cost nothing extra.
    billing: Mapped[str] = mapped_column(server_default="api")
    # While running, the most this call could cost. Afterwards, what it did cost.
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    status: Mapped[str]
    error: Mapped[str | None]
    # Claude answered but the answer was unusable, as opposed to an outage.
    bad_reply: Mapped[bool] = mapped_column(server_default=false())


class Triage(Base):
    """What the triage agent said about one piece of evidence. Holds no text from it."""

    __tablename__ = "triage"
    __table_args__ = (
        UniqueConstraint("evidence_id"),
        CheckConstraint("relevance between 0 and 3", name="relevance"),
        CheckConstraint(one_of("manipulation_risk", "low", "medium", "high"), name="manipulation_risk"),
        CheckConstraint(one_of("sentiment", *get_args(Sentiment)), name="sentiment"),
        CheckConstraint(one_of("industry", *get_args(Industry)), name="industry"),
        Index(None, "seen_at"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    evidence_id: Mapped[int] = mapped_column(ForeignKey("evidence.id"))
    seen_at: Mapped[datetime]  # the time the triage run was for
    topics: Mapped[list[str]]
    tickers: Mapped[list[str]]
    rejected_tickers: Mapped[list[str]]
    event_type: Mapped[str]
    real_world_action: Mapped[bool]
    relevance: Mapped[int]
    manipulation_risk: Mapped[str]
    copy_key: Mapped[str | None]  # equal for social posts with the same words
    # Only for the app's daily brief. Null for items tagged before these were asked for.
    sentiment: Mapped[str | None]  # what the item means for the value of the companies or industry it is about
    industry: Mapped[str | None]


class Signal(Base):
    """One measurement about a topic or ticker, as it stood at as_of."""

    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint("as_of", "entity_type", "entity", "name", "source"),
        CheckConstraint(one_of("entity_type", "topic", "ticker"), name="entity_type"),
    )

    as_of: Mapped[datetime]
    entity_type: Mapped[str]
    entity: Mapped[str]
    name: Mapped[str]
    source: Mapped[str] = mapped_column(server_default="")
    value: Mapped[float | None]  # null when it could not be measured; detail says why
    detail: Mapped[dict]


class Theme(Base):
    """The lasting identity of a theme. What each run said about it is in theme_updates."""

    __tablename__ = "themes"

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))  # the run that first named it
    name: Mapped[str]
    first_seen_at: Mapped[datetime]


class ThemeUpdate(Base):
    """One run's view of a theme."""

    __tablename__ = "theme_updates"
    __table_args__ = (
        UniqueConstraint("theme_id", "run_id"),
        CheckConstraint(one_of("stage", "emerging", "building", "crowded", "fading"), name="stage"),
        CheckConstraint(one_of("direction", "bullish", "bearish", "mixed"), name="direction"),
        CheckConstraint("confidence between 0 and 1", name="confidence"),
        Index(None, "as_of"),
    )

    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    as_of: Mapped[datetime]
    rank: Mapped[int]  # 1 is the most important
    name: Mapped[str]  # the wording this run used
    summary: Mapped[str]
    stage: Mapped[str]
    direction: Mapped[str]
    gains: Mapped[list[str]]
    loses: Mapped[list[str]]
    expected_signs: Mapped[list[str]]
    disproof: Mapped[str]
    change: Mapped[str]
    horizon_days: Mapped[int]
    confidence: Mapped[float]
    claims: Mapped[list[dict]]


class ThemeChain(Base):
    """That a theme was traced to companies, and at which stage. Its links share the run_id."""

    __tablename__ = "theme_chains"
    __table_args__ = (UniqueConstraint("run_id"), Index(None, "theme_id", "as_of"))

    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    as_of: Mapped[datetime]
    stage: Mapped[str]


class CompanyRelation(Base):
    """One sourced statement that `other` is a supplier, customer, substitute or material of a company.

    A newer source for the same tie is a new row, so the map shows how fresh each tie is.
    """

    __tablename__ = "company_relations"
    __table_args__ = (
        UniqueConstraint("company_key", "relation", "other_key", "evidence_id"),
        CheckConstraint(one_of("relation", "supplier", "customer", "substitute", "material"), name="relation"),
        CheckConstraint("revenue_pct between 0 and 100", name="revenue_pct"),
        Index(None, "ticker"),
        Index(None, "other_ticker"),
        Index(None, "other_key"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    evidence_id: Mapped[int] = mapped_column(ForeignKey("evidence.id"))
    company: Mapped[str]
    company_key: Mapped[str]  # the name in lower case without "Inc" and the like
    ticker: Mapped[str | None]
    relation: Mapped[str]
    other: Mapped[str]
    other_key: Mapped[str]
    other_ticker: Mapped[str | None]
    revenue_pct: Mapped[float | None]
    quote: Mapped[str]
    source_date: Mapped[datetime | None]
    first_seen_at: Mapped[datetime]


class Candidate(Base):
    """A company that a theme points to, with what code measured about its stock at as_of."""

    __tablename__ = "candidates"
    __table_args__ = (
        UniqueConstraint("as_of", "ticker"),
        CheckConstraint(one_of("direction", "bullish", "bearish"), name="direction"),
    )

    as_of: Mapped[datetime]
    ticker: Mapped[str]
    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id"))
    link_id: Mapped[int] = mapped_column(ForeignKey("chain_links.id"))
    direction: Mapped[str]
    small_risky: Mapped[bool]
    score: Mapped[float | None]  # null when it can't be ranked; detail says why
    rank: Mapped[int | None]
    selected: Mapped[bool]
    detail: Mapped[dict]


class ChainLink(Base):
    __tablename__ = "chain_links"
    __table_args__ = (
        CheckConstraint("hop between 1 and 4", name="hop"),
        CheckConstraint(one_of("direction", "bullish", "bearish"), name="direction"),
        CheckConstraint("confidence between 0 and 1", name="confidence"),
        CheckConstraint("revenue_exposure_pct between 0 and 100", name="revenue_exposure_pct"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id"), index=True)
    parent_link_id: Mapped[int | None] = mapped_column(ForeignKey("chain_links.id"))
    hop: Mapped[int]
    need: Mapped[str]
    product: Mapped[str]
    company: Mapped[str]
    ticker: Mapped[str | None] = mapped_column(index=True)
    mechanism: Mapped[str]
    direction: Mapped[str]
    revenue_exposure_pct: Mapped[float | None]
    effect: Mapped[str]
    confidence: Mapped[float]
    claims: Mapped[list[dict]]
    created_at: Mapped[datetime]


class Thesis(Base):
    """A scored forecast. Never updated or deleted; a revision is a new row."""

    __tablename__ = "theses"
    __table_args__ = (
        UniqueConstraint("supersedes_id"),
        CheckConstraint(one_of("stance", "bullish", "bearish", "no_view"), name="stance"),
        CheckConstraint(one_of("trade_type", "fundamental", "sentiment", "event"), name="trade_type"),
        CheckConstraint(one_of("crowding_risk", "low", "medium", "high", "unknown"), name="crowding_risk"),
        CheckConstraint("probability between 0 and 1", name="probability"),
        CheckConstraint("horizon_days > 0", name="horizon_days"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    supersedes_id: Mapped[int | None] = mapped_column(ForeignKey("theses.id"))
    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id"), index=True)
    ticker: Mapped[str] = mapped_column(index=True)
    stance: Mapped[str]
    trade_type: Mapped[str]
    probability: Mapped[float]
    benchmark: Mapped[str]
    horizon_days: Mapped[int]  # trading days
    link_id: Mapped[int | None] = mapped_column(ForeignKey("chain_links.id"))  # the link that led here
    summary: Mapped[str] = mapped_column(server_default="")
    catalysts: Mapped[list[str]]
    counterargument: Mapped[str]
    invalidation: Mapped[str]
    crowding_risk: Mapped[str]
    claims: Mapped[list[dict]]
    created_at: Mapped[datetime]


class Verdict(Base):
    __tablename__ = "verdicts"
    __table_args__ = (
        CheckConstraint(one_of("verdict", "pass", "weaken", "reject"), name="verdict"),
        CheckConstraint("adjusted_probability between 0 and 1", name="adjusted_probability"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    thesis_id: Mapped[int] = mapped_column(ForeignKey("theses.id"), index=True)
    verdict: Mapped[str]
    adjusted_probability: Mapped[float]
    reasons: Mapped[list[str]]
    failed_claims: Mapped[list[str]]
    claims: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime]


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (CheckConstraint(one_of("action", "buy", "sell", "hold"), name="action"),)

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    thesis_id: Mapped[int] = mapped_column(ForeignKey("theses.id"), index=True)
    ticker: Mapped[str]
    action: Mapped[str]
    priority: Mapped[int]
    rationale: Mapped[str]
    claims: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))
    day: Mapped[date]  # the trading day it is for
    created_at: Mapped[datetime]


class Order(Base):
    """One order. An entry with fills is a position; its sales point back to it through entry_id."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("client_order_id"),
        CheckConstraint(one_of("kind", "entry", "exit", "stop"), name="kind"),
        CheckConstraint(one_of("status", "open", "done", "expired", "cancelled"), name="status"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint(one_of("venue", "simulator", "ibkr"), name="venue"),
        CheckConstraint("(kind = 'entry') = (entry_id is null)", name="entry_id"),
        CheckConstraint("kind <> 'entry' or (limit_price > stop_price and stop_price > 0)", name="prices"),
        Index(None, "status", "day"),
    )

    # Made from the day, ticker and side, so that a repeated run cannot place an order twice.
    client_order_id: Mapped[str]
    mode: Mapped[str]
    thesis_id: Mapped[int] = mapped_column(ForeignKey("theses.id"))
    entry_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    ticker: Mapped[str]
    kind: Mapped[str]
    day: Mapped[date]  # the trading day it is for, or from which on if it is a sale
    quantity: Mapped[float]
    limit_price: Mapped[float | None]
    stop_price: Mapped[float | None]
    max_days: Mapped[int | None]  # trading days until the position is sold
    small_risky: Mapped[bool]
    reason: Mapped[str]
    status: Mapped[str]
    created_at: Mapped[datetime]
    # Who fills it: our simulator, or the owner's practice account at Interactive Brokers.
    venue: Mapped[str] = mapped_column(server_default="simulator")
    sent_at: Mapped[datetime | None]  # to the broker
    note: Mapped[str | None]  # why the broker or we didn't go through with it


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (UniqueConstraint("order_id", "day"),
                      CheckConstraint("quantity > 0 and price > 0 and cost >= 0", name="amounts"))

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    day: Mapped[date]
    quantity: Mapped[float]
    price: Mapped[float]  # after slippage
    cost: Mapped[float]  # commission
    created_at: Mapped[datetime]


class BrokerExecution(Base):
    """One trade in the practice account as the broker reported it. The fills of its orders follow from these."""

    __tablename__ = "broker_executions"
    __table_args__ = (UniqueConstraint("exec_id"), CheckConstraint("quantity > 0 and price > 0", name="amounts"))

    exec_id: Mapped[str]  # without the number that a correction raises
    revision: Mapped[str]
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    day: Mapped[date]
    quantity: Mapped[float]
    price: Mapped[float]
    commission: Mapped[float | None]  # null until the broker reports it
    seen_at: Mapped[datetime]


class BrokerCheck(Base):
    """One look at the practice account, and what didn't match our books."""

    __tablename__ = "broker_checks"

    at: Mapped[datetime]
    account: Mapped[str]  # only its last three characters
    problems: Mapped[list[dict]]


class RiskDecision(Base):
    """What the risk limits made of one proposal."""

    __tablename__ = "risk_decisions"
    __table_args__ = (UniqueConstraint("proposal_id"),)

    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    approved: Mapped[bool]
    reasons: Mapped[list[str]]
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    detail: Mapped[dict]
    created_at: Mapped[datetime]


class AccountDay(Base):
    """The account at one trading day's close. The first row holds the starting cash."""

    __tablename__ = "account_days"
    __table_args__ = (UniqueConstraint("day"),)

    day: Mapped[date]
    cash: Mapped[float]
    equity: Mapped[float]
    positions: Mapped[list[dict]]
    created_at: Mapped[datetime]


class Halt(Base):
    """A pulled kill switch. Only the owner ends it."""

    __tablename__ = "halts"

    started_at: Mapped[datetime]
    reason: Mapped[str]
    ended_at: Mapped[datetime | None]


class DailyRun(Base):
    """One pass through the daily research. At most one is unfinished."""

    __tablename__ = "daily_runs"
    __table_args__ = (
        CheckConstraint(one_of("trigger", "schedule", "owner"), name="trigger"),
        CheckConstraint(one_of("status", "running", "waiting", "succeeded", "failed"), name="status"),
        Index(None, "day"),
    )

    day: Mapped[date]  # in New York
    trigger: Mapped[str]
    status: Mapped[str]  # waiting: it tries again by itself
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    note: Mapped[str | None]


class DailyStep(Base):
    """One try at one step. The latest try of a step counts."""

    __tablename__ = "daily_steps"
    __table_args__ = (
        CheckConstraint(one_of("status", "running", "succeeded", "failed", "waiting", "skipped"), name="status"),
    )

    daily_run_id: Mapped[int] = mapped_column(ForeignKey("daily_runs.id"), index=True)
    step: Mapped[str]
    status: Mapped[str]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    retry_at: Mapped[datetime | None]
    output: Mapped[str] = mapped_column(server_default="")  # what the command printed


class OwnerGoals(Base):
    """What the owner wants from the portfolio. The latest row counts, and earlier ones are its history."""

    __tablename__ = "owner_goals"

    saved_at: Mapped[datetime]
    goals: Mapped[dict]


class Watched(Base):
    """What the owner follows in the app. The accounts of companies are collected, but the daily research isn't told."""

    __tablename__ = "watched"
    __table_args__ = (UniqueConstraint("ticker"),)

    ticker: Mapped[str]  # or a code with a colon for what isn't listed, such as FX:EURUSD
    added_at: Mapped[datetime]
    flagged: Mapped[bool] = mapped_column(server_default=false())


class HoldingsImport(Base):
    """What the owner really holds in one place, from a file they chose in the app. The latest of each name counts.

    `rows` are made by `holdings.read`, with `listed`: the US listing of the same company, if there is one, and `same`:
    whether the holding is that listing itself, so that its price applies.
    """

    __tablename__ = "holdings_imports"
    __table_args__ = (Index(None, "name", "id"),)

    name: Mapped[str]
    imported_at: Mapped[datetime]
    day: Mapped[date]  # that the file is from
    rows: Mapped[list[dict]]


class Note(Base):
    """What the owner wrote about a company, or about anything if there is no ticker. No agent reads it."""

    __tablename__ = "notes"
    __table_args__ = (Index(None, "ticker"),)

    ticker: Mapped[str | None]
    text: Mapped[str]
    written_at: Mapped[datetime]


class DealFiling(Base):
    """A filing about a merger or takeover. `parties` have cik, name, ticker, about and shell."""

    __tablename__ = "deal_filings"
    __table_args__ = (UniqueConstraint("accession"), Index(None, "filed_at"))

    accession: Mapped[str]
    form: Mapped[str]
    filed_at: Mapped[datetime]
    parties: Mapped[list] = mapped_column(JSONB)
    first_seen_at: Mapped[datetime]
    backfilled: Mapped[bool] = mapped_column(server_default=false())


class BreakingRead(Base):
    """What the breaking-news monitor did with one piece of evidence. Holds no text of a social post."""

    __tablename__ = "breaking_reads"
    __table_args__ = (UniqueConstraint("evidence_id"), Index(None, "read_at"))

    evidence_id: Mapped[int] = mapped_column(ForeignKey("evidence.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_runs.id"))  # none if a rule decided
    read_at: Mapped[datetime]
    dropped: Mapped[str | None]  # why it went no further
    companies: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))  # ticker and direction


class BreakingEvent(Base):
    """One piece of breaking news about one stock or fund, with every report of it. Nothing trades on it."""

    __tablename__ = "breaking_events"
    __table_args__ = (
        CheckConstraint(one_of("direction", "bullish", "bearish", "unclear"), name="direction"),
        CheckConstraint(one_of("event_type", *get_args(BreakingType)), name="event_type"),
        CheckConstraint(one_of("confirmed_by", "official", "outlets"), name="confirmed_by"),
        CheckConstraint("(confirmed_at is null) = (confirmed_by is null)", name="confirmed"),
        CheckConstraint("importance between 0 and 3", name="importance"),
        Index(None, "ticker", "made_at"), Index(None, "made_at"),
    )

    ticker: Mapped[str]
    direction: Mapped[str]
    event_type: Mapped[str]
    importance: Mapped[int]
    headline: Mapped[str]
    claims: Mapped[list[dict]]
    evidence_ids: Mapped[list[int]]  # the first report first
    made_at: Mapped[datetime]  # when the monitor knew of it
    confirmed_at: Mapped[datetime | None]
    confirmed_by: Mapped[str | None]
    told_at: Mapped[datetime | None]  # when the owner got a message


class WorldEvent(Base):
    """A subject that suddenly filled the news, and the companies Claude thinks it could help or hurt. Nothing trades on it."""

    __tablename__ = "world_events"
    __table_args__ = (
        CheckConstraint(one_of("confirmed_by", "official", "outlets"), name="confirmed_by"),
        CheckConstraint("(confirmed_at is null) = (confirmed_by is null)", name="confirmed"),
        CheckConstraint("importance between 0 and 3", name="importance"),
        Index(None, "found_at"),
    )

    subject: Mapped[str]
    sites: Mapped[int]  # that wrote about it within an hour
    evidence_ids: Mapped[list[int]]
    found_at: Mapped[datetime]
    run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_runs.id"))
    read_at: Mapped[datetime | None]
    dropped: Mapped[str | None]  # why it isn't shown
    importance: Mapped[int | None]
    headline: Mapped[str | None]
    claims: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))
    effects: Mapped[list[dict]] = mapped_column(server_default=text("'[]'::jsonb"))  # ticker, company, direction, why and tie
    confirmed_at: Mapped[datetime | None]
    confirmed_by: Mapped[str | None]
    told_at: Mapped[datetime | None]


class TradingHalt(Base):
    """A stock whose trading was stopped, as Nasdaq reports it for all US exchanges."""

    __tablename__ = "trading_halts"
    __table_args__ = (UniqueConstraint("symbol", "halted_at", "reason"),)

    symbol: Mapped[str]
    reason: Mapped[str]  # Nasdaq's code
    halted_at: Mapped[datetime]
    first_seen_at: Mapped[datetime]


class XPost(Base):
    """What a post in the X feed is about, by plain rules. Holds none of its text. Nothing trades on it."""

    __tablename__ = "x_posts"
    __table_args__ = (
        CheckConstraint(one_of("market", *MARKETS), name="market"),
        CheckConstraint(one_of("direction", "bullish", "bearish", "unclear"), name="direction"),
        UniqueConstraint("evidence_id"), Index(None, "posted_at"),
    )

    evidence_id: Mapped[int] = mapped_column(ForeignKey("evidence.id"))
    account: Mapped[str]  # its name on X, as the owner listed it
    market: Mapped[str]   # the group it was in
    links: Mapped[list[dict]]  # market, symbol, name and the symbol whose prices it follows
    direction: Mapped[str]
    posted_at: Mapped[datetime]
    seen_at: Mapped[datetime]
    told_at: Mapped[datetime | None]


class CompanyCode(Base):
    """The SEC's code for what a company does."""

    __tablename__ = "company_codes"
    __table_args__ = (UniqueConstraint("ticker"),)

    ticker: Mapped[str]
    code: Mapped[int]
    title: Mapped[str]
    first_seen_at: Mapped[datetime]


class PriceAlert(Base):
    """A price the owner wants to hear about. `watching.reached` works out whether it was reached."""

    __tablename__ = "price_alerts"
    __table_args__ = (CheckConstraint("price > 0", name="price"), Index(None, "ticker"))

    ticker: Mapped[str]
    rises: Mapped[bool]  # true if the price has to rise to it, false if it has to fall
    price: Mapped[float]  # in the shares of the day it was set. Later splits restate it
    set_at: Mapped[datetime]
    told_at: Mapped[datetime | None]  # when the owner got a message


class Strategy(Base):
    """A trading strategy the owner writes in the app. Neither the research nor the practice account uses it."""

    __tablename__ = "strategies"

    name: Mapped[str]
    code: Mapped[str]
    saved_at: Mapped[datetime]


class StrategyPractice(Base):
    """A strategy followed on days that came after it was written, with money of its own. Its result is worked out from prices."""

    __tablename__ = "strategy_practice"

    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), index=True)
    code: Mapped[str]  # as it was on that day. Later changes to the strategy don't reach it
    tickers: Mapped[list[str]]
    money: Mapped[float]
    started_at: Mapped[datetime]
    begins: Mapped[date]  # the first day it can trade
    ended_on: Mapped[date | None]


class StrategyRun(Base):
    """One test of a strategy, or one look at how its practice is going."""

    __tablename__ = "strategy_runs"
    __table_args__ = (CheckConstraint(one_of("status", "working", "done", "failed"), name="status"),)

    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), index=True)
    practice_id: Mapped[int | None] = mapped_column(ForeignKey("strategy_practice.id", ondelete="CASCADE"), index=True)
    code: Mapped[str]
    tickers: Mapped[list[str]]
    money: Mapped[float]
    since: Mapped[date | None]  # none for all stored prices
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    status: Mapped[str]
    error: Mapped[str | None]
    result: Mapped[dict | None]


class Question(Base):
    """A question the owner asked in the app, and Claude's answer after code checked it."""

    __tablename__ = "questions"
    __table_args__ = (
        CheckConstraint(one_of("status", "working", "answered", "failed"), name="status"),
    )

    chat_id: Mapped[int | None] = mapped_column(ForeignKey("questions.id"), index=True)  # the chat's first question
    asked_at: Mapped[datetime]
    text: Mapped[str]
    status: Mapped[str]
    answer: Mapped[dict | None]
    error: Mapped[str | None]
    run_ids: Mapped[list[int]]
    finished_at: Mapped[datetime | None]


class BrokerReading(Base):
    """The owner's real account as the broker showed it at one moment. Nothing trades on it."""

    __tablename__ = "broker_readings"

    broker: Mapped[str]
    account: Mapped[str]  # only its last three characters
    practice: Mapped[bool]
    read_at: Mapped[datetime]
    currency: Mapped[str]
    equity: Mapped[float]
    cash: Mapped[float]
    positions: Mapped[list[dict]]
