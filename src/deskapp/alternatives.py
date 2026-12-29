"""How investments other than stocks have moved. Plain functions, no database."""

import math
import statistics
from collections.abc import Sequence
from datetime import date, timedelta
from types import SimpleNamespace as Item

# Funds that hold it, because their prices are collected with those of all stocks.
FUNDS = {"GLD": ("Gold", "Metals and commodities"), "SLV": ("Silver", "Metals and commodities"), "CPER": ("Copper", "Metals and commodities"),
         "USO": ("Oil", "Metals and commodities"), "DBA": ("Farm goods", "Metals and commodities"), "DBC": ("Commodities, mixed", "Metals and commodities"),
         "VNQ": ("US real estate", "Property and land"), "IGF": ("Infrastructure", "Property and land"), "WOOD": ("Timber and forestry", "Property and land"),
         "PSP": ("Private equity firms", "Private markets"), "BIZD": ("Private lenders", "Private markets"),
         "TLT": ("Long US government bonds", "Bonds"), "TIP": ("Inflation-protected bonds", "Bonds"), "HYG": ("High-yield company bonds", "Bonds")}
SHARED = 40  # days that both need before their moves are compared
Days = Sequence[tuple[date, float]]


def since(days: Days, back: int) -> float | None:
    """The change over the last `back` calendar days, or None if the prices don't go back that far."""
    start = days[-1][0] - timedelta(days=back)
    before = [value for day, value in days if start - timedelta(days=5) <= day <= start]
    return days[-1][1] / before[-1] - 1 if before else None


def together(days: Days, stocks: Days) -> float | None:
    """Correlation of the daily moves with US stocks, over the last 90 days that both have."""
    ours, theirs = dict(days), dict(stocks)
    shared = sorted(ours.keys() & theirs.keys())[-91:]
    if len(shared) <= SHARED:
        return None
    a, b = ([math.log(prices[y] / prices[x]) for x, y in zip(shared, shared[1:])] for prices in (ours, theirs))
    return statistics.correlation(a, b) if len(set(a)) > 1 and len(set(b)) > 1 else None


def in_words(link: float | None) -> str | None:
    if link is None:
        return None
    return "moves mostly with stocks" if link >= .6 else "moves partly with stocks" if link >= .3 else "moves against stocks" if link <= -.3 else "hardly follows stocks"


def measure(symbol: str, name: str, days: Days, stocks: Days, today: date, a_year: int) -> Item | None:
    """`a_year` is how many price days a year has: 252 for funds, 365 for coins. None without a price of the last week."""
    if len(days) < 2 or today - days[-1][0] > timedelta(days=7):
        return None
    moves = [math.log(y / x) for (_, x), (_, y) in zip(days[-91:], days[-90:])]
    link = together(days, stocks)
    return Item(symbol=symbol, title=name, price=days[-1][1], day=days[-1][0], month=since(days, 30), quarter=since(days, 91), year=since(days, 365),
                swings=statistics.stdev(moves) * math.sqrt(a_year) if len(moves) >= SHARED else None, link=link, words=in_words(link),
                values=[value for day, value in days if day > days[-1][0] - timedelta(days=91)])
