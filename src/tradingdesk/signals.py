"""Signals: how unusual today's attention, price and volume are for each topic and ticker.

Plain code, no model. Everything is read as it stood at `as_of`. When something can't be measured
the value is null and the detail says why, because a guess would look like a finding.
"""

import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import StatisticsError, correlation, mean, median, pstdev

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.orm import Session, sessionmaker

from .budget import NEW_YORK
from .collectors.gdelt import query_version
from .config import SignalConfig, Settings
from .tables import Bar, Evidence, Observation, Signal, Triage
from .triage import FOR_THE_APP, TOO_BROAD, waiting

DAY = timedelta(days=1)
CAPPED = ("x", "world_news")  # their reading limits fill up, so their counts can't show growth
MARKET, SECTORS = "SPY", "XL"  # sector funds are the benchmarks whose name starts with XL
RECENT_DAYS = 3
STALE_AFTER = timedelta(days=5)


class SignalError(RuntimeError):
    pass


@dataclass
class Mention:
    source: str
    kind: str
    author: str
    copy_key: str | None
    age: int  # whole days before as_of, so 0 is the past 24 hours
    topics: list[str]
    tickers: list[str]
    relevance: int
    action: bool


@dataclass
class Row:
    entity_type: str
    entity: str
    name: str
    source: str = ""
    value: float | None = None
    detail: dict = field(default_factory=dict)


def compute(sessions: sessionmaker[Session], settings: Settings, as_of: datetime) -> list[Row]:
    """Measure and store every signal. Refuses while evidence is untagged, as counts would be low."""
    with sessions.begin() as session:
        if left := len(waiting(session, settings, as_of)):
            raise SignalError(f"{left} items are not tagged yet: run `desk triage` first")
        mentions = _mentions(session, settings.signals, as_of)
        days = _measured_days(mentions)
        recent = [m for m in mentions if m.age < RECENT_DAYS]
        topics = sorted({*settings.topics, *(t for m in recent if m.relevance for t in m.topics)})
        tickers = sorted({*settings.watchlist, *(t for m in recent if m.relevance >= 2 for t in m.tickers)})
        prices = Prices(session, settings, as_of, [*tickers, *(t for m in mentions if m.age < 14 and m.relevance >= 2 for t in m.tickers)])

        rows: list[Row] = []
        for kind, names in (("topic", topics), ("ticker", tickers)):
            for name in names:
                about = [m for m in mentions if m.relevance and name in getattr(m, f"{kind}s")]
                measured = _attention(kind, name, about, days, settings.signals)
                if kind == "topic" and name in settings.topics:
                    measured += _gdelt(session, name, settings, as_of)
                rows += measured
                rising = max((r.value for r in measured if r.name == "mention_z" and r.value is not None),
                             default=None)
                if kind == "ticker":
                    rows += prices.rows(name)
                    rows += crowding(session, name, as_of)
                    linked = [name]
                else:
                    linked = _linked_tickers(about)
                rows.append(_lead_gap(kind, name, rising, linked, prices, settings.signals))
        if rows:
            values = [dict(as_of=as_of, **vars(r)) for r in rows]
            for i in range(0, len(values), 1000):
                session.execute(insert(Signal).values(values[i:i + 1000]).on_conflict_do_nothing())
    return rows


# --- attention


def _mentions(session: Session, config: SignalConfig, as_of: datetime) -> list[Mention]:
    rows = session.execute(
        select(Evidence.id, Evidence.source, Evidence.kind, Evidence.author, Evidence.first_seen_at,
               Triage.copy_key, Triage.topics, Triage.tickers, Triage.relevance,
               Triage.real_world_action, Triage.manipulation_risk)
        .join(Triage, Triage.evidence_id == Evidence.id)
        .where(Evidence.source.not_in(FOR_THE_APP), Triage.seen_at <= as_of, Evidence.first_seen_at <= as_of,
               Evidence.first_seen_at > as_of - (config.baseline_days + 1) * DAY)).all()
    accounts = defaultdict(set)
    for r in rows:
        if r.kind == "social":
            accounts[r.source, r.copy_key].add(r.author)
    found = []
    for r in rows:
        # The same words from several accounts is a campaign or a bot network: one voice, not many.
        copied = r.kind == "social" and len(accounts[r.source, r.copy_key]) >= config.copied_by
        found.append(Mention(
            source=r.source, kind=r.kind, copy_key=r.copy_key,
            author=f"copied:{r.copy_key}" if copied else r.author or f"item:{r.id}",
            age=(as_of - r.first_seen_at) // DAY,
            # Items tagged before a word was ruled out still carry it.
            topics=[t for t in r.topics if t not in TOO_BROAD], tickers=r.tickers,
            relevance=0 if r.manipulation_risk == "high" else r.relevance, action=r.real_world_action))
    return found


def _measured_days(mentions: Iterable[Mention]) -> dict[str, set[int]]:
    """For each source, the days with any tagged item. On other days a zero means no data, not no news."""
    days = defaultdict(set)
    for m in mentions:
        days[m.source].add(m.age)
    # The first day is only partly covered.
    return {source: ages - {max(ages)} if len(ages) > 1 else ages for source, ages in days.items()}


def _count(mentions: Iterable[Mention]) -> int:
    """Items, except on social platforms, where each account counts once a day."""
    mentions = list(mentions)
    social = {(m.source, m.author) for m in mentions if m.kind == "social"}
    return len(social) + sum(m.kind != "social" for m in mentions)


def _attention(kind: str, name: str, about: list[Mention], days: dict[str, set[int]],
               config: SignalConfig) -> list[Row]:
    rows = []
    for source in sorted({m.source for m in about}):
        if source in CAPPED:
            continue
        by_age = defaultdict(list)
        for m in about:
            if m.source == source:
                by_age[m.age].append(m)
        series = {age: (_count(by_age[age]), 1.0) for age in days[source]}
        rows += _growth(kind, name, source, series, config,
                        authors=len({m.author for m in by_age[0]}))
    recent = [m for m in about if m.age < RECENT_DAYS]
    outlets = {f"{m.source}: {m.author}" if m.kind == "news" else m.source for m in recent}
    rows.append(Row(kind, name, "source_spread", value=len(outlets), detail={
        "days": RECENT_DAYS, "outlets": sorted(outlets)[:30], "items": len(recent),
        "real_world_actions": sum(m.action for m in recent)}))
    return rows


def _growth(kind: str, name: str, source: str, series: dict[int, tuple[float, float]],
            config: SignalConfig, **detail) -> list[Row]:
    """Mention z-score and acceleration from {age in days: (count, total it is a share of)}."""
    z = Row(kind, name, "mention_z", source, detail=dict(detail))
    speed = Row(kind, name, "acceleration", source)
    if 0 not in series:
        z.detail["missing"] = speed.detail["missing"] = "no data for the latest day"
        return [z, speed]
    count, total = series[0]
    baseline = [series[age] for age in series if 1 <= age <= config.baseline_days]
    z.detail |= {"count": count, "baseline_days": len(baseline)}
    if len(baseline) < config.min_baseline_days:
        z.detail["missing"] = f"{config.min_baseline_days - len(baseline)} more days of data needed"
    else:
        expected = sum(c for c, _ in baseline) / sum(t for _, t in baseline) * total
        spread = pstdev(c / t for c, t in baseline) * total
        # Small counts vary by about their square root by chance alone, however quiet the past was.
        z.value = (count - expected) / max(spread, math.sqrt(expected), 1)
        z.detail["expected"] = round(expected, 2)

    def rate(length: int, needed: int) -> float | None:
        window = [series[age] for age in range(length) if age in series]
        return sum(c for c, _ in window) / sum(t for _, t in window) if len(window) >= needed else None

    short, long = rate(3, 2), rate(14, 7)
    if short is None or long is None:
        speed.detail["missing"] = "needs 2 of the past 3 days and 7 of the past 14"
    elif long == 0:
        speed.detail["missing"] = "no mentions in 14 days"
    else:
        speed.value = short / long
    return [z, speed]


def _gdelt(session: Session, topic: str, settings: Settings, as_of: datetime) -> list[Row]:
    """A topic's share of all news articles, since GDELT's daily total swings several-fold."""
    figures = defaultdict(dict)
    for series, day, value in session.execute(
            select(Observation.series, Observation.period_end, Observation.value).where(
                Observation.source == "gdelt", Observation.entity == topic,
                Observation.version == query_version(settings.topics[topic].gdelt),
                Observation.first_seen_at <= as_of)):
        figures[day][series] = float(value)
    complete = {d: f for d, f in figures.items() if f.get("all_articles") and "articles" in f}
    latest = max(complete, default=None)
    # A day's count settles 30 hours after the day began.
    if latest is None or as_of.date() - latest > timedelta(days=3):
        missing = {"missing": f"no recent data, latest is {latest}"}
        return [Row("topic", topic, name, "gdelt", detail=missing) for name in ("mention_z", "acceleration")]
    series = {(latest - d).days: (f["articles"], f["all_articles"]) for d, f in complete.items()}
    return _growth("topic", topic, "gdelt", series, settings.signals, day=str(latest))


# --- prices


def _linked_tickers(mentions: Iterable[Mention], limit: int = 10) -> list[str]:
    """The tickers most often named in relevant items about the same thing over the past two weeks."""
    named = Counter(t for m in mentions if m.age < 14 and m.relevance >= 2 and m.topics for t in m.tickers)
    return [t for t, _ in sorted(named.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


class Prices:
    def __init__(self, session: Session, settings: Settings, as_of: datetime, tickers: list[str]):
        self.as_of, self.session = as_of, session
        self.sectors = [b for b in settings.benchmarks if b.startswith(SECTORS)]
        self.series: dict[str, dict[date, tuple[float, float]]] = {}
        self._load({MARKET, *self.sectors, *tickers})
        self.calendar = sorted(self.series.get(MARKET, {}))
        self.old = not self.calendar or as_of.astimezone(NEW_YORK).date() - self.calendar[-1] > STALE_AFTER

    def _load(self, tickers: set[str]) -> None:
        """Closes and volumes, restated for splits that had happened and were known at the time."""
        for symbol, start, close, volume in self.session.execute(
                select(Bar.symbol, Bar.start, Bar.close, Bar.volume).where(
                    Bar.symbol.in_(tickers), Bar.timeframe == "1Day", Bar.first_seen_at <= self.as_of,
                    Bar.start > self.as_of - timedelta(days=130))):
            self.series.setdefault(symbol, {})[start.astimezone(NEW_YORK).date()] = (close, volume)
        for symbol, day, ratio in self.session.execute(
                select(Observation.entity, Observation.period_end, Observation.value).where(
                    Observation.series == "split", Observation.entity.in_(tickers),
                    Observation.first_seen_at <= self.as_of)):
            bars = self.series.get(symbol, {})
            if bars and day <= max(bars):
                for earlier in [d for d in bars if d < day]:
                    close, volume = bars[earlier]
                    bars[earlier] = close / float(ratio), volume * float(ratio)

    def close(self, symbol: str) -> float | None:
        """The close on the latest trading day, or null if it is old or the stock did not trade."""
        latest = None if self.old else self.series.get(symbol, {}).get(self.calendar[-1])
        return latest and latest[0]

    def dollar_volume(self, symbol: str) -> float | None:
        """The average of the past 20 trading days. A day without trades counts as zero."""
        if self.old or len(self.calendar) < 20 or symbol not in self.series:
            return None
        return mean(c * v for c, v in (self.series[symbol].get(d, (0, 0)) for d in self.calendar[-20:]))

    def days_since(self, moment: datetime) -> int | None:
        """Trading days from the last close before that moment to the latest one."""
        before = [d for d in self.calendar if d < moment.astimezone(NEW_YORK).date()]
        return len(self.calendar) - len(before) if before and not self.old else None

    def change(self, symbol: str, days: int) -> float | None:
        """Return over the past trading days, or null if the stock did not trade at either end."""
        bars = self.series.get(symbol, {})
        if self.old or len(self.calendar) <= days:
            return None
        end, start = bars.get(self.calendar[-1]), bars.get(self.calendar[-1 - days])
        return end[0] / start[0] - 1 if end and start and start[0] else None

    def against_market(self, symbol: str, days: int) -> float | None:
        own, market = self.change(symbol, days), self.change(MARKET, days)
        return None if own is None or market is None else own - market

    def _daily(self, symbol: str) -> dict[date, float]:
        bars, days = self.series.get(symbol, {}), self.calendar[-61:]
        return {b: bars[b][0] / bars[a][0] - 1 for a, b in zip(days, days[1:])
                if a in bars and b in bars and bars[a][0]}

    def usual_move(self, symbol: str, days: int) -> float | None:
        """One standard deviation of the return over that many days, relative to the market."""
        own, market = self._daily(symbol), self._daily(MARKET)
        moves = [own[d] - market[d] for d in own if d in market]
        return pstdev(moves[:-days]) * math.sqrt(days) if len(moves) >= 20 + days else None

    def sector(self, symbol: str) -> str | None:
        """The sector fund that has moved most like this stock, as no free source gives its sector."""
        own, best = self._daily(symbol), (0.0, "")
        for fund in self.sectors:
            other = self._daily(fund)
            shared = [d for d in own if d in other]
            if fund == symbol or len(shared) < 40:
                continue
            try:
                best = max(best, (correlation([own[d] for d in shared], [other[d] for d in shared]), fund))
            except StatisticsError:  # one of them never moved
                continue
        return best[1] or None

    def rows(self, symbol: str) -> list[Row]:
        names = {1: "return_1d", 5: "return_5d", 20: "return_20d"}
        if self.old or self.calendar[-1] not in self.series.get(symbol, {}):
            why = {"missing": "no recent market prices" if self.old else "no price on the latest trading day"}
            return [Row("ticker", symbol, n, detail=dict(why)) for n in (*names.values(), "volume_ratio")]
        rows, fund, day = [], self.sector(symbol), str(self.calendar[-1])
        for days, name in names.items():
            change, other = self.change(symbol, days), self.change(fund, days) if fund else None
            row = Row("ticker", symbol, name, value=change, detail={
                "day": day, "vs_market": self.against_market(symbol, days), "sector_fund": fund,
                "vs_sector": None if change is None or other is None else change - other})
            if change is None:
                row.detail["missing"] = f"no price {days} trading days ago"
            rows.append(row)
        if any(abs(move) > 0.45 for move in list(self._daily(symbol).values())[-20:]):
            for row in rows:
                row.detail["check"] = "a daily move above 45%: real, or a split that was not reported"
        volume = Row("ticker", symbol, "volume_ratio", value=self._volume_ratio(symbol), detail={
            # Around holidays the whole market trades less, so compare the two.
            "day": day, "market_ratio": self._volume_ratio(MARKET)})
        if volume.value is None:
            volume.detail["missing"] = "needs 20 earlier trading days"
        return [*rows, volume]

    def _volume_ratio(self, symbol: str) -> float | None:
        bars = self.series[symbol]
        past = [bars[d][1] for d in self.calendar[-21:-1] if d in bars]
        return bars[self.calendar[-1]][1] / mean(past) if len(past) == 20 and mean(past) else None


def share_counts(session: Session, as_of: datetime, symbols: Iterable[str] | None = None) -> dict[str, tuple[float, date, str]]:
    """The latest count of each stock, its date and source. Massive's comes first, because the SEC's lags by up
    to a quarter and leaves out some share classes and foreign companies."""
    counts = {}
    for series, source in (("EntityCommonStockSharesOutstanding:shares", "SEC"), ("shares_outstanding", "Massive")):
        query = select(Observation.entity, Observation.value, Observation.period_end).ext(distinct_on(Observation.entity)).where(
            Observation.series == series, Observation.first_seen_at <= as_of)
        if symbols is not None:
            query = query.where(Observation.entity.in_(symbols))
        counts |= {r.entity: (float(r.value), r.period_end, source) for r in session.execute(
            query.order_by(Observation.entity, Observation.period_end.desc(), Observation.first_seen_at.desc())) if r.value > 0}
    return counts


def shares_outstanding(session: Session, symbol: str, as_of: datetime) -> tuple[float, date, str] | None:
    return share_counts(session, as_of, [symbol]).get(symbol)


def crowding(session: Session, symbol: str, as_of: datetime) -> list[Row]:
    """Short interest, which is reported twice a month and is about two weeks old when published."""
    def latest(series: str, limit: int = 1) -> list[tuple[date, float]]:
        return [(d, float(v)) for d, v in session.execute(
            select(Observation.period_end, Observation.value).where(
                Observation.series == series, Observation.entity == symbol, Observation.first_seen_at <= as_of)
            .order_by(Observation.period_end.desc(), Observation.first_seen_at.desc()).limit(limit))]

    short, cover = latest("short_shares", 2), latest("days_to_cover")
    shares = shares_outstanding(session, symbol, as_of)
    row = Row("ticker", symbol, "days_to_cover")
    percent = Row("ticker", symbol, "short_pct_of_shares")
    if not short or as_of.date() - short[0][0] > timedelta(days=45):
        row.detail["missing"] = percent.detail["missing"] = "no recent short interest"
        return [row, percent]
    report = {"settled": str(short[0][0]), "short_shares": short[0][1]}
    row.detail, percent.detail = dict(report), dict(report)
    if len(short) == 2 and short[1][1]:
        row.detail["change_since_last_report"] = short[0][1] / short[1][1] - 1
    if cover and cover[0][0] == short[0][0]:
        row.value = cover[0][1]
    else:
        row.detail["missing"] = "not in the report"
    # The float is smaller than all shares, so the usual "percent of float" would be higher than this.
    if shares:
        percent.value = 100 * short[0][1] / shares[0]
        percent.detail["shares_as_of"] = str(shares[1])
    else:
        percent.detail["missing"] = "shares outstanding not collected"
    return [row, percent]


def _lead_gap(kind: str, name: str, rising: float | None, linked: list[str], prices: Prices,
              config: SignalConfig) -> Row:
    """The mention score where attention is rising but the linked stocks have not moved, otherwise 0."""
    row = Row(kind, name, "lead_gap", detail={"tickers": linked})
    if rising is None:
        row.detail["missing"] = "no mention score"
        return row
    moves = [abs(move) / usual for t in linked
             if (move := prices.against_market(t, 5)) is not None and (usual := prices.usual_move(t, 5))]
    if rising < config.rising_z:
        row.value = 0.0
    elif not moves:
        row.detail["missing"] = "no linked stock with prices"
    else:
        # A move counts as flat while it is smaller than the stock's usual five-day move.
        row.detail["median_move_vs_usual"] = round(median(moves), 2)
        row.value = rising if median(moves) < 1 else 0.0
    return row
