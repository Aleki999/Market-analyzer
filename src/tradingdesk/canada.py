"""The Canadian stocks that the app follows, from `config/canada.csv`.

A listing in Toronto is a symbol of its own that ends in .TO, always in Canadian dollars, next to the company's US listing
if it has one. These symbols are for the app and the owner's questions. They stay out of `assets`, so that the daily research,
breaking news and practice trading, which are for US listings, never meet them.
"""

import csv
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache

from .config import ROOT

SUFFIX = ".TO"
INDEX_FUND, US_INDEX_FUND = "XIU.TO", "EWC"  # what Toronto's large companies did: in Toronto, and priced in the US
EXCHANGES = {"TSX", "XTSE", "TSE", "TORONTO"}


@dataclass(frozen=True)
class Listing:
    symbol: str
    name: str
    us: str | None  # the same share's ticker in the US
    industry: str | None  # none for a fund

    @property
    def fund(self) -> bool:
        return self.industry is None


def read(lines: Iterable[str]) -> dict[str, Listing]:
    return {symbol: Listing(symbol, r["name"], r["us"] or None, None if r["industry"] == "fund" else r["industry"])
            for r in csv.DictReader(lines) for symbol in [r["symbol"] + SUFFIX]}


@cache
def _followed() -> Mapping[str, Listing]:
    with open(ROOT / "config" / "canada.csv", newline="", encoding="utf-8") as file:
        return read(file)


_invented: Mapping[str, Listing] | None = None


def listings() -> Mapping[str, Listing]:
    return _followed() if _invented is None else _invented


def invent(some: Mapping[str, Listing] | None) -> None:
    """Puts the sample data's companies in place of the real ones. None brings the real ones back."""
    global _invented
    _invented = some


def find(symbol: str) -> Listing | None:
    return listings().get(symbol)


def of_us(ticker: str) -> Listing | None:
    """The Toronto listing of a US ticker's company."""
    return next((x for x in listings().values() if x.us == ticker), None)


def is_canadian(symbol: str) -> bool:
    return symbol.endswith(SUFFIX)


def currency(symbol: str) -> str:
    return "CAD" if is_canadian(symbol) else "USD"


def in_market(symbol: str, market: str) -> str | None:
    """The same share's symbol in the market `ca` or `us`, if it trades there."""
    if is_canadian(symbol) == (market == "ca"):
        return symbol
    listing = of_us(symbol) if market == "ca" else find(symbol)
    return listing and (listing.symbol if market == "ca" else listing.us)


def dollars(symbol: str) -> str:
    """How a price of it is written. A plain $ always means US dollars."""
    return "C$" if is_canadian(symbol) else "$"


def held_as(row: Mapping) -> Listing | None:
    """The Toronto listing that a line of a broker's file stands for."""
    if row["kind"] not in ("stock", "fund") or row["currency"] != "CAD" or row["exchange"] not in ("", *EXCHANGES):
        return None
    found = find(re.sub(r"[. /]", "-", row["ticker"]) + SUFFIX)
    # Without an exchange it could be a share of another company, so the names have to agree.
    if found is None or (not row["exchange"] and row["name"] and _first(row["name"]) != _first(found.name)):
        return None
    return found


def _first(name: str) -> str:
    return re.sub(r"[^A-Z0-9& ]", " ", name.upper().removeprefix("THE ")).split(" ")[0]
