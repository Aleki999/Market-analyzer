"""The chain mapper: from a theme to the companies it affects, then a ranking by plain code."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, BudgetExceeded, Client
from .companies import TickerCheck, company_key, known_ties, save_relations, states
from .config import Settings
from .records import ChainLink as LinkRecord
from .records import ChainReport
from .signals import Prices, crowding, shares_outstanding
from .stages import Written, research_and_write
from .tables import (
    Candidate, ChainLink, Evidence, Observation, Theme, ThemeChain, ThemeUpdate, Thesis, Triage,
)
from .triage import FOR_THE_APP

MAX_LINKS = 30
NO_EXPOSURE = 0.1        # the weight of a company that does not sell the product
UNKNOWN_EXPOSURE = 0.4   # and of one whose exposure no source gives, which is not the same as none
FULL_EXPOSURE_PCT = 50   # the exposure from which the weight is 1
ODD_TURNOVER = 0.15      # a larger share of the company traded each day suggests a wrong share count

# Which themes to trace first. An early one is worth more than one that prices already show.
STAGE_ORDER = ("emerging", "building", "crowded", "fading")


class ChainError(RuntimeError):
    pass


@dataclass
class ChainResult:
    theme_id: int
    theme: str
    links: list[LinkRecord]
    unsupported: list[str]  # links left out because they, or a link before them, had no valid quote
    rejected_tickers: list[str]
    ties: int
    pages: int
    dropped_claims: list[dict]
    cost_usd: Decimal


@dataclass
class ChainJob:
    done: list[ChainResult] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)  # themes left for another day
    failed: list[str] = field(default_factory=list)  # tried again on the next run
    stopped_by: str | None = None


def live_themes(session: Session, now: datetime) -> list[ThemeUpdate]:
    """The themes in the latest overview, most important first."""
    latest = session.scalar(select(func.max(ThemeUpdate.as_of)).where(ThemeUpdate.as_of <= now))
    return list(session.scalars(select(ThemeUpdate).where(ThemeUpdate.as_of == latest)
                                .order_by(ThemeUpdate.rank)))


def last_chain(session: Session, theme_id: int, now: datetime) -> ThemeChain | None:
    return session.scalars(select(ThemeChain).where(
        ThemeChain.theme_id == theme_id, ThemeChain.as_of <= now)
        .order_by(ThemeChain.as_of.desc(), ThemeChain.id.desc()).limit(1)).first()


def map_chains(sessions: sessionmaker[Session], settings: Settings, client: Client, *,
               as_of: datetime | None = None) -> ChainJob:
    """Trace the themes that are new or have changed stage, the earliest stage first. With as_of, replay without web search."""
    live, now = as_of is None, as_of or datetime.now(UTC)
    with sessions() as session:
        themes = live_themes(session, now)
        if not themes:
            raise ChainError("no themes yet: run `desk macro` first")
        if now - themes[0].as_of > timedelta(days=4):
            raise ChainError(f"the latest themes are from {themes[0].as_of:%Y-%m-%d}: run `desk macro` first")
        if newer := session.scalar(select(func.max(ThemeChain.as_of)).where(ThemeChain.as_of > now)):
            raise ChainError(f"chains were already written for {newer:%Y-%m-%d %H:%M}Z, which is later. "
                             "Replay in a separate database")
        name_tickers(sessions, settings)
        due = [t for t in themes if (chain := last_chain(session, t.theme_id, now)) is None
               or chain.stage != t.stage]
        due.sort(key=lambda t: (STAGE_ORDER.index(t.stage), t.rank))
        session.expunge_all()
    limit = settings.chains.themes_per_day
    job = ChainJob(waiting=[t.name for t in due[limit:]])
    for i, theme in enumerate(due[:limit]):
        try:
            job.done.append(_map_theme(sessions, settings, client, theme, now, live))
        except BudgetExceeded as e:
            job.stopped_by, job.waiting = str(e), [t.name for t in due[i:]]
            break
        except BadReply as e:  # one theme that Claude can't handle must not block the rest
            job.failed.append(f"{theme.name}: {e}")
    return job


def name_tickers(sessions: sessionmaker[Session], settings: Settings) -> None:
    """Give stored links the ticker that the agent left out, now that the company is listed or its
    everyday name is in the settings."""
    with sessions.begin() as session:
        check = TickerCheck(session, settings.known_as)
        for link in session.scalars(select(ChainLink).where(ChainLink.ticker.is_(None))):
            link.ticker = check.find(link.company)


def _map_theme(sessions, settings, client, theme: ThemeUpdate, now: datetime, live: bool) -> ChainResult:
    with sessions() as session:
        ids = related_evidence(session, settings, theme, now)
        previous = last_chain(session, theme.theme_id, now)
        old = session.scalars(select(ChainLink).where(ChainLink.run_id == previous.run_id)).all() if previous else []
        named = session.scalars(select(func.unnest(Triage.tickers)).where(
            Triage.evidence_id.in_(ids), Triage.seen_at <= now)).all()
        inputs = {
            "theme": {k: getattr(theme, k) for k in (
                "name", "summary", "stage", "direction", "gains", "loses", "expected_signs", "disproof",
                "horizon_days")},
            "previous_links": [{"hop": o.hop, "company": o.company, "ticker": o.ticker, "product": o.product,
                                "mechanism": o.mechanism} for o in old],
            "company_map": known_ties(session, {*named, *(o.ticker for o in old if o.ticker)},
                                      [o.company for o in old], now, settings.chains.max_map_rows)}
    reply = trace(sessions, settings, client, inputs, ids, now, live)
    links, unsupported = supported(reply.output.links)
    with sessions.begin() as session:
        check = TickerCheck(session, settings.known_as)
        session.add(ThemeChain(theme_id=theme.theme_id, run_id=reply.run_id, as_of=reply.moment, stage=theme.stage))
        rows: dict[str, ChainLink] = {}
        for link in links:
            link.ticker = check(link.ticker, link.company) or check.find(link.company)
            row = ChainLink(
                run_id=reply.run_id, theme_id=theme.theme_id, created_at=reply.moment,
                parent_link_id=rows[link.parent_key].id if link.parent_key else None,
                **link.model_dump(mode="json", exclude={"key", "parent_key"}))
            session.add(row)
            session.flush()
            rows[link.key] = row
        ties = save_relations(session, reply.output.relations, check, reply.run_id, reply.moment)
    return ChainResult(theme.theme_id, theme.name, links, unsupported, check.rejected, ties, reply.pages,
                       reply.dropped_claims, reply.cost_usd)


def related_evidence(session: Session, settings: Settings, theme: ThemeUpdate, now: datetime) -> list[int]:
    """What the theme rests on, then recent relevant items on the same topics."""
    earlier = session.scalars(select(ThemeUpdate.claims).where(
        ThemeUpdate.theme_id == theme.theme_id, ThemeUpdate.as_of <= now).order_by(ThemeUpdate.as_of.desc()))
    cited = list(dict.fromkeys(c["evidence_id"] for claims in earlier for c in claims))
    topics = set(session.scalars(select(func.unnest(Triage.topics)).where(
        Triage.evidence_id.in_(cited), Triage.seen_at <= now)))
    others = session.scalars(
        select(Evidence.id).join(Triage, Triage.evidence_id == Evidence.id).where(
            Triage.topics.overlap(sorted(topics)), Triage.relevance >= 2, Triage.manipulation_risk != "high",
            Triage.seen_at <= now, Evidence.kind != "social", Evidence.source.not_in(FOR_THE_APP), Evidence.duplicate_of.is_(None),
            Evidence.first_seen_at <= now, Evidence.first_seen_at > now - timedelta(days=30))
        .order_by(Triage.relevance.desc(), Evidence.first_seen_at.desc())
        .limit(settings.chains.max_evidence)) if topics else ()
    return list(dict.fromkeys([*cited, *others]))[:settings.chains.max_evidence]


def trace(sessions, settings: Settings, client, inputs: dict, evidence_ids: list[int], now: datetime,
          live: bool) -> Written[ChainReport]:
    return research_and_write(
        sessions, settings, client, researcher="chain_research", writer="chain_links",
        output_model=ChainReport, inputs=inputs, evidence_ids=evidence_ids, now=now, live=live,
        research_chars=settings.macro.research_chars, write_up_chars=settings.macro.write_up_chars,
        check=_check)


def _check(report: ChainReport) -> None:
    hops: dict[str, int] = {}
    for link in report.links:
        if link.key in hops:
            raise ValueError(f"two links have the key {link.key!r}")
        if link.parent_key is None and link.hop != 1:
            raise ValueError(f"link {link.key!r} at hop {link.hop} has no parent")
        if link.parent_key is not None and hops.get(link.parent_key) != link.hop - 1:
            raise ValueError(f"the parent of link {link.key!r} is missing or not one hop before it")
        hops[link.key] = link.hop
    if len(hops) > MAX_LINKS:
        raise ValueError(f"more than {MAX_LINKS} links")


def supported(links: Sequence[LinkRecord]) -> tuple[list[LinkRecord], list[str]]:
    """Drop links without a valid quote and everything that follows from them."""
    kept: dict[str, LinkRecord] = {}
    dropped = []
    for link in links:
        if link.claims and (link.parent_key is None or link.parent_key in kept):
            if link.revenue_exposure_pct is not None and not states(
                    link.revenue_exposure_pct, [c.quote for c in link.claims]):
                link.revenue_exposure_pct = None
            kept[link.key] = link
        else:
            dropped.append(f"{link.company}: {link.product}" + (" (follows an unsupported link)" if link.claims else ""))
    return list(kept.values()), dropped


# --- ranking, in plain code


def rank_candidates(sessions: sessionmaker[Session], settings: Settings, as_of: datetime) -> list[Candidate]:
    """Measure every listed company that the current themes lead to, and select the best few.

    score = confidence along the chain x exposure x room left x liquidity, each from 0 to 1.
    Those with a recent forecast are not selected again. `_pick` says how the places are shared out.
    """
    with sessions.begin() as session:
        session.expire_on_commit = False
        found: dict[str, list[tuple[ChainLink, float]]] = {}
        for theme in live_themes(session, as_of):
            if chain := last_chain(session, theme.theme_id, as_of):
                links = {k.id: k for k in session.scalars(select(ChainLink).where(ChainLink.run_id == chain.run_id))}
                for link in links.values():
                    if link.ticker:
                        found.setdefault(link.ticker, []).append((link, _path_confidence(link, links)))
        first_seen = dict(session.execute(select(Theme.id, Theme.first_seen_at)).all())
        prices = Prices(session, settings, as_of, list(found))
        candidates = []
        for ticker, options in found.items():
            measured = measure(session, ticker, prices, settings, as_of)
            best = [_candidate(link, sure, first_seen[link.theme_id], measured, prices, settings, as_of)
                    for link, sure in options]
            candidates.append(max(best, key=lambda c: -1 if c.score is None else c.score))
        candidates.sort(key=lambda c: (-(c.score if c.score is not None else -1), c.ticker))
        recent = {t.ticker: t for t in session.scalars(select(Thesis).where(
            Thesis.created_at <= as_of,
            Thesis.created_at > as_of - timedelta(days=settings.research.refresh_days)).order_by(Thesis.id))}
        free = []
        for rank, c in enumerate((c for c in candidates if c.score is not None), 1):
            c.rank = rank
            if c.ticker in recent:
                c.detail["forecast_made"] = recent[c.ticker].created_at.isoformat()
            elif c.score > 0:
                free.append(c)
        for c in _pick(free, Counter((t.theme_id, t.stance) for t in recent.values()), settings):
            c.selected = True
        session.add_all(candidates)
    return candidates


def _pick(ranked: Sequence[Candidate], views: Counter, settings: Settings) -> list[Candidate]:
    """Share out the day's research. Nothing can be sold short, so most places go to companies that
    should gain, and unused ones stay empty. Each step away from the theme lowers the score, so the
    best gainers two or more steps out, which fewer people have noticed, get places of their own.

    Companies on one side of a theme mostly win or lose together, so only a few of each are picked.
    `views` counts those with a recent forecast, by theme and side. "No view" is no bet, so it takes no place.
    """
    rules, picked = settings.chains, []

    def take(options: list[Candidate], places: int) -> None:
        for c in options:
            if places <= 0:
                return
            if c not in picked and views[c.theme_id, c.direction] < rules.candidates_per_theme:
                picked.append(c)
                views[c.theme_id, c.direction] += 1
                places -= 1

    gainers = [c for c in ranked if c.direction == "bullish"]
    room = max(1, rules.candidates_per_day - rules.bearish_per_day)
    take([c for c in gainers if c.detail["hop"] >= 2], min(room, rules.indirect_per_day))
    take(gainers, room - len(picked))
    take([c for c in ranked if c.direction == "bearish"], min(rules.bearish_per_day, rules.candidates_per_day - len(picked)))
    return picked


def _path_confidence(link: ChainLink, links: dict[int, ChainLink]) -> float:
    sure = link.confidence
    while link.parent_link_id:
        link = links[link.parent_link_id]
        sure *= link.confidence
    return sure


def measure(session: Session, ticker: str, prices: Prices, settings: Settings, as_of: datetime) -> dict:
    close, limits = prices.close(ticker), settings.limits
    count, counted, source = shares_outstanding(session, ticker, as_of) or (None, None, None)
    split = 1.0
    if count:  # restate the count for splits since its date
        for ratio in session.scalars(select(Observation.value).where(
                Observation.series == "split", Observation.entity == ticker, Observation.first_seen_at <= as_of,
                Observation.period_end > counted, Observation.period_end <= as_of.date())):
            split *= float(ratio)
    value = close * count * split if close is not None and count else None
    traded = prices.dollar_volume(ticker)
    risky = [why for why, applies in (
        (f"price under ${limits.small_risky_price_below_usd:g}",
         close is not None and close < limits.small_risky_price_below_usd),
        ("small market value", value is not None and value < limits.small_risky_market_value_below_usd),
        ("market value unknown", value is None)) if applies]
    odd = value and traded and traded / value > ODD_TURNOVER
    return {"close": close, "market_value": value, "dollar_volume": traded, "small_risky_because": risky,
            **({"shares_from": f"{source}, {counted}"} if count else {}),
            **({"check": f"{traded / value:.0%} of the company trades each day: a frenzy, or an old share count"}
               if odd else {}),
            "short_interest": {r.name: {"value": r.value, **r.detail} for r in crowding(session, ticker, as_of)}}


def _candidate(link: ChainLink, sure: float, first_seen: datetime, measured: dict, prices: Prices,
               settings: Settings, as_of: datetime) -> Candidate:
    risky, limits = bool(measured["small_risky_because"]), settings.limits
    days = prices.days_since(first_seen)
    detail = measured | {"company": link.company, "hop": link.hop, "confidence": round(sure, 4),
                         "exposure_pct": link.revenue_exposure_pct, "theme_first_seen": first_seen.isoformat()}
    if days is not None:
        detail |= {"since_theme": prices.change(link.ticker, days),
                   "since_theme_vs_market": prices.against_market(link.ticker, days)}
    row = Candidate(as_of=as_of, ticker=link.ticker, theme_id=link.theme_id, link_id=link.id,
                    direction=link.direction, small_risky=risky, selected=False, detail=detail)
    move, usual = prices.against_market(link.ticker, 5), prices.usual_move(link.ticker, 5)
    if measured["close"] is None or measured["dollar_volume"] is None:
        detail["missing"] = "no recent prices"
    elif move is None or not usual:
        detail["missing"] = "too little price history to judge whether it has moved"
    else:
        # Only a move in the expected direction uses up the idea.
        moved = max(0.0, move if link.direction == "bullish" else -move) / usual
        exposure = UNKNOWN_EXPOSURE if link.revenue_exposure_pct is None else (
            NO_EXPOSURE + (1 - NO_EXPOSURE) * min(1, link.revenue_exposure_pct / FULL_EXPOSURE_PCT))
        # 1 if the largest allowed position is within the allowed share of a day's trading.
        largest = settings.account.paper_equity_usd * (
            limits.small_risky_max_position_pct if risky else limits.max_position_pct) / 100
        tradable = measured["dollar_volume"] * limits.max_order_pct_of_daily_dollar_volume / 100
        parts = {"exposure": exposure, "room": 1 / (1 + moved), "liquidity": min(1.0, tradable / largest)}
        detail |= {"moved_5d_vs_usual": round(moved, 2), "weights": {k: round(v, 3) for k, v in parts.items()}}
        row.score = sure * parts["exposure"] * parts["room"] * parts["liquidity"]
    return row


# --- checking the mapper against chains that a person knows


@dataclass
class ChainCheck:
    theme: str
    found: list[str]
    missed: list[str]
    unsupported: list[str]
    others: list[str]
    cost_usd: Decimal


def check_chain(sessions: sessionmaker[Session], settings: Settings, client: Client,
                theme: str, expected: Sequence[str]) -> ChainCheck:
    """Trace a theme that the owner knows well and compare. The expected companies are never shown to
    the agent, and nothing is added to the themes, the chains or the map."""
    reply = trace(sessions, settings, client, {"theme": {"name": theme}, "previous_links": [], "company_map": []},
                  [], datetime.now(UTC), live=True)
    links, unsupported = supported(reply.output.links)

    def same(link: LinkRecord, wanted: str) -> bool:
        return (link.ticker or "").upper() == wanted.upper() or company_key(link.company) == company_key(wanted)

    found = [w for w in expected if any(same(k, w) for k in links)]
    return ChainCheck(theme, found, [w for w in expected if w not in found], unsupported,
                      list(dict.fromkeys(k.company for k in links if not any(same(k, w) for w in expected))),
                      reply.cost_usd)
