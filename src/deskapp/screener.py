"""The stock screener: filters over the figures that `queries.all_stocks` works out for every stock."""

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace as Item

PAGE = 50


@dataclass(frozen=True)
class Filter:
    key: str  # of the form field
    field: str  # of the stock
    least: bool  # whether the typed number is the lowest or the highest allowed
    label: str
    unit: str
    scale: float  # what one typed unit is worth in the stock's figure


FILTERS = (
    Filter("value_min", "value", True, "Company value from", "$ billion", 1e9),
    Filter("value_max", "value", False, "Company value up to", "$ billion", 1e9),
    Filter("price_min", "price", True, "Price from", "$", 1),
    Filter("price_max", "price", False, "Price up to", "$", 1),
    Filter("traded_min", "traded", True, "Traded a day, from", "$ million", 1e6),
    Filter("pe_max", "price_to_profit", False, "Price to profit up to", "times", 1),
    Filter("growth_min", "growth", True, "Sales growth from", "% a year", .01),
    Filter("margin_min", "margin", True, "Profit kept from sales, from", "%", .01),
    Filter("month_min", "month", True, "Change in a month from", "%", .01),
    Filter("month_max", "month", False, "Change in a month up to", "%", .01))

# Name, what it finds, and the filters. All leave out stocks that hardly trade.
PRESETS = (
    ("Growing and profitable", {"growth_min": "15", "margin_min": "10", "value_min": "1", "traded_min": "5", "sort": "growth"}),
    ("Cheap for their profit", {"pe_max": "12", "value_min": "1", "traded_min": "5", "sort": "price_to_profit", "way": "up"}),
    ("Small and growing fast", {"growth_min": "25", "value_max": "2", "price_min": "5", "traded_min": "2", "sort": "growth"}),
    ("Rising this month", {"month_min": "10", "value_min": "1", "traded_min": "5", "sort": "month"}),
    ("Fallen, but profitable", {"month_max": "-15", "margin_min": "5", "value_min": "1", "traded_min": "5", "sort": "month", "way": "up"}))

# There are far fewer Canadian stocks, so these ask for less. Price-only ones also find companies that report in Canada alone.
PRESETS_CANADA = (
    ("Growing and profitable", {"growth_min": "10", "margin_min": "10", "sort": "growth"}),
    ("Cheap for their profit", {"pe_max": "15", "sort": "price_to_profit", "way": "up"}),
    ("Large companies", {"value_min": "50", "sort": "value"}),
    ("Rising this month", {"month_min": "5", "sort": "month"}),
    ("Fallen, but profitable", {"month_max": "-5", "margin_min": "5", "sort": "month", "way": "up"}))

COLUMNS = (("price", "Price"), ("day", "1 day"), ("month", "1 month"), ("year", "1 year"), ("value", "Value"),
           ("price_to_profit", "To profit"), ("growth", "Sales growth"), ("margin", "Profit share"))


def read(form: Mapping[str, str]) -> tuple[dict[str, float], dict[str, str]]:
    """The typed numbers by filter, and what was typed where it isn't a number."""
    numbers, wrong = {}, {}
    for f in FILTERS:
        typed = form.get(f.key, "").strip()[:20]
        if not typed:
            continue
        try:
            number = float(typed.replace(",", "").replace("−", "-"))
            if not abs(number) < 1e9:  # also refuses "nan"
                raise ValueError
            numbers[f.key] = number
        except ValueError:
            wrong[f.key] = typed
    return numbers, wrong


def screen(stocks: Sequence[Item], numbers: Mapping[str, float], sort: str, rising: bool) -> tuple[list[Item], int]:
    """The matching stocks in order, and how many were left out only because a figure is missing."""
    active, found, unknown = [f for f in FILTERS if f.key in numbers], [], 0
    for s in stocks:
        missing = False
        for f in active:
            value, limit = getattr(s, f.field), numbers[f.key] * f.scale
            if value is None:
                missing = True
            elif value < limit if f.least else value > limit:
                break
        else:
            unknown += missing
            if not missing:
                found.append(s)
    # Stocks without the figure come last, whichever way the list runs.
    known = [s for s in found if getattr(s, sort) is not None]
    return (sorted(known, key=lambda s: (getattr(s, sort) if rising else -getattr(s, sort), s.ticker))
            + sorted((s for s in found if getattr(s, sort) is None), key=lambda s: s.ticker)), unknown


class Kept:
    """The last result of a slow reading, for as long as its stamp stays the same."""

    def __init__(self):
        self._lock, self._stamp, self._value = threading.Lock(), None, None

    def get(self, stamp, make):
        with self._lock:
            if self._value is None or stamp != self._stamp:
                self._value, self._stamp = make(), stamp
            return self._value
