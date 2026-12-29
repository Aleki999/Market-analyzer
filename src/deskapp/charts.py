"""Line charts as plain SVG, drawn on the server. `app.js` adds the reading line on top."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

WIDTH, HEIGHT = 1000, 300


@dataclass(frozen=True)
class Chart:
    line: str
    area: str
    ticks: list[tuple[float, float]]  # value, and its distance from the top in percent
    baseline: float | None  # the same distance, of the reference value
    start: date
    end: date
    data: str  # for the script: [[day, value], ...]
    rows: list[tuple[date, float]]


def line_chart(points: Sequence[tuple[date, float]], reference: float | None = None) -> Chart | None:
    if len(points) < 2:
        return None
    values = [v for _, v in points] + ([reference] if reference is not None else [])
    low, high = min(values), max(values)
    pad = (high - low or abs(high) or 1) * .08
    low, high = low - pad, high + pad

    def y(value: float) -> float:
        return HEIGHT * (high - value) / (high - low)

    step = WIDTH / (len(points) - 1)
    path = "L".join(f"{i * step:.1f} {y(v):.1f}" for i, (_, v) in enumerate(points))
    return Chart(
        line=f"M{path}", area=f"M{path}L{WIDTH} {HEIGHT}L0 {HEIGHT}Z",
        ticks=[(t, 100 * y(t) / HEIGHT) for t in _ticks(low, high)],
        baseline=None if reference is None else 100 * y(reference) / HEIGHT,
        start=points[0][0], end=points[-1][0],
        data=json.dumps([[d.isoformat(), round(v, 4), round(100 * y(v) / HEIGHT, 2)] for d, v in points]),
        rows=list(points))


def _ticks(low: float, high: float) -> list[float]:
    """Two to five round values inside the range."""
    size = 10.0 ** -4
    while True:
        for factor in (1, 2, 5):
            step = size * factor
            if (high - low) / step <= 5:
                first = int(low // step) + 1
                return [round(i * step, 6) for i in range(first, int(high // step) + 1)]
        size *= 10


def spark(values: Sequence[float]) -> str:
    """A tiny line, 100 by 28."""
    if len(values) < 2:
        return ""
    low, high = min(values), max(values)
    return "M" + "L".join(f"{100 * i / (len(values) - 1):.1f} {26 - 24 * (v - low) / (high - low or 1):.1f}"
                          for i, v in enumerate(values))


def spark_area(values: Sequence[float]) -> str:
    """The surface below a tiny line."""
    line = spark(values)
    return f"{line}L100 28L0 28Z" if line else ""


def spark_end(values: Sequence[float]) -> float:
    """How far below the top a tiny line ends, in percent."""
    low, high = min(values), max(values)
    return round(100 * (26 - 24 * (values[-1] - low) / (high - low or 1)) / 28, 1)
