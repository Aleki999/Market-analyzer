"""The price chart of a company page: a line or candles, averages, bands, volume, and two momentum charts.

Drawn on the server as SVG, like `charts.py`. Each day has a slot of the same width.
"""

import json
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from .charts import HEIGHT, WIDTH, _ticks

# Key, name, and what it means, in words for someone who has never used it.
EXTRAS = {
    "avg20": ("20-day average", "The average of the last 20 closing prices, about a month."),
    "avg50": ("50-day average", "The average of the last 50 closing prices. Many people read it as the trend."),
    "avg200": ("200-day average", "The average of the last 200 closing prices, the long trend."),
    "bands": ("Usual range", "Bollinger bands: two standard deviations around the 20-day average. Prices are mostly inside."),
    "rsi": ("Momentum (RSI)", "Rises against falls over 14 days, from 0 to 100. Above 70 it has risen fast, below 30 it has fallen fast."),
    "macd": ("Trend change (MACD)", "The gap between a 12-day and a 26-day average, with its own 9-day average. "
                                    "When the gap crosses that average, the trend may be turning.")}
MOST_CANDLES = 140  # more would be too thin to see, so weeks are shown


@dataclass(frozen=True)
class Day:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Panel:
    label: str
    shapes: list[tuple[str, str]] = field(default_factory=list)  # class and path
    ticks: list[tuple[str, float]] = field(default_factory=list)  # text, and distance from the top in percent


@dataclass
class StockChart:
    price: Panel
    volume: Panel
    more: list[Panel]
    data: str  # for the script: [[day, text, top], ...]
    rows: list[Day]
    weekly: bool
    short: list[str]  # extras that need more history than there is


def average(values: Sequence[float], days: int) -> list[float | None]:
    return [sum(values[i - days + 1:i + 1]) / days if i >= days - 1 else None for i in range(len(values))]


def smooth(values: Sequence[float | None], days: int) -> list[float | None]:
    """An average that weighs recent days more. It starts from the plain average of its first days."""
    found, last, first = [], None, []
    for v in values:
        if v is None:
            found.append(None)
            continue
        if last is None:
            first.append(v)
            last = sum(first) / days if len(first) == days else None
        else:
            last += (v - last) * 2 / (days + 1)
        found.append(last)
    return found


def bands(values: Sequence[float], days: int = 20) -> list[tuple[float, float] | None]:
    found = []
    for i in range(len(values)):
        window = values[i - days + 1:i + 1] if i >= days - 1 else None
        found.append(window and (statistics.fmean(window) - 2 * statistics.pstdev(window),
                                 statistics.fmean(window) + 2 * statistics.pstdev(window)))
    return found


def momentum(values: Sequence[float], days: int = 14) -> list[float | None]:
    """The relative strength index as its author Wilder defined it."""
    found: list[float | None] = [None] * len(values)
    moves = [b - a for a, b in zip(values, values[1:])]
    if len(moves) < days:
        return found
    up, down = sum(max(m, 0) for m in moves[:days]) / days, sum(max(-m, 0) for m in moves[:days]) / days
    for i in range(days, len(values)):
        if i > days:
            up, down = (up * (days - 1) + max(moves[i - 1], 0)) / days, (down * (days - 1) + max(-moves[i - 1], 0)) / days
        found[i] = 50.0 if up == down == 0 else 100 * up / (up + down)
    return found


def trend(values: Sequence[float]) -> tuple[list[float | None], list[float | None]]:
    """MACD and its signal line."""
    gap = [a - b if a is not None and b is not None else None for a, b in zip(smooth(values, 12), smooth(values, 26))]
    return gap, smooth(gap, 9)


def by_week(days: Sequence[Day]) -> list[Day]:
    weeks: dict[tuple[int, int], list[Day]] = {}
    for d in days:
        weeks.setdefault(d.day.isocalendar()[:2], []).append(d)
    return [Day(w[-1].day, w[0].open, max(d.high for d in w), min(d.low for d in w), w[-1].close, sum(d.volume for d in w))
            for w in weeks.values()]


class _Scale:
    def __init__(self, low: float, high: float, pad: float = .06):
        edge = (high - low or abs(high) or 1) * pad
        self.low, self.high = low - edge, high + edge

    def __call__(self, value: float) -> float:
        return HEIGHT * (self.high - value) / (self.high - self.low)

    def top(self, value: float) -> float:
        return round(100 * self(value) / HEIGHT, 2)


def _line(values: Sequence[float | None], y: _Scale) -> str:
    """A line with a gap where there is no value."""
    path, pen, step = [], False, WIDTH / len(values)
    for i, v in enumerate(values):
        if v is not None:
            path.append(f"{'L' if pen else 'M'}{(i + .5) * step:.1f} {y(v):.1f}")
        pen = v is not None
    return "".join(path)


def _boxes(tops: Sequence[tuple[int, float, float]], count: int, share: float = .64) -> str:
    """Upright rectangles, as slot, top and bottom."""
    step = WIDTH / count
    return "".join(f"M{(i + .5 - share / 2) * step:.1f} {a:.1f}h{share * step:.1f}V{max(b, a + 1):.1f}h{-share * step:.1f}z"
                   for i, a, b in tops)


def stock_chart(history: Sequence[Day], since: date, candles: bool, extras: Sequence[str], sign: str = "$") -> StockChart | None:
    """`history` goes further back than `since`, so that averages are complete from the first day shown."""
    first = next((i for i, d in enumerate(history) if d.day >= since), len(history))
    shown = list(history[first:])
    if len(shown) < 2:
        return None
    weekly = candles and len(shown) > MOST_CANDLES
    drawn = by_week(shown) if weekly else shown
    # Each week carries the value of an average on its last day.
    last_days = {d.day for d in drawn}
    keep = [i for i, d in enumerate(history) if i >= first and d.day in last_days]
    closes = [d.close for d in history]

    def cut(values: Sequence) -> list:
        return [values[i] for i in keep]

    lines = {k: cut(average(closes, n)) for k, n in (("avg20", 20), ("avg50", 50), ("avg200", 200)) if k in extras}
    band = cut(bands(closes)) if "bands" in extras else []
    short = [k for k, v in {**lines, "bands": band}.items() if k in extras and not any(x is not None for x in v)]
    used = [x for d in drawn for x in ((d.low, d.high) if candles else (d.close,))]
    used += [x for v in lines.values() for x in v if x is not None] + [x for b in band if b for x in b]
    y = _Scale(min(used), max(used))
    price = Panel("Price", ticks=[(f"{sign}{t:,.0f}" if t >= 100 else f"{sign}{t:,.2f}", y.top(t)) for t in _ticks(y.low, y.high)])
    if any(band):
        spots = [(i, b) for i, b in enumerate(band) if b]
        step = WIDTH / len(drawn)
        edge = [f"{(i + .5) * step:.1f} {y(b[1]):.1f}" for i, b in spots] + [f"{(i + .5) * step:.1f} {y(b[0]):.1f}" for i, b in reversed(spots)]
        price.shapes.append(("band", "M" + "L".join(edge) + "z"))
    if candles:
        step = WIDTH / len(drawn)
        for name, rising in (("rise", True), ("fall", False)):
            own = [(i, d) for i, d in enumerate(drawn) if (d.close >= d.open) == rising]
            wicks = "".join(f"M{(i + .5) * step:.1f} {y(d.high):.1f}V{y(max(d.open, d.close)):.1f}"
                            f"M{(i + .5) * step:.1f} {y(min(d.open, d.close)):.1f}V{y(d.low):.1f}" for i, d in own)
            price.shapes += [(f"wick {name}", wicks),
                             (f"candle {name}", _boxes([(i, y(max(d.open, d.close)), y(min(d.open, d.close))) for i, d in own], len(drawn)))]
    else:
        price.shapes.append(("line", _line([d.close for d in drawn], y)))
    price.shapes += [(k, _line(v, y)) for k, v in lines.items()]
    most = max(d.volume for d in drawn) or 1
    volume = Panel("Shares traded" + (" each week" if weekly else ""), shapes=[
        ("bars", _boxes([(i, HEIGHT * (1 - d.volume / most), HEIGHT) for i, d in enumerate(drawn)], len(drawn)))])
    volume.ticks = [(_short(most), 0.0)]
    more = []
    if "rsi" in extras:
        values, scale = cut(momentum(closes)), _Scale(0, 100, 0)
        if any(v is not None for v in values):
            more.append(Panel("Momentum (RSI)", [("one", _line(values, scale))], [(str(t), scale.top(t)) for t in (70, 30)]))
        else:
            short.append("rsi")
    if "macd" in extras:
        gap, signal = (cut(v) for v in trend(closes))
        known = [v for v in (*gap, *signal) if v is not None]
        if any(v is not None for v in signal):
            scale = _Scale(min(*known, 0), max(*known, 0), .1)
            more.append(Panel("Trend change (MACD)", [("one", _line(gap, scale)), ("two", _line(signal, scale))], [("0", scale.top(0))]))
        else:
            short.append("macd")
    data = [[d.day.isoformat(), (f"Open {sign}{d.open:,.2f}, high {sign}{d.high:,.2f}, low {sign}{d.low:,.2f}, close {sign}{d.close:,.2f}" if candles
                                 else f"{sign}{d.close:,.2f}"), y.top(d.close)] for d in drawn]
    return StockChart(price, volume, more, json.dumps(data), drawn, weekly, short)


def _short(value: float) -> str:
    for size, letter in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= size:
            return f"{value / size:.1f}{letter}"
    return f"{value:.0f}"
