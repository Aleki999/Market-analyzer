"""What an option trade could gain or lose, and what options are worth by the usual formula. Plain functions, no database.

The formula (Black, Scholes and Merton) is for options that can be used only on their last day. US stock options can be used
earlier, which makes some worth slightly more, mostly puts far in the money and calls before a dividend.
"""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from types import SimpleNamespace as Item

from .stockchart import WIDTH, Panel, _line, _Scale, _ticks

SHARES = 100  # that one contract stands for
POINTS = 120
# Plan: name, what it is for, and its parts: kind, bought (1) or sold (-1), and how far the strike is from today's price.
PLANS = {
    "call": ("Buy a call", "You gain if the stock rises well above the strike. You can lose what you pay.", [("call", 1, 0)]),
    "put": ("Buy a put", "You gain if the stock falls well below the strike. You can lose what you pay.", [("put", 1, 0)]),
    "covered_call": ("Own the stock, sell a call", "You are paid now, and give up gains above the strike. You keep the risk of the stock.", [("stock", 1, 0), ("call", -1, .05)]),
    "protective_put": ("Own the stock, buy a put", "Insurance: below the strike you lose no more.", [("stock", 1, 0), ("put", 1, -.05)]),
    "cash_put": ("Sell a put", "You are paid now, and may have to buy the stock at the strike, however far it has fallen.", [("put", -1, -.05)]),
    "call_spread": ("Call spread", "Cheaper than a call, but the gain stops at the higher strike.", [("call", 1, 0), ("call", -1, .1)]),
    "put_spread": ("Put spread", "Cheaper than a put, but the gain stops at the lower strike.", [("put", 1, 0), ("put", -1, -.1)]),
    "straddle": ("Straddle", "You gain if the stock moves far in either direction, and lose if it stays.", [("call", 1, 0), ("put", 1, 0)]),
    "condor": ("Iron condor", "You are paid now, and lose if the stock moves far in either direction.", [("put", 1, -.1), ("put", -1, -.05), ("call", -1, .05), ("call", 1, .1)])}


@dataclass(frozen=True)
class Leg:
    kind: str  # call, put or stock
    side: int  # 1 if bought, -1 if sold
    strike: float
    price: float  # per share

    def at_end(self, stock: float) -> float:
        return {"call": max(stock - self.strike, 0), "put": max(self.strike - stock, 0), "stock": stock}[self.kind]


@dataclass(frozen=True)
class Market:
    price: float
    swings: float  # yearly volatility, .3 is 30%
    rate: float  # yearly interest
    dividend: float  # yearly, as part of the price


def _normal(x: float) -> float:
    return (1 + math.erf(x / math.sqrt(2))) / 2


def worth(kind: str, strike: float, stock: float, years: float, m: Market) -> float:
    if kind == "stock":
        return stock
    if years <= 0 or stock <= 0:
        return max(stock - strike, 0) if kind == "call" else max(strike - stock, 0)
    spread = m.swings * math.sqrt(years)
    d1 = (math.log(stock / strike) + (m.rate - m.dividend + m.swings ** 2 / 2) * years) / spread
    now, later = stock * math.exp(-m.dividend * years), strike * math.exp(-m.rate * years)
    call = now * _normal(d1) - later * _normal(d1 - spread)
    return call if kind == "call" else call - now + later


def implied(leg: Leg, years: float, m: Market) -> float | None:
    """The yearly swings at which the formula gives this price. None if no size of swings does."""
    low, high = .01, 5.0
    if leg.kind == "stock" or years <= 0 or not (
            worth(leg.kind, leg.strike, m.price, years, replace(m, swings=low)) < leg.price < worth(leg.kind, leg.strike, m.price, years, replace(m, swings=high))):
        return None
    for _ in range(60):
        middle = (low + high) / 2
        if worth(leg.kind, leg.strike, m.price, years, replace(m, swings=middle)) < leg.price:
            low = middle
        else:
            high = middle
    return low


def swings(closes: Sequence[float]) -> float | None:
    """How much the stock moved in the last 60 trading days, as yearly volatility."""
    closes = closes[-61:]
    if len(closes) < 41 or min(closes) <= 0:
        return None
    moves = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    middle = sum(moves) / len(moves)
    return math.sqrt(sum((x - middle) ** 2 for x in moves) / (len(moves) - 1) * 252)


def usual_strikes(plan: str, price: float) -> list[float]:
    """Round strikes near the plan's distances from the price. Different distances never get the same strike."""
    step = .5 if price < 25 else 1 if price < 50 else 2.5 if price < 100 else 5 if price < 250 else 10
    used = {}
    for away in sorted({away for _, _, away in PLANS[plan][2]}, key=abs):
        strike = max(step, round(price * (1 + away) / step) * step)
        way = step if away > 0 else -step
        while strike in used.values():
            way = step if strike <= step else way  # there is nothing below the lowest strike
            strike += way
        used[away] = strike
    return [used[away] for _, _, away in PLANS[plan][2]]


def usual_day(today: date) -> date:
    """The third Friday that is at least 30 days away, when most options end."""
    month = today + timedelta(days=30)
    while True:
        first = month.replace(day=1)
        third = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
        if third >= today + timedelta(days=30):
            return third
        month = first + timedelta(days=32)


def analyse(legs: Sequence[Leg], days: int, m: Market) -> Item:
    """One contract of each option, and 100 shares if the plan holds the stock."""
    years = days / 365
    cost = sum(g.side * g.price for g in legs)

    def end(stock: float) -> float:
        return sum(g.side * g.at_end(stock) for g in legs) - cost

    corners = sorted({0.0, *(g.strike for g in legs if g.kind != "stock")})
    slope = sum(g.side for g in legs if g.kind != "put")  # above the highest strike
    results = [end(c) for c in corners]
    evens = []
    for (a, fa), (b, fb) in zip(zip(corners, results), zip(corners[1:], results[1:])):
        if fa * fb < 0:
            evens.append(a + (b - a) * fa / (fa - fb))
        elif abs(fa) < 1e-9 and a > 0:
            evens.append(a)
    if slope and results[-1] * slope < 0:
        evens.append(corners[-1] - results[-1] / slope)
    elif abs(results[-1]) < 1e-9:
        evens.append(corners[-1])

    def below(stock: float) -> float:
        """How likely the stock ends below this, if its direction is a coin toss around what interest and dividends imply."""
        if stock <= 0:
            return 0
        spread = m.swings * math.sqrt(years)
        return _normal((math.log(stock / m.price) - (m.rate - m.dividend - m.swings ** 2 / 2) * years) / spread)

    edges = [0.0, *evens]
    chance = sum((below(b) if b is not None else 1) - below(a) for a, b in zip(edges, [*edges[1:], None])
                 if end((a + b) / 2 if b is not None else max(a, corners[-1]) * 1.5 + 1) > 1e-9)

    def value(stock: float, left: float, market: Market) -> float:
        return sum(g.side * worth(g.kind, g.strike, stock, left, market) for g in legs)

    nudge = m.price * .001
    return Item(cost=cost * SHARES, best=None if slope > 0 else max(results) * SHARES, worst=None if slope < 0 else min(results) * SHARES,
                evens=evens, chance=chance, end=end, now=lambda stock: value(stock, years, m) - cost,
                per_dollar=(value(m.price + nudge, years, m) - value(m.price - nudge, years, m)) / (2 * nudge) * SHARES,
                per_day=(value(m.price, max(years - 1 / 365, 0), m) - value(m.price, years, m)) * SHARES,
                per_point=(value(m.price, years, replace(m, swings=m.swings + .01)) - value(m.price, years, m)) * SHARES)


def picture(a: Item, legs: Sequence[Leg], days: int, m: Market) -> Item:
    """Gain or loss over the stock's price on the last day, and what the formula says it would be today."""
    strikes = [g.strike / m.price - 1 for g in legs if g.kind != "stock"]
    wide = min(.9, max(.12, 2.5 * m.swings * math.sqrt(days / 365), *(1.6 * abs(s) for s in strikes)))
    stocks = [m.price * (1 - wide + 2 * wide * i / POINTS) for i in range(POINTS + 1)]
    ends, today = [a.end(s) * SHARES for s in stocks], [a.now(s) * SHARES for s in stocks]
    y, step = _Scale(min(0, *ends, *today), max(0, *ends, *today)), WIDTH / len(stocks)

    def area(sign: int) -> str:
        part = [max(v, 0) if sign > 0 else min(v, 0) for v in ends]
        return f"M{step / 2:.1f} {y(0):.1f}L" + "L".join(f"{(i + .5) * step:.1f} {y(v):.1f}" for i, v in enumerate(part)) + f"L{(len(part) - .5) * step:.1f} {y(0):.1f}z"

    def dollars(v: float) -> str:
        return f"{'+' if v > 0 else '−' if v < 0 else ''}${abs(v):,.0f}"

    panel = Panel("Gain or loss", [("earned", area(1)), ("lost", area(-1)), ("line", _line(ends, y)), ("two", _line(today, y))],
                  [(dollars(t), y.top(t)) for t in _ticks(y.low, y.high)])
    data = [["", f"Stock at ${s:,.2f}: {dollars(e)} on the last day", y.top(e)] for s, e in zip(stocks, ends)]
    return Item(panel=panel, data=json.dumps(data), zero=y.top(0), here=round(100 * (POINTS / 2 + .5) / len(stocks), 2), low=stocks[0], high=stocks[-1])
