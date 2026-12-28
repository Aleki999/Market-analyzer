"""The chart of a strategy test: what the money grew to, next to simply holding the same stocks."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from .charts import _ticks
from .stockchart import Panel, _line, _Scale


@dataclass
class ResultChart:
    panel: Panel
    data: str  # for the script: [[day, text, top], ...]
    rows: list[tuple[date, float, float]]


def result_chart(days: Sequence[date], own: Sequence[float], held: Sequence[float]) -> ResultChart | None:
    if len(days) < 2:
        return None
    y = _Scale(min(*own, *held), max(*own, *held))
    panel = Panel("Value", [("two", _line(held, y)), ("one", _line(own, y))], [(f"${t:,.0f}", y.top(t)) for t in _ticks(y.low, y.high)])
    data = [[d.isoformat(), f"Strategy ${a:,.0f}, holding ${b:,.0f}", y.top(a)] for d, a, b in zip(days, own, held)]
    return ResultChart(panel, json.dumps(data), list(zip(days, own, held)))
