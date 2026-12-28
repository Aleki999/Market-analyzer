"""What each stock, coin or future did after breaking news or a post on X, worked out from daily prices every time and never stored.

Prices arrive once a day, so the start is the first opening or closing price after the news was known. That is the price
someone could have paid, not the better one from before it.
"""

import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .budget import NEW_YORK
from .calendar import OPENS
from .config import Settings
from .tables import Bar, BreakingEvent, Observation, XPost

MARKET = "SPY"
CLOSES = time(16)
AFTER = (1, 5, 20)  # trading days
ENOUGH = 20  # fewer cases than this say little
Prices = dict[date, tuple[float, float]]  # opening and closing price by day


@dataclass(frozen=True)
class Move:
    start: date
    at_open: bool           # started at that day's opening, otherwise at its close
    before: float | None    # how far the stock had moved by then since the last close before the news
    after: dict[int, tuple[float, float | None]]  # days: its own move and the market's, if that is a fair comparison


def prices(session: Session, tickers: Iterable[str], since: date, now: datetime) -> dict[str, Prices]:
    """Daily prices, restated for splits that have happened."""
    wanted, found = {*tickers, MARKET}, defaultdict(dict)
    for symbol, start, opened, closed in session.execute(select(Bar.symbol, Bar.start, Bar.open, Bar.close).where(
            Bar.symbol.in_(wanted), Bar.timeframe == "1Day", Bar.first_seen_at <= now,
            Bar.start >= datetime.combine(since, time(), NEW_YORK))):
        found[symbol][start.astimezone(NEW_YORK).date()] = (opened, closed)
    for symbol, day, ratio in session.execute(select(Observation.entity, Observation.period_end, Observation.value).where(
            Observation.series == "split", Observation.entity.in_(wanted), Observation.period_end <= now.astimezone(NEW_YORK).date())):
        rows = found.get(symbol)
        if rows and max(rows) >= day:
            found[symbol] = {d: (o / float(ratio), c / float(ratio)) if d < day else (o, c) for d, (o, c) in rows.items()}
    return dict(found)


def move(known: datetime, own: Prices, market: Prices) -> Move | None:
    """How the stock and the market moved after `known`, or None while there is no price after it. The market's days are the calendar."""
    local, days = known.astimezone(NEW_YORK), sorted(market)
    same_day = local.date() in market and local.time() < CLOSES
    start = local.date() if same_day else next((d for d in days if d > local.date()), None)
    if start is None or start not in own:
        return None
    at_open = not same_day or local.time() < OPENS
    price, usual = (own[start][0], market[start][0]) if at_open else (own[start][1], market[start][1])
    at, earlier = days.index(start), [d for d in days if d < start]
    if not price or not usual:
        return None
    # Bought at an opening, that day's close already ends the first day.
    ends = {n: at + n - (1 if at_open else 0) for n in AFTER}
    after = {n: (own[days[i]][1] / price - 1, market[days[i]][1] / usual - 1) for n, i in ends.items() if i < len(days) and days[i] in own}
    last = own.get(earlier[-1]) if earlier else None
    return Move(start, at_open, price / last[1] - 1 if last and last[1] else None, after)


def known_at(event: BreakingEvent) -> datetime:
    """When an alert could go out. News that was never confirmed counts from its first report."""
    return event.confirmed_at or event.made_at


def moves(session: Session, events: Sequence[BreakingEvent], now: datetime) -> dict[int, Move]:
    """By event id, for the events that have a price after them."""
    if not events:
        return {}
    since = min(known_at(e) for e in events).astimezone(NEW_YORK).date() - timedelta(days=10)
    found = prices(session, {e.ticker for e in events}, since, now)
    market = found.get(MARKET, {})
    return {e.id: m for e in events if (m := move(known_at(e), found.get(e.ticker, {}), market))}


def coin_move(known: datetime, closes: dict[date, float]) -> Move | None:
    """How a coin moved from its first daily close after `known`, over calendar days. A coin's day ends at midnight UTC."""
    start = known.astimezone(UTC).date()
    if not (price := closes.get(start)):
        return None
    last = closes.get(start - timedelta(days=1))
    after = {n: (closes[day] / price - 1, None) for n in AFTER if (day := start + timedelta(days=n)) in closes}
    return Move(start, False, price / last - 1 if last else None, after)


def post_moves(session: Session, posts: Sequence[XPost], now: datetime) -> dict[tuple[int, str, str], Move]:
    """By post, market and symbol. Options count by their stock and futures by a fund, because we have no prices of the contracts.

    Only stocks and options are compared with the market: an S&P 500 future would always come out at nothing.
    """
    if not posts:
        return {}
    since = min(p.seen_at for p in posts).astimezone(UTC).date() - timedelta(days=10)
    about = [(p, x) for p in posts for x in p.links if x["follows"]]
    found = prices(session, {x["follows"] for _, x in about if x["market"] != "crypto"}, since, now)
    coins: dict[str, dict[date, float]] = defaultdict(dict)
    for coin, day, value in session.execute(select(Observation.entity, Observation.period_end, Observation.value).where(
            Observation.series == "crypto_close", Observation.period_end >= since, Observation.first_seen_at <= now,
            Observation.entity.in_({x["follows"] for _, x in about if x["market"] == "crypto"})).order_by(Observation.id)):
        coins[coin][day] = float(value)
    result = {}
    for p, x in about:
        if x["market"] == "crypto":
            m = coin_move(p.seen_at, coins.get(x["follows"], {}))
        else:
            m = move(p.seen_at, found.get(x["follows"], {}), found.get(MARKET, {}))
            if m and x["market"] == "futures":
                m = replace(m, after={n: (own, None) for n, (own, _) in m.after.items()})
        if m:
            result[p.id, x["market"], x["symbol"]] = m
    return result


@dataclass(frozen=True)
class Score:
    days: int
    count: int
    right: float   # share in which the stock beat the market after good news, or lagged it after bad
    lead: float    # average lead over the market in the direction of the news, after costs. Without a market, its own move
    middle: float  # the median of the same
    enough: bool


def scores(events: Sequence[BreakingEvent], found: dict[int, Move], settings: Settings) -> list[Score]:
    """How well following the news would have done, for each number of days. News that could go either way is left out."""
    return score([(e.direction, m) for e in events if (m := found.get(e.id))], settings)


def score_posts(posts: Sequence[XPost], found: dict[tuple[int, str, str], Move], settings: Settings) -> list[Score]:
    """The same for posts. One account saying the same thing several times before the same price counts once."""
    calls = {}
    for p in posts:
        for x in p.links:
            if p.direction != "unclear" and (m := found.get((p.id, x["market"], x["symbol"]))):
                calls.setdefault((p.account, x["follows"], p.direction, m.start, m.at_open), (p.direction, m))
    return score(calls.values(), settings)


def score(calls: Iterable[tuple[str, Move]], settings: Settings) -> list[Score]:
    calls = list(calls)
    cost = 2 * settings.trading.slippage_pct / 100  # to buy and to sell
    result = []
    for n in AFTER:
        leads = [(m.after[n][0] - (m.after[n][1] or 0)) * (1 if direction == "bullish" else -1) for direction, m in calls
                 if direction != "unclear" and n in m.after]
        if leads:
            result.append(Score(n, len(leads), sum(x > 0 for x in leads) / len(leads), statistics.mean(leads) - cost,
                                statistics.median(leads) - cost, len(leads) >= ENOUGH))
    return result
