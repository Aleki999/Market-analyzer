"""Database tables. All timestamps are timezone-aware and stored in UTC."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Index, MetaData, Numeric, String,
    Text, UniqueConstraint, false, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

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
        Index("ix_evidence_tickers", "tickers", postgresql_using="gin"),
        Index("ix_evidence_topics", "topics", postgresql_using="gin"),
    )

    source: Mapped[str]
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
    tickers: Mapped[list[str]] = mapped_column(server_default=text("'{}'"))
    topics: Mapped[list[str]] = mapped_column(server_default=text("'{}'"))


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(one_of("status", "running", "succeeded", "failed", "blocked"), name="status"),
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
    # While running, the most this call could cost. Afterwards, what it did cost.
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    status: Mapped[str]
    error: Mapped[str | None]


class Theme(Base):
    __tablename__ = "themes"
    __table_args__ = (
        CheckConstraint(one_of("stage", "emerging", "building", "crowded", "fading"), name="stage"),
        CheckConstraint(one_of("direction", "bullish", "bearish", "mixed"), name="direction"),
        CheckConstraint("confidence between 0 and 1", name="confidence"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    name: Mapped[str]
    summary: Mapped[str]
    stage: Mapped[str]
    direction: Mapped[str]
    horizon_days: Mapped[int]
    confidence: Mapped[float]
    claims: Mapped[list[dict]]
    first_seen_at: Mapped[datetime]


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
    horizon_days: Mapped[int]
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
    created_at: Mapped[datetime]
