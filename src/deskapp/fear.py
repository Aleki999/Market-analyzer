"""How nervous the stock market is: expected and actual swings, and a fear score from 0 to 100.

The score is our own, in the spirit of the well-known fear and greed indexes, and equal parts of four
things that can be read from data we may use. It describes the past year, not the future, so it is
shown to the owner and never fed to an agent. Plain functions without a database.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import date, timedelta
from math import log, sqrt
from statistics import fmean, stdev
from types import SimpleNamespace as Item

Series = Sequence[tuple[date, float]]  # oldest first
YEAR, FEWEST_DAYS = 252, 120  # trading days to compare with, at most and at least
STALE = timedelta(days=7)
NEEDED = 3  # parts, for a score
FEWEST_STOCKS = 10  # to say how many take part
WORDS = ((25, "Extreme fear"), (45, "Fear"), (55, "Neutral"), (75, "Greed"), (101, "Extreme greed"))


def word(score: float) -> str:
    return next(name for end, name in WORDS if score < end)


def until(rows: Series, day: date) -> Series:
    """The rows up to a day, or none if the last of them is too old to speak for it."""
    rows = rows[:bisect_right(rows, day, key=lambda r: r[0])]
    return rows if rows and day - rows[-1][0] <= STALE else []


def rank(values: Sequence[float]) -> float | None:
    """Where the last value stands among the past year's, from 0 (the lowest) to 100 (the highest)."""
    past = sorted(values[-YEAR - 1:-1])
    if len(past) < FEWEST_DAYS:
        return None
    return 50 * (bisect_left(past, values[-1]) + bisect_right(past, values[-1])) / len(past)


def above_average(values: Sequence[float], days: int) -> list[float]:
    """How far each value is above the average of the `days` up to it, as a share."""
    return [values[i] / fmean(values[i - days + 1:i + 1]) - 1 for i in range(days - 1, len(values))]


def swings(rows: Series, days: int = 20) -> float | None:
    """How much the market has really moved, as a yearly rate in percent, which is how the VIX is stated."""
    closes = [v for _, v in rows[-days - 1:]]
    if len(closes) <= days:
        return None
    return 100 * sqrt(YEAR) * stdev(log(b / a) for a, b in zip(closes, closes[1:]))


def parts(day: date, vix: Series, market: Series, spread: Series, industries: Sequence[Series]) -> list[Item]:
    """The four parts of the score on a day. A part that can't be measured has no score, only a reason."""
    vix, market, spread = until(vix, day), until(market, day), until(spread, day)
    shown = []

    def add(name: str, score: float | None, text: str) -> None:
        shown.append(Item(name=name, score=score, text=text if score is not None else "Not enough recent data"))

    fear = rank([v for _, v in vix])
    add("Calm ahead", None if fear is None else 100 - fear, fear is not None and
        f"The VIX is higher than on {fear:.0f}% of days in the past year")
    distance = above_average([v for _, v in market], 125)
    add("Direction of the market", rank(distance), distance and
        f"The S&P 500 is {abs(100 * distance[-1]):.1f}% {'above' if distance[-1] >= 0 else 'below'} its average of six months")
    fear = rank([v for _, v in spread])
    add("Trust in risky borrowers", None if fear is None else 100 - fear, fear is not None and
        f"Risky companies pay {spread[-1][1]:.2f} points more to borrow than the government")
    known = [above_average([v for _, v in rows], 50)[-1] for rows in (until(r, day) for r in industries) if len(rows) >= 50]
    rising = sum(d > 0 for d in known)
    add("Industries taking part", 100 * rising / len(known) if len(known) >= 8 else None,
        f"{rising} of {len(known)} industries are above their average of ten weeks")
    return shown


def score(found: Sequence[Item]) -> int | None:
    known = [p.score for p in found if p.score is not None]
    return round(fmean(known)) if len(known) >= NEEDED else None


def price_parts(day: date, market: Series, stocks: Sequence[Series], called: str, members: str = "stocks") -> list[Item]:
    """The same idea for a market without free figures of expected swings or risky borrowers: three parts from prices alone."""
    market = until(market, day)
    moved = [swings(market[:i]) for i in range(max(21, len(market) - YEAR), len(market) + 1)]
    wild, distance = rank(moved), above_average([v for _, v in market], 125)
    known = [above_average([v for _, v in rows], 50)[-1] for rows in (until(r, day) for r in stocks) if len(rows) >= 50]
    rising = sum(d > 0 for d in known)
    away = distance and f"{called} are {abs(100 * distance[-1]):.1f}% {'above' if distance[-1] >= 0 else 'below'} their average of six months"
    return [Item(name=name, score=score, text=text if score is not None else "Not enough recent data") for name, score, text in (
        ("Calm of the past month", None if wild is None else 100 - wild, wild is not None and f"Prices swing more than on {wild:.0f}% of days in the past year"),
        ("Direction of the market", rank(distance), away),
        (f"{members.capitalize()} taking part", 100 * rising / len(known) if len(known) >= FEWEST_STOCKS else None, f"{rising} of {len(known)} {members} are above their average of ten weeks"))]


def from_prices(today: date, market: Series, stocks: Sequence[Series], called: str, members: str = "stocks") -> Item | None:
    """What the box on such a market's Home shows, or none without a recent price of its index."""
    now, recent = price_parts(today, market, stocks, called, members), until(market, today)
    if not recent:
        return None
    total, before, actual = score(now), score(price_parts(today - timedelta(days=7), market, stocks, called, members)), swings(recent)
    return Item(score=total, word=None if total is None else word(total), parts=now, week_ago=before, week_ago_word=None if before is None else word(before),
                daily=None if actual is None else actual / sqrt(YEAR), year=[v for _, v in recent[-YEAR:]])


def reading(today: date, vix: Series, market: Series, spread: Series, industries: Sequence[Series]) -> Item | None:
    """What the box on Home shows, or none without any recent figure."""
    now = parts(today, vix, market, spread, industries)
    recent = until(vix, today)
    if not recent and all(p.score is None for p in now):
        return None
    total, before = score(now), score(parts(today - timedelta(days=7), vix, market, spread, industries))
    level = recent[-1][1] if recent else None
    return Item(score=total, word=None if total is None else word(total), parts=now,
                week_ago=before, week_ago_word=None if before is None else word(before),
                vix=level, vix_day=recent[-1][0] if recent else None,
                vix_change=level - recent[-2][1] if len(recent) > 1 else None,
                daily=None if level is None else level / sqrt(YEAR),  # the VIX is a yearly rate
                year=[v for _, v in recent[-YEAR:]], actual=swings(until(market, today)))
