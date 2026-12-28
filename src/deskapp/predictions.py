"""What people bet will happen, read from Polymarket when the owner opens the page.

Its terms don't allow collecting the data, so it stays in memory for a few minutes, is never stored and never reaches an agent.
Docs: https://docs.polymarket.com/developers/gamma-markets-api/get-events
"""

import json
import re
import threading
import time
from collections.abc import Callable
from datetime import date
from types import SimpleNamespace as Item

from tradingdesk.http import Http, SourceError

URL = "https://gamma-api.polymarket.com/events"
TOPICS = {"economy": "Economy and interest rates", "geopolitics": "World affairs", "politics": "Politics"}
SHOWN, KEEP = 12, 300  # questions, seconds
DECIDED = .985  # above this a question is as good as settled


class Predictions:
    def __init__(self, make_http: Callable[..., Http] = Http, clock: Callable[[], float] = time.monotonic):
        self._make_http, self._clock, self._kept, self._lock = make_http, clock, {}, threading.Lock()

    def get(self, topic: str) -> list[Item] | None:
        """None if Polymarket doesn't answer."""
        with self._lock:
            at, found = self._kept.get(topic, (None, None))
            if at is None or self._clock() - at > KEEP:
                try:
                    reply = self._make_http(attempts=2).json(URL, params={
                        "active": "true", "closed": "false", "order": "volume24hr", "ascending": "false", "limit": 40, "tag_slug": topic})
                    found = read(reply)
                except (SourceError, KeyError, TypeError, ValueError):
                    return None
                self._kept[topic] = self._clock(), found
            return found


def plain(answer: str) -> str:
    """Polymarket gives rate changes in basis points."""
    def points(match: re.Match) -> str:
        return f"{int(match[1]) / 100:g} points{' or more' if match[2] else ''}"
    return re.sub(r"\b(\d+)(\+?) ?bps\b", points, answer)


def read(events: list[dict]) -> list[Item]:
    found = []
    for e in events:
        answers = []
        for m in e["markets"]:
            if m.get("closed") or not m.get("active") or not m.get("outcomePrices"):
                continue
            chances = [float(p) for p in json.loads(m["outcomePrices"])]
            if json.loads(m.get("outcomes") or "[]") not in (["Yes", "No"], []):
                continue
            answers.append(Item(text=plain(m.get("groupItemTitle") or "Yes"), chance=chances[0]))
        # If only one answer can be true, the likeliest one says whether it is settled. Otherwise each stands alone.
        only_one = bool(e.get("negRisk"))
        settled = any(a.chance > DECIDED for a in answers) if only_one else all(not 1 - DECIDED < a.chance < DECIDED for a in answers)
        if not answers or settled:
            continue
        answers.sort(key=lambda a: -a.chance)
        found.append(Item(title=e["title"], ends=date.fromisoformat(e["endDate"][:10]) if e.get("endDate") else None, traded=float(e.get("volume24hr") or 0),
                          answers=answers[:4], more=max(0, len(answers) - 4), url=f"https://polymarket.com/event/{e['slug']}"))
    return found[:SHOWN]
