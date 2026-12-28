"""The home page's daily brief: the mood of the news, stocks to watch, and industries that are talked about.

It counts what triage said about each item. That is the sentiment of the news, not a forecast: the system's own
views are its forecasts, and the two can disagree. Social posts are left out, since promoters would tilt them.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace as Item

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from tradingdesk import regions
from tradingdesk.budget import NEW_YORK
from tradingdesk.tables import Evidence, Signal, Triage

from . import queries as q

RECENT = timedelta(days=3)  # so that a Monday still has Friday's news
WEEK = timedelta(days=7)
FEWEST = 3  # items, for a statement about an industry
FEWEST_DAYS = 4  # with marked items in the week before, to compare with it
BIG_MOVE = .05
UNUSUAL = 2  # standard deviations above a topic's usual number of mentions


def stories(session: Session, now: datetime, since: datetime) -> list[Item]:
    """Tagged news that matters, newest first: no near-copies, no promotion, nothing routine."""
    rows = session.execute(select(
        Evidence.id, Evidence.title, Evidence.url, Evidence.source, Evidence.author, Evidence.kind, Evidence.first_seen_at,
        Evidence.published_at, Triage.tickers, Triage.relevance, Triage.real_world_action, Triage.sentiment, Triage.industry)
        .join(Triage, Triage.evidence_id == Evidence.id).where(
        Evidence.kind.in_(q.KINDS), Evidence.duplicate_of.is_(None), Evidence.withdrawn_at.is_(None), Evidence.first_seen_at <= now,
        Evidence.first_seen_at > since, Triage.seen_at <= now, Triage.relevance >= 2, Triage.manipulation_risk != "high",
        or_(Evidence.published_at.is_(None), Evidence.published_at > since))  # a new source brings old stories
        .order_by(Evidence.first_seen_at.desc(), Evidence.id.desc())).all()
    return [Item(id=r.id, title=r.title, url=q.web_link(r.url), outlet=q.outlet(r), at=r.published_at or r.first_seen_at, seen=r.first_seen_at,
                 tickers=r.tickers, important=r.relevance == 3, action=r.real_world_action, sentiment=r.sentiment,
                 industry=r.industry) for r in rows]


def of_region(items: Iterable[Item], market: str) -> list[Item]:
    """The stories about one market. Each names only its companies of that market, and one that names many is about none of them."""
    return [Item(**vars(i) | {"tickers": [t for t in i.tickers if regions.belongs(t, market)] if len(i.tickers) <= 3 else []})
            for i in items if regions.about(market, i.title, i.tickers)]


def mood(items: Sequence[Item]) -> Item:
    """How the marked items lean, from -100 (all bearish) to 100 (all bullish)."""
    counts = Counter(i.sentiment for i in items)
    up, down, marked = counts["bullish"], counts["bearish"], sum(n for s, n in counts.items() if s)
    score = round(100 * (up - down) / marked) if marked >= FEWEST else None
    word = None if score is None else "bullish" if score >= 15 else "bearish" if score <= -15 else "balanced"
    return Item(up=up, down=down, other=marked - up - down, marked=marked, unmarked=counts[None], score=score, word=word)


def top_news(items: Sequence[Item], sentiment: str | None = None, count: int = 7) -> list[Item]:
    """The most important first, with at most two about any company."""
    seen, found = Counter(), []
    for i in sorted((i for i in items if sentiment in (None, i.sentiment)),
                    key=lambda i: (not i.important, not i.action, i.sentiment in (None, "neutral"))):  # keeps newest first within each
        if len(found) < count and all(seen[t] < 2 for t in i.tickers):
            seen.update(i.tickers)
            found.append(i)
    return found


def industries(items: Sequence[Item], now: datetime) -> list[Item]:
    """Which industries the past week's news is about, how it leans, and whether they get a larger share of it than the week before.

    Shares and not counts, because some sources are only read up to a limit.
    """
    marked = [i for i in items if i.industry]
    week, before = [i for i in marked if i.seen > now - WEEK], [i for i in marked if now - 2 * WEEK < i.seen <= now - WEEK]
    comparable = len({(now - i.seen).days for i in before}) >= FEWEST_DAYS
    found = []
    for name in q.INDUSTRIES:
        about = [i for i in week if i.industry == name]
        if len(about) >= FEWEST:
            share, earlier = len(about) / len(week), sum(i.industry == name for i in before) / len(before) if comparable else None
            found.append(Item(key=name, fund=q.INDUSTRIES[name], name=q.SECTORS[q.INDUSTRIES[name]], count=len(about), share=share, mood=mood(about),
                              change=None if earlier is None else share - earlier))
    return sorted(found, key=lambda i: (-(i.change or 0), -i.count) if comparable else (0, -i.count))


def rising_topics(session: Session, now: datetime, count: int = 8) -> list[Item]:
    """Topics with clearly more mentions than usual in the latest measurement, if it is recent."""
    at = session.scalar(select(func.max(Signal.as_of)).where(Signal.as_of <= now))
    if at is None or now - at > timedelta(days=4):
        return []
    rows = session.scalars(select(Signal).where(Signal.as_of == at, Signal.entity_type == "topic", Signal.name == "mention_z",
                                                Signal.source != "gdelt", Signal.value >= UNUSUAL).order_by(Signal.value.desc()))
    found = {}
    for r in rows:
        if r.detail.get("count") and "expected" in r.detail:
            found.setdefault(r.entity, Item(topic=r.entity, name=r.entity.replace("_", " ").capitalize(), count=round(r.detail["count"]),
                                            usual=r.detail["expected"], source=r.source))
    return list(found.values())[:count]


def to_watch(session: Session, items: Iterable[Item], now: datetime, *, forecasts: Sequence[Item], watching: Sequence[Item],
             held: Iterable[str], movers: Iterable[Item], count: int = 6) -> list[Item]:
    """Stocks with a reason to look at them today. Code adds up the reasons, and each is shown."""
    points, reasons, views = Counter(), defaultdict(list), {}

    def add(ticker: str, worth: int, text: str, href: str | None = None, tone: str | None = None) -> None:
        points[ticker] += worth
        reasons[ticker].append(Item(text=text, href=href, tone=tone))

    today = now.astimezone(NEW_YORK).date()
    for w in watching:
        for a in w.alerts:
            if a.hit and (today - a.hit.day).days <= RECENT.days:
                add(w.ticker, 3, f"Your price alert was reached on {q.day_text(a.hit.day)}", f"/company/{w.ticker}")
    for f in forecasts:
        rejected = f.review and f.review.verdict == "reject"
        if f.ticker not in views and f.stance != "no_view" and not rejected and f.days < f.horizon_days:
            views[f.ticker] = f.stance
            odds = round(100 * (f.review.adjusted_probability if f.review else f.probability))
            add(f.ticker, 3 if f.review and f.review.verdict == "pass" else 2,
                f"Forecast to {'beat' if f.stance == 'bullish' else 'lag'} {f.versus}, {odds}% likely", f"/forecasts/{f.id}", f.stance)
    named = defaultdict(list)
    for i in items:
        for t in i.tickers[:3]:  # an item that names more is about none of them
            if len(i.tickers) <= 3:
                named[t].append(i)
    for ticker, about in named.items():
        best = top_news(about, count=1)[0]
        add(ticker, 2 if best.important else 1, best.title, best.url, best.sentiment)
    for m in movers:
        if m.ticker in points and abs(m.day) >= BIG_MOVE:
            add(m.ticker, 1, f"{'Rose' if m.day > 0 else 'Fell'} {abs(100 * m.day):.1f}% on its last trading day")
    for ticker in held:
        if ticker in points:
            points[ticker] += 1
    chosen = sorted(points, key=lambda t: (-points[t], t))[:count]
    prices, names = q.history(session, chosen, today - timedelta(days=30), now), q.names(session, chosen)
    return [Item(ticker=t, name=names[t], price=prices[t][-1][1] if t in prices else None, day=q.change(prices.get(t), 1), held=t in held,
                 reasons=reasons[t][:3]) for t in chosen]


