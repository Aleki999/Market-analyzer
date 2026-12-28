"""Triage: a cheap model tags new evidence by topic, company, type and relevance."""

import csv
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import get_args

from sqlalchemy import Select, func, not_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, Client, run_agent
from .config import Settings
from .evidence import normalize
from .records import EventType, TriagedItem, TriageReport
from .tables import AgentRun, Asset, Evidence, Triage

# Not "web": those pages were fetched by our own agents, so counting them would echo our own interest.
KINDS = ("news", "filing", "macro", "social")
# Words that say what sort of news it is, not what is changing. As topics they would mix unrelated items.
TOO_BROAD = {*get_args(EventType), "economy", "market", "markets", "stock_market", "stocks", "news",
             "business", "technology", "guidance", "revenue", "sales", "regulation", "litigation", "lawsuit", "dividend",
             "dividends", "mergers_and_acquisitions", "acquisition", "acquisitions"}
# Collected only for the breaking-news monitor. Tagging them too would cost more of the plan and tilt the signals.
FOR_THE_MONITOR = ("headlines", "world_events", "x_breaking")
# Tagged for the app's Canadian side only. The research is about US listings, so whoever reads tags for it leaves these out.
FOR_THE_APP = ("canadian_filings",)
GIVE_UP_AFTER = 2  # bad replies about one item on its own


class TriageError(RuntimeError):
    pass


@dataclass
class TriageResult:
    tagged: int = 0
    failed: list[int] = field(default_factory=list)
    cost_usd: Decimal = Decimal(0)


def topic_name(raw: str) -> str:
    """One spelling per topic, or nothing if it is too broad to count. It also strips anything but
    letters, digits and underscores."""
    name = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")[:40].strip("_")
    return "" if name in TOO_BROAD else name


def copy_key(text: str) -> str:
    """The same for posts that differ only in links, case and punctuation."""
    words = re.sub(r"\W+", " ", re.sub(r"https?://\S+", " ", normalize(text).lower())).strip()
    return hashlib.sha256(words.encode()).hexdigest()[:16]


def _hopeless() -> Select:
    """Items that kept getting bad replies even when sent alone, such as refusals."""
    item = AgentRun.input_evidence_ids[1]
    return (select(item).where(
        AgentRun.agent == "triage", AgentRun.status == "failed", AgentRun.bad_reply,
        func.cardinality(AgentRun.input_evidence_ids) == 1)
        .group_by(item).having(func.count() >= GIVE_UP_AFTER))


def waiting(session: Session, settings: Settings, as_of: datetime, days: int | None = None) -> list[int]:
    """Evidence still to be tagged, newest first, after the filters that cost nothing."""
    start = as_of - timedelta(days=days or settings.triage.lookback_days)
    return list(session.scalars(
        select(Evidence.id).where(
            Evidence.kind.in_(KINDS), Evidence.source.not_in(FOR_THE_MONITOR), Evidence.duplicate_of.is_(None), Evidence.withdrawn_at.is_(None),
            Evidence.first_seen_at > start, Evidence.first_seen_at <= as_of,
            *[not_(Evidence.title.icontains(phrase, autoescape=True))
              for phrase in settings.triage.skip_titles],
            ~select(Triage.id).where(Triage.evidence_id == Evidence.id).exists(),
            Evidence.id.not_in(_hopeless()))
        .order_by(Evidence.first_seen_at.desc(), Evidence.id.desc())))


def known_topics(session: Session, settings: Settings, as_of: datetime) -> list[str]:
    """The configured topics, then the ones used most in the past 30 days."""
    name = func.unnest(Triage.topics).label("name")
    used = select(name).join(Evidence, Evidence.id == Triage.evidence_id).where(Evidence.source.not_in(FOR_THE_APP), Triage.seen_at <= as_of, Triage.seen_at > as_of - timedelta(days=30),
                              Triage.relevance > 0).subquery()
    recent = session.scalars(select(used.c.name).where(used.c.name.not_in(TOO_BROAD)).group_by(used.c.name)
                             .order_by(func.count().desc(), used.c.name).limit(80))
    return list(dict.fromkeys([*settings.topics, *recent]))


def triage(sessions: sessionmaker[Session], settings: Settings, client: Client, *,
           as_of: datetime, days: int | None = None) -> TriageResult:
    """Tag everything waiting. Raises on a budget stop or an API failure, keeping what was done."""
    with sessions() as session:
        symbols = set(session.scalars(select(Asset.symbol)))
        ids = waiting(session, settings, as_of, days)
    if not symbols:
        raise TriageError("no list of valid tickers yet: run `desk collect massive_tickers` first")
    result, size = TriageResult(), settings.triage.batch_size
    for start in range(0, len(ids), size):
        _tag(sessions, settings, client, ids[start:start + size], as_of, symbols, result)
    return result


def _tag(sessions, settings, client, ids: list[int], as_of, symbols: set[str], result: TriageResult):
    def complete(report: TriageReport) -> None:
        if sorted(i.evidence_id for i in report.items) != sorted(ids):
            raise ValueError("the reply does not have exactly one entry per item")

    with sessions() as session:
        topics = known_topics(session, settings, as_of)
        items = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_(ids)))}
    try:
        reply = run_agent(
            sessions, settings, client, "triage", TriageReport, evidence_ids=ids, as_of=as_of,
            inputs={"topics": topics,
                    "source_tickers": {str(i): e.tickers[:10] for i, e in items.items() if e.tickers}},
            text_chars=settings.triage.text_chars, check=complete)
    except BadReply as e:
        result.cost_usd += e.cost_usd
        if len(ids) == 1:
            result.failed += ids
            return
        # One odd item can spoil a batch, so halve it until that item is alone.
        middle = len(ids) // 2
        for part in (ids[:middle], ids[middle:]):
            _tag(sessions, settings, client, part, as_of, symbols, result)
        return
    result.cost_usd += reply.cost_usd
    with sessions.begin() as session:
        session.execute(insert(Triage).values([
            _row(item, items[item.evidence_id], reply.run_id, as_of, symbols) for item in reply.output.items
        ]).on_conflict_do_nothing())
    result.tagged += len(ids)


def _row(item: TriagedItem, evidence: Evidence, run_id: int, as_of: datetime, symbols: set[str]) -> dict:
    named = [t.upper().lstrip("$").replace("-", ".") for t in item.tickers]
    if evidence.kind == "filing":  # the SEC says who filed, so that needs no judgement
        named += [t.replace("-", ".") for t in evidence.tickers]
    named = list(dict.fromkeys(named))
    return dict(
        run_id=run_id, evidence_id=item.evidence_id, seen_at=as_of,
        topics=list(dict.fromkeys(filter(None, map(topic_name, item.topics))))[:3],
        tickers=[t for t in named if t in symbols],
        rejected_tickers=[t[:12] for t in named if t not in symbols],
        event_type=item.event_type, real_world_action=item.real_world_action,
        relevance=item.relevance, manipulation_risk=item.manipulation_risk, sentiment=item.sentiment, industry=item.industry,
        copy_key=copy_key(evidence.text) if evidence.kind == "social" else None)


def followed_tickers(session: Session, settings: Settings, as_of: datetime) -> list[str]:
    """The watchlist, then the tickers named most in relevant items over the past 30 days."""
    name = func.unnest(Triage.tickers).label("name")
    named = select(name).join(Evidence, Evidence.id == Triage.evidence_id).where(Evidence.source.not_in(FOR_THE_APP), Triage.seen_at <= as_of, Triage.seen_at > as_of - timedelta(days=30),
                               Triage.relevance >= 2).subquery()
    top = session.scalars(select(named.c.name).group_by(named.c.name)
                          .order_by(func.count().desc(), named.c.name).limit(settings.signals.max_followed))
    return list(dict.fromkeys([*settings.watchlist, *top]))


# --- checking triage against a person

SHEET = ("evidence_id", "source", "published_at", "url", "title", "text")
ANSWERS = ("topics", "tickers", "event_type", "real_world_action", "relevance", "manipulation_risk")


def export_labels(session: Session, path: Path, count: int) -> int:
    """Write random tagged items to a CSV with empty answer columns, so the tags can't sway the reader."""
    rows = session.scalars(select(Evidence).join(Triage, Triage.evidence_id == Evidence.id)
                           .where(Evidence.withdrawn_at.is_(None)).order_by(func.random()).limit(count)).all()

    def safe(value) -> str:  # a spreadsheet would run a cell that starts like a formula
        cell = "" if value is None else str(value)[:1500]
        return "'" + cell if cell[:1] in ("=", "+", "-", "@", "\t", "\r") else cell

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", newline="", encoding="utf-8-sig") as f:  # never overwrite finished labels
        writer = csv.writer(f)
        writer.writerow(SHEET + ANSWERS)
        for e in rows:
            writer.writerow([e.id, *(safe(getattr(e, column)) for column in SHEET[1:]), *[""] * len(ANSWERS)])
    return len(rows)


def score_labels(session: Session, path: Path) -> tuple[int, dict[str, float]]:
    """Agreement by field between a filled-in sheet and triage, over the rows that were labelled."""
    def names(cell: str) -> set[str]:
        return {part.strip() for part in re.split(r"[,;]", cell) if part.strip()}

    with path.open(newline="", encoding="utf-8-sig") as f:
        sheet = [row for row in csv.DictReader(f) if row["relevance"].strip()]
    tags = {t.evidence_id: t for t in session.scalars(
        select(Triage).where(Triage.evidence_id.in_([int(row["evidence_id"]) for row in sheet])))}
    matches: dict[str, list[bool]] = {}
    for line, row in enumerate(sheet, 1):
        tag = tags.get(int(row["evidence_id"]))
        action, risk, event = (row[k].strip().lower() for k in
                               ("real_world_action", "manipulation_risk", "event_type"))
        if tag is None or action not in ("true", "false", "yes", "no"):
            raise ValueError(f"labelled row {line}: " + (
                "real_world_action must be yes or no" if tag else "this item has no tags"))
        relevance = int(row["relevance"])
        mine, theirs = {topic_name(t) for t in names(row["topics"])}, set(tag.topics)
        for name, same in {
            "topics (at least one shared, or both empty)": bool(mine & theirs) or mine == theirs,
            "tickers": {t.upper() for t in names(row["tickers"])} == set(tag.tickers),
            "event_type": event.replace(" ", "_") == tag.event_type,
            "real_world_action": (action in ("true", "yes")) == tag.real_world_action,
            "relevance": relevance == tag.relevance,
            "relevance (within 1)": abs(relevance - tag.relevance) <= 1,
            "manipulation_risk": risk == tag.manipulation_risk,
        }.items():
            matches.setdefault(name, []).append(same)
    return len(sheet), {name: sum(same) / len(same) for name, same in matches.items()}
