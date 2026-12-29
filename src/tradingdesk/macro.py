"""The macro job: a daily overview and the short list of themes worth deeper research."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from rapidfuzz import fuzz
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, sessionmaker

from .agents import Client
from .budget import NEW_YORK
from .config import Settings
from .evidence import normalize
from .records import MacroReport
from .records import Theme as ThemeRecord
from .stages import research_and_write
from .tables import CalendarEvent, Evidence, Observation, Signal, Theme, ThemeUpdate, Triage
from .triage import FOR_THE_APP

MAX_THEMES = 8
SAME_NAME = 90
FRESH = timedelta(hours=24)
# Signal names worth showing, and how many of the highest of each.
SHOWN = {"mention_z": 15, "acceleration": 10, "source_spread": 15, "lead_gap": 15, "volume_ratio": 10}
# How to read the FRED series: a level in percent, or an index whose growth over a year matters.
FIGURES = {
    "DFF": ("Federal funds rate", "percent"), "DFEDTARU": ("Fed target, upper limit", "percent"),
    "DGS2": ("2-year Treasury yield", "percent"), "DGS10": ("10-year Treasury yield", "percent"),
    "T10Y2Y": ("10-year minus 2-year yield", "percentage points"),
    "CPIAUCSL": ("Consumer prices", "index"), "CPILFESL": ("Core consumer prices", "index"),
    "PCEPI": ("PCE prices", "index"), "PCEPILFE": ("Core PCE prices", "index"),
    "PAYEMS": ("Payrolls", "thousands"), "UNRATE": ("Unemployment rate", "percent"),
    "BAMLC0A0CM": ("Investment-grade spread", "percentage points"),
    "BAMLH0A0HYM2": ("High-yield spread", "percentage points"), "DTWEXBGS": ("Broad dollar index", "index")}


class MacroError(RuntimeError):
    pass


@dataclass
class MacroResult:
    report: MacroReport
    themes: list[tuple[int, bool, ThemeRecord]]  # id, whether it is new, and what was said
    calendar: list[dict]
    figures: list[dict]
    dropped_claims: list[dict]
    unsupported_themes: list[str]
    pages: int
    cost_usd: Decimal
    searched: bool


def macro(sessions: sessionmaker[Session], settings: Settings, client: Client, *,
          as_of: datetime | None = None) -> MacroResult:
    """Write today's overview and themes. With as_of, replay that moment without web search."""
    live, now = as_of is None, as_of or datetime.now(UTC)
    with sessions() as session:
        if newer := session.scalar(select(func.max(ThemeUpdate.as_of)).where(ThemeUpdate.as_of > now)):
            raise MacroError(f"themes were already written for {newer:%Y-%m-%d %H:%M}Z, which is later. "
                             "Replay in a separate database, or history would be rewritten")
        earlier = earlier_themes(session, settings, now)
        since = max((t["last_seen_at"] for t in earlier), default=None)
        # At least a day, and after a weekend everything since the last overview.
        since = min(now - FRESH, max(since or now - FRESH, now - timedelta(days=4)))
        ids = top_evidence(session, settings, since, now)
        calendar = coming_up(session, settings, now)
        figures = official_figures(session, settings, now)
        inputs = {"previous_overview_covers_until": since.isoformat(), "signals": signal_table(session, now),
                  "calendar": calendar, "official_figures": figures,
                  "earlier_themes": [t | {"last_seen_at": t["last_seen_at"].isoformat()} for t in earlier]}
    if not ids:
        raise MacroError("no relevant tagged evidence in that period: run `desk collect` and `desk triage`")

    known = {t["theme_id"]: t["name"] for t in earlier}
    reply = research_and_write(
        sessions, settings, client, researcher="macro_research", writer="macro_themes",
        output_model=MacroReport, inputs=inputs, evidence_ids=ids, now=now, live=live,
        research_chars=settings.macro.research_chars, write_up_chars=settings.macro.write_up_chars,
        check=lambda report: _check(report, known))
    report = reply.output
    unsupported = [t.name for t in report.themes if not t.claims]
    report.themes = [t for t in report.themes if t.claims]
    report.upcoming = [u for u in report.upcoming if u.claims]
    themes = save_themes(sessions, report.themes, known, reply.run_id, reply.moment)
    return MacroResult(report, themes, calendar, figures, reply.dropped_claims, unsupported, reply.pages,
                       reply.cost_usd, live)


# --- what the agents are shown


def top_evidence(session: Session, settings: Settings, since: datetime, now: datetime) -> list[int]:
    """The most relevant tagged items. Social posts reach the agents only as counts in the signals,
    because their text is erased after a few days and must not be quoted."""
    return list(session.scalars(
        select(Evidence.id).join(Triage, Triage.evidence_id == Evidence.id).where(
            Triage.relevance >= 2, Triage.manipulation_risk != "high", Triage.seen_at <= now,
            Evidence.kind != "social", Evidence.source.not_in(FOR_THE_APP), Evidence.duplicate_of.is_(None),
            Evidence.first_seen_at > since, Evidence.first_seen_at <= now)
        .order_by(Triage.relevance.desc(), Triage.real_world_action.desc(),
                  Evidence.first_seen_at.desc(), Evidence.id.desc())
        .limit(settings.macro.max_evidence)))


def signal_table(session: Session, now: datetime) -> dict:
    """The highest signals of the latest measurement, which must be recent."""
    measured = session.scalar(select(func.max(Signal.as_of)).where(Signal.as_of <= now))
    if measured is None or now - measured > FRESH:
        raise MacroError("no signals from the past 24 hours: run `desk signals` first")
    table: dict = {"measured_at": measured.isoformat()}
    for name, count in SHOWN.items():
        this = select(Signal).where(Signal.as_of == measured, Signal.name == name)
        top = session.scalars(this.where(Signal.value > 0)
                              .order_by(Signal.value.desc(), Signal.entity).limit(count))
        table[name] = [{"about": f"{s.entity_type} {s.entity}", "source": s.source,
                        "value": round(s.value, 2), "detail": s.detail} for s in top]
        table[f"{name}_missing"] = session.scalar(select(func.count()).select_from(
            this.where(Signal.value.is_(None)).subquery()))
    return table


def official_figures(session: Session, settings: Settings, now: datetime) -> list[dict]:
    """The latest value of each FRED series as known at `now`, the one before, and a year's growth."""
    figures = []
    for series in settings.fred_series:
        known = {day: float(value) for day, value in session.execute(
            select(Observation.period_end, Observation.value).where(
                Observation.source == "fred", Observation.series == series, Observation.first_seen_at <= now,
                Observation.period_end > now.date() - timedelta(days=500))
            .order_by(Observation.period_end, Observation.version))}  # the last revision wins
        if not known:
            continue
        name, unit = FIGURES.get(series, (series, "as published"))
        day, *before = sorted(known, reverse=True)
        figure = {"series": series, "name": name, "unit": unit, "date": day.isoformat(), "value": known[day]}
        if before:
            figure["previous"] = known[before[0]]
        year_ago = day - timedelta(days=365)
        old = [d for d in before if timedelta(0) <= year_ago - d <= timedelta(days=7)
               or (d.month, d.day, d.year) == (day.month, day.day, day.year - 1)]
        if unit == "index" and old:
            figure["percent_change_on_year"] = round(100 * (known[day] / known[old[0]] - 1), 1)
        figures.append(figure)
    return figures


def outlets(evidence: Sequence[Evidence]) -> list[str]:
    """Who published these items. Several articles from one site are one source."""
    return sorted({(urlsplit(e.url or "").hostname or e.source).removeprefix("www.") for e in evidence})


def coming_up(session: Session, settings: Settings, now: datetime) -> list[dict]:
    today = now.astimezone(NEW_YORK).date()
    events: dict[tuple[date, str], None] = dict.fromkeys(
        (e.day, e.name) for e in session.scalars(select(CalendarEvent).where(
            CalendarEvent.day >= today, CalendarEvent.first_seen_at <= now,
            CalendarEvent.day <= today + timedelta(days=settings.macro.calendar_days),
            or_(CalendarEvent.withdrawn_at.is_(None), CalendarEvent.withdrawn_at > now))
            .order_by(CalendarEvent.day, CalendarEvent.name)))
    return [{"day": day.isoformat(), "event": name} for day, name in events]


def earlier_themes(session: Session, settings: Settings, now: datetime) -> list[dict]:
    """The latest view of every theme seen recently, newest first."""
    latest = (select(ThemeUpdate).where(
        ThemeUpdate.as_of <= now, ThemeUpdate.as_of > now - timedelta(days=settings.macro.history_days))
        .ext(distinct_on(ThemeUpdate.theme_id))
        .order_by(ThemeUpdate.theme_id, ThemeUpdate.as_of.desc(), ThemeUpdate.id.desc()))
    first = dict(session.execute(select(Theme.id, Theme.first_seen_at)).all())
    updates = sorted(session.scalars(latest), key=lambda u: (-u.as_of.timestamp(), u.rank))
    return [{"theme_id": u.theme_id, "name": u.name, "summary": u.summary, "stage": u.stage,
             "direction": u.direction, "confidence": u.confidence, "expected_signs": u.expected_signs,
             "disproof": u.disproof, "first_seen_at": first[u.theme_id].isoformat(),
             "last_seen_at": u.as_of} for u in updates]


# --- what is kept


def _check(report: MacroReport, known: dict[int, str]) -> None:
    if len(report.themes) > MAX_THEMES:
        raise ValueError(f"more than {MAX_THEMES} themes")
    used = [t.theme_id for t in report.themes if t.theme_id is not None]
    if unknown := {*used, *(e.theme_id for e in report.ended)} - known.keys():
        raise ValueError(f"unknown theme ids: {sorted(unknown)}")
    if len(set(used)) < len(used):
        raise ValueError("two themes continue the same earlier theme")


def save_themes(sessions: sessionmaker[Session], records: Sequence[ThemeRecord], known: dict[int, str],
                run_id: int, moment: datetime) -> list[tuple[int, bool, ThemeRecord]]:
    """Store each theme under its lasting id. One with nearly the same name as an earlier theme
    continues it, even if the agent called it new."""
    free = known.keys() - {r.theme_id for r in records}
    saved = []
    with sessions.begin() as session:
        for rank, record in enumerate(records, 1):
            theme_id = record.theme_id
            if theme_id is None:
                name = normalize(record.name).lower()
                score, match = max(((fuzz.token_sort_ratio(name, normalize(known[i]).lower()), i)
                                    for i in free), default=(0, None))
                theme_id = match if score >= SAME_NAME else None
                free -= {theme_id}
            new = theme_id is None
            if new:
                theme = Theme(run_id=run_id, name=record.name, first_seen_at=moment)
                session.add(theme)
                session.flush()
                theme_id = theme.id
            session.add(ThemeUpdate(theme_id=theme_id, run_id=run_id, as_of=moment, rank=rank,
                                    **record.model_dump(mode="json", exclude={"theme_id"})))
            saved.append((theme_id, new, record))
    return saved
