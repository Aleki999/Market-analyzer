"""Looks up closing prices of listed options at Massive, when the owner asks. Nothing is stored.

Its free options plan has the end of the day, at 5 calls a minute, which one look-up can use up.
"""

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as Item

from tradingdesk.budget import NEW_YORK
from tradingdesk.http import Http, SourceError

BASE = "https://api.massive.com"


class NoPrices(RuntimeError):
    """Why there are none, in words for the owner."""


def find(key: str, ticker: str, until: date, legs: Sequence[tuple[str, float]], make_http: Callable[..., Http] = Http) -> Item:
    """The listed contracts nearest to the wanted day and strikes, with the last close of each."""
    http = make_http(headers={"Authorization": f"Bearer {key}"}, attempts=2)
    strikes = [strike for _, strike in legs]
    try:
        listed = http.json(f"{BASE}/v3/reference/options/contracts", params={
            "underlying_ticker": ticker, "expiration_date.gte": max(until - timedelta(days=14), datetime.now(NEW_YORK).date()).isoformat(),
            "expiration_date.lte": (until + timedelta(days=45)).isoformat(), "strike_price.gte": round(min(strikes) * .85, 2),
            "strike_price.lte": round(max(strikes) * 1.15, 2), "limit": 1000}).get("results") or []
        listed = [c for c in listed if c.get("shares_per_contract") == 100]
        if not listed:
            raise NoPrices(f"No options of {ticker} are listed around that day.")
        day = min({date.fromisoformat(c["expiration_date"]) for c in listed}, key=lambda d: (abs((d - until).days), d))
        found = []
        for kind, strike in legs:
            fitting = [c for c in listed if c["contract_type"] == kind and c["expiration_date"] == day.isoformat()]
            if not fitting:
                raise NoPrices(f"No {kind} of {ticker} is listed for {day}.")
            contract = min(fitting, key=lambda c: abs(c["strike_price"] - strike))
            bars = http.json(f"{BASE}/v2/aggs/ticker/{contract['ticker']}/prev").get("results") or []
            found.append(Item(strike=float(contract["strike_price"]), price=float(bars[0]["c"]) if bars else None,
                              day=datetime.fromtimestamp(bars[0]["t"] / 1000, UTC).astimezone(NEW_YORK).date() if bars else None))
    except SourceError as e:
        if "status 429" in str(e):
            raise NoPrices("Massive allows 5 look-ups a minute, and they are used up. Try again in a minute.") from None
        if "status 401" in str(e) or "status 403" in str(e):
            raise NoPrices("Massive didn't accept the key for options. Its free Options Basic plan has to be active in your account.") from None
        raise NoPrices("Massive didn't answer. Try again later.") from None
    return Item(until=day, legs=found)
