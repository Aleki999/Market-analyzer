"""How far one stock's price could move, from thousands of futures made of its own past days. No database here.

Each future strings together random stretches of past days, so big days, and rough days that follow each other, stay as common
as they were. By default the past trend is taken out, because a year or two of prices says almost nothing about the next trend.
"""

import json
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from .charts import WIDTH, _ticks
from .stockchart import Day, Panel, _line, _Scale

PERIODS = {"1m": ("1 month", 21), "3m": ("3 months", 63), "6m": ("6 months", 126), "1y": ("1 year", 252)}  # trading days
FUTURES, STRETCH = 2000, 5
LEAST_DAYS, MOST_DAYS = 60, 504
LEVELS = (.05, .25, .5, .75, .95)


@dataclass
class Outlook:
    days: int
    used: int  # past days it draws from
    levels: list[tuple[float, ...]]  # for each coming day, the prices at LEVELS
    ends: list[float]  # sorted
    highs: list[float]  # of each future, the highest close on the way, and the lowest
    lows: list[float]


def outlook(closes: Sequence[float], days: int, *, trend: bool = False, seed: str = "") -> Outlook:
    closes = closes[-MOST_DAYS - 1:]
    moves = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    if not trend:
        usual = math.fsum(moves) / len(moves)
        moves = [m - usual for m in moves]
    count, rng = len(moves), random.Random(seed)
    around = moves + moves[:STRETCH]  # the last days lead on to the first, so that every day is drawn equally often
    futures, highs, lows = [], [], []
    for _ in range(FUTURES):
        total, path = 0.0, []
        while len(path) < days:
            start = rng.randrange(count)
            for m in around[start:start + STRETCH]:
                total += m
                path.append(total)
        del path[days:]
        futures.append(path)
        highs.append(closes[-1] * math.exp(max(path)))
        lows.append(closes[-1] * math.exp(min(path)))
    levels = []
    for day in zip(*futures):
        ranked = sorted(day)
        levels.append(tuple(closes[-1] * math.exp(ranked[int(p * (FUTURES - 1))]) for p in LEVELS))
    return Outlook(days, count, levels, sorted(closes[-1] * math.exp(p[-1]) for p in futures), highs, lows)


def chances(o: Outlook, last: float, price: float) -> tuple[float, float]:
    """How many futures close at `price` or beyond at some point, and how many end there."""
    if price >= last:
        return sum(h >= price for h in o.highs) / FUTURES, sum(e >= price for e in o.ends) / FUTURES
    return sum(v <= price for v in o.lows) / FUTURES, sum(e <= price for e in o.ends) / FUTURES


@dataclass
class Fan:
    panel: Panel
    data: str  # for the script: [[day or nothing, text, top], ...]
    today: float  # where the futures begin, from the left in percent


def fan(history: Sequence[Day], o: Outlook, sign: str = "$") -> Fan:
    """The past price as a line, then the ranges as two bands and their middle."""
    past = history[-max(21, min(126, o.days)):]
    low, high = min(d.close for d in past), max(d.close for d in past)
    y = _Scale(min(low, *(v[0] for v in o.levels)), max(high, *(v[-1] for v in o.levels)))
    begin, total = len(past) - 1, len(past) + o.days
    step, last = WIDTH / total, past[-1].close
    ranges = [(last,) * len(LEVELS), *o.levels]

    def band(under: int, over: int) -> str:
        up = [f"{(begin + i + .5) * step:.1f} {y(v[over]):.1f}" for i, v in enumerate(ranges)]
        down = [f"{(begin + i + .5) * step:.1f} {y(v[under]):.1f}" for i, v in enumerate(ranges)]
        return "M" + "L".join(up + down[::-1]) + "z"

    lines = [d.close for d in past] + [None] * o.days, [None] * begin + [v[2] for v in ranges]
    panel = Panel("Price", [("fan", band(0, 4)), ("fan inner", band(1, 3)), ("line", _line(lines[0], y)), ("one middle", _line(lines[1], y))],
                  [(f"{sign}{t:,.0f}" if t >= 100 else f"{sign}{t:,.2f}", y.top(t)) for t in _ticks(y.low, y.high)])
    data = [[d.day.isoformat(), f"{sign}{d.close:,.2f}", y.top(d.close)] for d in past]
    data += [["", f"After {i} trading day{'s' if i > 1 else ''}: {sign}{v[0]:,.2f} to {sign}{v[4]:,.2f} in 9 of 10 futures", y.top(v[2])]
             for i, v in enumerate(o.levels, 1)]
    return Fan(panel, json.dumps(data), round(100 * (begin + .5) / total, 2))
