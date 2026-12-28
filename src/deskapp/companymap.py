"""Draws companies and the ties between them, so that tied ones stand close together. Plain functions without a database."""

import math
import random
from collections import Counter
from functools import lru_cache
from types import SimpleNamespace as Item

MOST = 60  # nodes. More can't be read, and take long to arrange
ROUNDS = 160
ROW, SIDE = 1000, 90  # how wide the picture may get, and the room for half a name
WIDE = 1.9  # names are wider than high, so neighbours at the side need more room


def draw(nodes: dict[str, Item], ties: list[Item]) -> Item | None:
    """`nodes` have name, kind and href. `ties` have a, b and kind, by key of the nodes. The best connected ones are kept."""
    count = Counter(k for t in ties for k in (t.a, t.b))
    kept = sorted(nodes, key=lambda k: (nodes[k].kind != "theme", -count[k], k))[:MOST]
    if not kept:
        return None
    ties = [t for t in ties if t.a in kept and t.b in kept and t.a != t.b]
    at, left, top, row, width = {}, 0.0, 0.0, 0.0, 0.0
    for group in _groups(kept, ties):  # each gets its own place, in rows from left to right
        pairs = tuple(sorted({tuple(sorted((group.index(t.a), group.index(t.b)))) for t in ties if t.a in group}))
        places = arrange(len(group), pairs)
        wide, high = max(x for x, _ in places) + SIDE, max(y for _, y in places) + 50
        if left and left + wide > ROW:
            left, top, row = 0.0, top + row, 0.0
        at |= {k: (left + x, top + y) for k, (x, y) in zip(group, places)}
        left, row, width = left + wide, max(row, high), max(width, left + wide)
    return Item(width=round(width), height=round(top + row), left_out=len(nodes) - len(kept),
                nodes=[Item(key=k, x=round(at[k][0], 1), y=round(at[k][1], 1), ties=count[k], **vars(nodes[k])) for k in kept],
                lines=[Item(x1=round(at[t.a][0], 1), y1=round(at[t.a][1], 1), x2=round(at[t.b][0], 1), y2=round(at[t.b][1], 1), kind=t.kind) for t in ties])


def _groups(keys: list[str], ties: list[Item]) -> list[list[str]]:
    """Companies that are tied to each other, directly or through others. The largest group comes first."""
    group = {k: {k} for k in keys}
    for t in ties:
        if group[t.a] is not group[t.b]:
            group[t.a] |= group[t.b]
            for k in group[t.b]:
                group[k] = group[t.a]
    return sorted((sorted(g) for g in {id(g): g for g in group.values()}.values()), key=lambda g: (-len(g), g))


@lru_cache(maxsize=64)
def arrange(count: int, pairs: tuple[tuple[int, int], ...]) -> list[tuple[float, float]]:
    """Every node pushes the others away, and ties pull. The same picture comes out each time."""
    rng, room = random.Random(4), 78.0
    size = room * math.sqrt(count)
    x, y = [rng.uniform(0, size) for _ in range(count)], [rng.uniform(0, size) for _ in range(count)]
    for step in range(ROUNDS):
        dx, dy = [0.0] * count, [0.0] * count
        for i in range(count):
            for j in range(i):
                a, b = (x[i] - x[j]) or .01, (y[i] - y[j]) or .01
                far = a * a + b * b
                push = room * room / far
                dx[i], dy[i], dx[j], dy[j] = dx[i] + a * push, dy[i] + b * push, dx[j] - a * push, dy[j] - b * push
            dx[i] += (size / 2 - x[i]) * .05
            dy[i] += (size / 2 - y[i]) * .05
        for i, j in pairs:
            a, b = x[i] - x[j], y[i] - y[j]
            pull = math.hypot(a, b) / room
            dx[i], dy[i], dx[j], dy[j] = dx[i] - a * pull, dy[i] - b * pull, dx[j] + a * pull, dy[j] + b * pull
        most = size / 6 * (1 - step / ROUNDS) + 1
        for i in range(count):
            length = math.hypot(dx[i], dy[i]) or 1
            x[i] += dx[i] / length * min(length, most)
            y[i] += dy[i] / length * min(length, most)
    left, top = min(x), min(y)
    return [(SIDE + (a - left) * WIDE, 36 + b - top) for a, b in zip(x, y)]
