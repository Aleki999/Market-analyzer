"""Forecasts: research on each selected company, a frozen thesis, and a review by a second agent."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, BudgetExceeded, Client, run_agent
from .budget import NEW_YORK
from .calendar import horizon_end
from .companies import TIES, known_ties, passages
from .config import Settings
from .records import Thesis as ThesisRecord
from .records import Verdict as VerdictRecord
from .stages import research_and_write
from .tables import AgentRun, Candidate, ChainLink, Evidence, Observation, Signal, ThemeUpdate, Thesis, Triage, Verdict
from .triage import FOR_THE_APP

STALE = timedelta(days=4)
FUNDAMENTAL_DAYS = (20, 120)  # trading days
HORIZONS = (1, 2, 3, 5, *range(10, 121, 10))  # those whose end date the author is given
# What a forecast needs from a long report, besides customers and suppliers.
HEALTH = (r"going concern|material weakness|at[- ]the[- ]market|substantial dilution|delist|covenant"
          r"|we expect (revenue|net sales|demand)|outlook|backlog|export (control|licen[cs]e)")
# What code measured but the agents should not see: scores and other agents' confidence would sway them.
HIDDEN = {"confidence", "weights", "company", "hop"}


class ResearchError(RuntimeError):
    pass


@dataclass
class Forecast:
    thesis: Thesis
    verdict: Verdict | None = None  # none for "no view", or when the review has not run yet


@dataclass
class ResearchJob:
    done: list[Forecast] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)  # tickers left for the next run
    failed: list[str] = field(default_factory=list)
    stopped_by: str | None = None
    cost_usd: Decimal = Decimal(0)


def research(sessions: sessionmaker[Session], settings: Settings, client: Client, *,
             as_of: datetime | None = None) -> ResearchJob:
    """Write and review a forecast for each selected candidate. With as_of, replay without web search."""
    live, now = as_of is None, as_of or datetime.now(UTC)
    with sessions() as session:
        if newer := session.scalar(select(func.max(Thesis.created_at)).where(Thesis.created_at > now)):
            raise ResearchError(f"forecasts were already written for {newer:%Y-%m-%d %H:%M}Z, which is later. "
                                "Replay in a separate database")
        measured = session.scalar(select(func.max(Candidate.as_of)).where(Candidate.as_of <= now))
        if measured is None or now - measured > STALE:
            raise ResearchError("no candidates from the past 4 days: run `desk candidates` first")
        unreviewed = session.scalars(select(Thesis).where(
            Thesis.stance != "no_view", Thesis.created_at <= now, Thesis.created_at > now - STALE,
            ~select(Verdict.id).where(Verdict.thesis_id == Thesis.id).exists()).order_by(Thesis.id)).all()
        recent = select(Thesis.ticker).where(
            Thesis.created_at <= now, Thesis.created_at > now - timedelta(days=settings.research.refresh_days))
        due = session.scalars(select(Candidate).where(
            Candidate.as_of == measured, Candidate.selected, Candidate.ticker.not_in(recent))
            .order_by(Candidate.rank)).all()
        session.expunge_all()

    job = ResearchJob()
    # Reviews that an earlier run could not finish go first.
    tasks: list[Thesis | Candidate] = [*unreviewed, *due]
    for i, task in enumerate(tasks):
        try:
            if isinstance(task, Candidate):
                thesis = _write(sessions, settings, client, task, now, live, job)
                if thesis is None:
                    continue
            else:
                thesis = task
            forecast = Forecast(thesis)
            job.done.append(forecast)
            if thesis.stance != "no_view":
                forecast.verdict = _review(sessions, settings, client, thesis, now if not live else datetime.now(UTC), job)
        except BudgetExceeded as e:
            job.stopped_by, job.waiting = str(e), [t.ticker for t in tasks[i:]]
            break
        except BadReply as e:  # one company that Claude can't handle must not block the rest
            job.cost_usd += e.cost_usd
            job.failed.append(f"{task.ticker}: {e}")
    return job


# --- the dossier


def dossier(session: Session, settings: Settings, candidate: Candidate, now: datetime) -> tuple[dict, list[int]]:
    """Everything known about a candidate, without any agent's confidence, and the evidence to show."""
    ticker = candidate.ticker
    theme = session.scalars(select(ThemeUpdate).where(
        ThemeUpdate.theme_id == candidate.theme_id, ThemeUpdate.as_of <= now)
        .order_by(ThemeUpdate.as_of.desc(), ThemeUpdate.id.desc()).limit(1)).one()
    path, link = [], session.get_one(ChainLink, candidate.link_id)
    while link:
        path.insert(0, link)
        link = session.get(ChainLink, link.parent_link_id) if link.parent_link_id else None
    measured = session.scalar(select(func.max(Signal.as_of)).where(
        Signal.as_of <= now, Signal.as_of > now - timedelta(days=1)))
    signals = session.scalars(select(Signal).where(
        Signal.as_of == measured, Signal.entity_type == "ticker", Signal.entity == ticker)
        .order_by(Signal.name, Signal.source)).all() if measured else []
    inputs = {
        "company": path[-1].company, "ticker": ticker,
        "theme": {k: getattr(theme, k) for k in (
            "name", "summary", "stage", "direction", "expected_signs", "disproof", "horizon_days")},
        "chain": [{"hop": k.hop, "company": k.company, "product": k.product, "mechanism": k.mechanism,
                   "direction": k.direction, "effect": k.effect,
                   "revenue_exposure_pct": k.revenue_exposure_pct} for k in path],
        "measured": {"as_of": candidate.as_of.isoformat(),
                     **{k: v for k, v in candidate.detail.items() if k not in HIDDEN}},
        "signals": [{"name": s.name, "source": s.source, "value": s.value, "detail": s.detail} for s in signals],
        "accounts": accounts(session, ticker, now),
        "company_map": known_ties(session, [ticker], [path[-1].company], now, 40),
        "latest_overview": latest_overview(session, now),
        "horizon_ends": {days: horizon_end(settings, now, days).isoformat() for days in HORIZONS},
        "benchmarks": settings.benchmarks}
    cited = [c["evidence_id"] for part in (*reversed(path), theme) for c in part.claims]
    ids = dict.fromkeys([*reports(session, ticker, now), *cited, *about(session, settings, ticker, now)])
    return inputs, list(ids)[:settings.research.max_evidence]


def latest_overview(session: Session, now: datetime) -> list[dict]:
    """The facts in the latest macro overview. They can be newer than what the company's theme rests on."""
    run = session.scalars(select(AgentRun).where(
        AgentRun.agent == "macro_themes", AgentRun.status == "succeeded",
        AgentRun.as_of <= now, AgentRun.as_of > now - STALE)
        .order_by(AgentRun.as_of.desc(), AgentRun.id.desc()).limit(1)).first()
    claims = [(area["area"], claim) for area in ((run and run.output) or {}).get("overview", [])
              for claim in area["claims"]]
    sources = {e.id: e for e in session.scalars(select(Evidence).where(
        Evidence.id.in_({c["evidence_id"] for _, c in claims})))}
    return [{"area": area, "fact": c["statement"], "url": sources[c["evidence_id"]].url,
             "published_at": (at := sources[c["evidence_id"]].published_at) and at.isoformat()} for area, c in claims]


def reports(session: Session, ticker: str, now: datetime) -> list[int]:
    """The latest annual and quarterly report, and the announcements of the past 90 days."""
    filings = session.execute(select(Evidence.id, Evidence.title, Evidence.published_at).where(
        Evidence.source == "sec_filings", Evidence.tickers.overlap([ticker.replace(".", "-")]),
        Evidence.first_seen_at <= now, Evidence.published_at > now - timedelta(days=500))
        .order_by(Evidence.published_at.desc())).all()
    annual = [f.id for f in filings if f.title.endswith(": 10-K")][:1]
    quarterly = [f.id for f in filings if f.title.endswith(": 10-Q")][:1]
    news = [f.id for f in filings if ": 8-K" in f.title and f.published_at > now - timedelta(days=90)][:3]
    return [*quarterly, *annual, *news]


def about(session: Session, settings: Settings, ticker: str, now: datetime) -> list[int]:
    """Tagged items about the company, the most relevant first. Social posts reach the agents only as
    counts in the signals."""
    return list(session.scalars(
        select(Evidence.id).join(Triage, Triage.evidence_id == Evidence.id).where(
            Triage.tickers.contains([ticker]), Triage.relevance >= 1, Triage.manipulation_risk != "high",
            Triage.seen_at <= now, Evidence.kind != "social", Evidence.source.not_in(FOR_THE_APP), Evidence.duplicate_of.is_(None),
            Evidence.first_seen_at <= now,
            Evidence.first_seen_at > now - timedelta(days=settings.research.news_days))
        .order_by(Triage.relevance.desc(), Evidence.first_seen_at.desc(), Evidence.id.desc())
        .limit(settings.research.max_evidence)))


def accounts(session: Session, ticker: str, now: datetime) -> dict:
    """Reported figures as known at `now`: the last five quarters and two years, or two balance dates."""
    periods: dict[str, dict] = {}
    for series, start, end, value in session.execute(
            select(Observation.series, Observation.period_start, Observation.period_end, Observation.value).where(
                Observation.source == "sec_facts", Observation.entity == ticker,
                Observation.first_seen_at <= now, Observation.period_end > now.date() - timedelta(days=800),
                ~Observation.series.startswith("EntityCommonStock"))
            .order_by(Observation.first_seen_at, Observation.id)):  # the last filing wins
        periods.setdefault(series, {})[start, end] = float(value)
    found = {}
    for series, values in sorted(periods.items()):
        def latest(shortest: int, longest: int, count: int) -> dict[str, float]:
            chosen = sorted((end, value) for (start, end), value in values.items()
                            if shortest <= (end - start).days <= longest)[-count:]
            return {end.isoformat(): value for end, value in chosen}
        found[series] = {name: figures for name, figures in (
            ("quarters_ending", latest(75, 105, 5)), ("years_ending", latest(340, 385, 2)),
            ("on", latest(0, 0, 2))) if figures}
    return {series: figures for series, figures in found.items() if figures}


def report_excerpts(session: Session, ids: Sequence[int], products: Sequence[str], limit: int) -> dict[int, str]:
    """The useful parts of annual and quarterly reports, which are too long to show."""
    words = [re.escape(p) for p in products if len(p) > 3]
    pattern = re.compile("|".join([TIES.pattern, HEALTH, *words]), re.I)
    long = session.execute(select(Evidence.id, Evidence.text).where(
        Evidence.id.in_(ids), Evidence.source == "sec_filings",
        or_(Evidence.title.endswith(": 10-K"), Evidence.title.endswith(": 10-Q"))))
    return {i: found for i, text in long if (found := passages(text, limit, pattern))}


# --- the two agents


def review_again(sessions: sessionmaker[Session], settings: Settings, client: Client, ticker: str) -> ResearchJob:
    """Judge a company's latest forecast afresh. The earlier verdict stays stored, and the new one counts."""
    with sessions() as session:
        thesis = session.scalars(select(Thesis).where(Thesis.ticker == ticker.upper())
                                 .order_by(Thesis.id.desc()).limit(1)).first()
        if thesis is None or thesis.stance == "no_view":
            raise ResearchError(f"{ticker.upper()} has no bullish or bearish forecast to review")
        session.expunge(thesis)
    job = ResearchJob(done=[Forecast(thesis)])
    try:
        job.done[0].verdict = _review(sessions, settings, client, thesis, datetime.now(UTC), job)
    except BudgetExceeded as e:
        job.stopped_by, job.waiting = str(e), [thesis.ticker]
    except BadReply as e:
        job.cost_usd += e.cost_usd
        job.failed.append(f"{thesis.ticker}: {e}")
    return job


def _write(sessions, settings: Settings, client, candidate: Candidate, now: datetime, live: bool,
           job: ResearchJob) -> Thesis | None:
    with sessions() as session:
        inputs, ids = dossier(session, settings, candidate, now)
        excerpts = report_excerpts(session, ids, [k["product"] for k in inputs["chain"]],
                                   settings.research.filing_chars)
    reply = research_and_write(
        sessions, settings, client, researcher="company_research", writer="thesis", output_model=ThesisRecord,
        inputs=inputs, evidence_ids=ids, now=now, live=live, research_chars=settings.macro.research_chars,
        write_up_chars=settings.macro.write_up_chars, excerpts=excerpts,
        check=lambda t: _check_thesis(t, candidate.ticker, settings))
    job.cost_usd += reply.cost_usd
    record = reply.output
    if record.stance != "no_view" and not record.claims:
        job.failed.append(f"{candidate.ticker}: no claim had a valid quote")
        return None
    with sessions.begin() as session:
        session.expire_on_commit = False
        before = session.scalar(select(func.max(Thesis.id)).where(
            Thesis.ticker == candidate.ticker, Thesis.theme_id == candidate.theme_id))
        thesis = Thesis(run_id=reply.run_id, supersedes_id=before, theme_id=candidate.theme_id,
                        link_id=candidate.link_id, created_at=reply.moment, **record.model_dump(mode="json"))
        session.add(thesis)
    return thesis


def _check_thesis(thesis: ThesisRecord, ticker: str, settings: Settings) -> None:
    if thesis.ticker != ticker:
        raise ValueError(f"the forecast is about {thesis.ticker}, not {ticker}")
    if thesis.benchmark not in settings.benchmarks:
        raise ValueError(f"unknown benchmark {thesis.benchmark}")
    if thesis.stance == "no_view":
        return
    if thesis.probability < 0.5:
        raise ValueError("a view with a probability below 0.50 contradicts itself")
    shortest, longest = FUNDAMENTAL_DAYS
    if thesis.trade_type == "sentiment":
        shortest, longest = 1, settings.limits.sentiment_max_holding_days
    elif thesis.trade_type == "event":
        shortest = 1
    if not shortest <= thesis.horizon_days <= longest:
        raise ValueError(f"a {thesis.trade_type} forecast can't run for {thesis.horizon_days} trading days")


def _review(sessions, settings: Settings, client, thesis: Thesis, now: datetime, job: ResearchJob) -> Verdict:
    """The skeptic sees what the author saw, but neither the author's probability nor the counterargument."""
    with sessions() as session:
        run = session.get_one(AgentRun, thesis.run_id)
        inputs, ids = dict(run.inputs), list(run.input_evidence_ids)
        excerpts = report_excerpts(session, ids, [k["product"] for k in inputs["chain"]],
                                   settings.research.filing_chars)
        inputs.setdefault("latest_overview", latest_overview(session, thesis.created_at))  # for older forecasts
    inputs = {k: v for k, v in inputs.items() if k not in ("research_notes", "benchmarks", "horizon_ends")}
    inputs["thesis"] = {k: getattr(thesis, k) for k in (
        "ticker", "stance", "trade_type", "benchmark", "horizon_days", "summary", "catalysts", "invalidation")}
    inputs["thesis"]["made_on"] = thesis.created_at.astimezone(NEW_YORK).date().isoformat()
    inputs["thesis"]["horizon_ends_on"] = horizon_end(settings, thesis.created_at, thesis.horizon_days).isoformat()
    inputs["thesis"]["claims"] = [{"number": n, **c} for n, c in enumerate(thesis.claims, 1)]

    def check(verdict: VerdictRecord) -> None:
        if wrong := set(verdict.failed_claims) - set(range(1, len(thesis.claims) + 1)):
            raise ValueError(f"no such claims: {sorted(wrong)}")

    reply = run_agent(sessions, settings, client, "skeptic", VerdictRecord, inputs=inputs, evidence_ids=ids,
                      as_of=now, text_chars=settings.macro.write_up_chars, excerpts=excerpts, check=check)
    job.cost_usd += reply.cost_usd
    record, failed = reply.output, sorted(set(reply.output.failed_claims))
    reasons, verdict = list(record.reasons), record.verdict
    if len(failed) == len(thesis.claims) and verdict != "reject":
        verdict, reasons = "reject", [*reasons, "Rejected by code: none of the thesis claims held up."]
    with sessions.begin() as session:
        session.expire_on_commit = False
        row = Verdict(run_id=reply.run_id, thesis_id=thesis.id, verdict=verdict, reasons=reasons,
                      adjusted_probability=record.adjusted_probability, created_at=now,
                      failed_claims=[thesis.claims[n - 1]["statement"] for n in failed],
                      claims=[c.model_dump(mode="json") for c in record.claims])
        session.add(row)
    return row
