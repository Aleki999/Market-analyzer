"""The app's markets beyond the US and Canada: Asia, emerging markets and crypto, from `config/regions.csv`.

Every symbol there is listed in the US, so an account in Canada can trade it, its price is in US dollars and comes with those of all
US stocks. A market here only picks some of them, so unlike Toronto listings they stay part of the daily research and practice trading.
Crypto adds the coins of `massive_crypto`, which are for looking at, and funds in Toronto that hold a coin.
"""

import csv
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache

from .collectors.crypto import COINS
from .config import ROOT

ASIA = ("Japan", "China", "Hong Kong", "Taiwan", "South Korea", "India", "Singapore", "Indonesia", "Philippines", "Malaysia", "Thailand", "Vietnam")
# As MSCI sorts them, plus smaller markets whose large companies are listed in the US. China, India and others count in both.
EMERGING = ("China", "Taiwan", "South Korea", "India", "Indonesia", "Philippines", "Malaysia", "Thailand", "Vietnam", "Brazil", "Mexico", "Argentina", "Uruguay",
            "Chile", "Colombia", "Peru", "Panama", "South Africa", "Turkey", "Kazakhstan", "Poland", "Saudi Arabia", "United Arab Emirates")
COUNTRIES = {"asia": ASIA, "emerging": EMERGING, "crypto": ()}
PLACES = {"asia": (*ASIA, "Asia"), "emerging": (*EMERGING, "Emerging markets"), "crypto": ("Crypto",)}
HEADLINE = {"asia": ("AAXJ", "EWJ"), "emerging": ("EEM", "EMXC"), "crypto": ()}  # the funds that say how a whole market did
TORONTO_FUNDS = {"BTC": ("FBTC.TO", "BTCX-B.TO", "EBIT.TO"), "ETH": ("ETHH-B.TO",), "XRP": ("XRPP.TO",)}

# Words of a headline that place a story in a market. They keep to capital letters, except for crypto. Countries whose name
# is also something else in English, such as Turkey, count by other words.
_ASIA = (r"Asian?|Japan(?:ese)?|Tokyo|Nikkei|Chin(?:a|ese)|Beijing|Shanghai|Shenzhen|Hong Kong|Taiwan(?:ese)?|Taipei|South Korean?|Seoul|KOSPI|India|Mumbai|New Delhi|"
         r"Singapore|Indonesian?|Philippines|Malaysian?|Thailand|Vietnam(?:ese)?")
_BEYOND = (r"[Ee]merging[ -][Mm]arkets?|Latin America|Brazil(?:ian)?|(?<!New )Mexic(?:o|an)|Argentin(?:a|e)|Chilean|Colombian?|Peruvian|South African?|Turkish|Ankara|Istanbul|Kazakhstan|Poland|Saudi|Emirates")
_EMERGING = rf"{_BEYOND}|Chin(?:a|ese)|Beijing|Shanghai|Taiwan(?:ese)?|South Korean?|India|Mumbai|New Delhi|Indonesian?|Philippines|Malaysian?|Thailand|Vietnam(?:ese)?"
_CRYPTO = r"crypto\w*|bitcoins?|ethereum|stablecoins?|blockchains?|solana|dogecoin|litecoin|digital assets?"
_WORDS = {"asia": rf"\b(?:{_ASIA})\b", "emerging": rf"\b(?:{_EMERGING})\b", "crypto": rf"(?i)\b(?:{_CRYPTO})\b"}
# What makes a question to Claude one about a market. Countries that are in both count as Asia there.
ASKED = {"asia": re.compile(rf"\basian?\b|{_WORDS['asia']}", re.I), "emerging": re.compile(rf"\b(?:{_BEYOND})\b", re.I),
         "crypto": re.compile(rf"{_WORDS['crypto']}|\bcoins?\b|\bbtc\b", re.I)}


@dataclass(frozen=True)
class Listing:
    symbol: str
    name: str
    country: str
    industry: str | None  # none for a fund
    coin: str | None  # the one that a fund holds

    @property
    def fund(self) -> bool:
        return self.industry is None


def read(lines: Iterable[str]) -> dict[str, Listing]:
    return {r["symbol"]: Listing(r["symbol"], r["name"], r["country"], None if r["industry"] == "fund" else r["industry"], r["coin"] or None)
            for r in csv.DictReader(lines)}


@cache
def _followed() -> Mapping[str, Listing]:
    with open(ROOT / "config" / "regions.csv", newline="", encoding="utf-8") as file:
        return read(file)


_invented: Mapping[str, Listing] | None = None


def everything() -> Mapping[str, Listing]:
    return _followed() if _invented is None else _invented


def invent(some: Mapping[str, Listing] | None) -> None:
    """Puts the sample data's companies in place of the real ones. None brings the real ones back."""
    global _invented
    _invented = some


def listings(market: str) -> dict[str, Listing]:
    """The stocks and funds of a market, in the order of the file: a country's fund before its companies."""
    return {s: x for s, x in everything().items() if x.country in PLACES[market]}


def belongs(symbol: str, market: str) -> bool:
    return (x := everything().get(symbol)) is not None and x.country in PLACES[market]


def coin_funds(coin: str) -> list[Listing]:
    return [x for x in everything().values() if x.coin == coin]


def pattern(market: str) -> str:
    """The words of a market for Postgres, which writes the edge of a word differently."""
    return _WORDS[market].replace(r"\b", r"\y")


def coin_pattern(coin: str) -> str:
    """Finds a coin by its name in a headline, for Postgres. Codes such as SOL and LINK mean other things too."""
    return rf"(?i)\y{re.escape(COINS[coin])}\y"


def about(market: str, title: str | None, tickers: Iterable[str]) -> bool:
    """Whether a story belongs to a market: it names one of its companies, or the place or subject in its headline."""
    return any(belongs(t, market) for t in tickers) or bool(title and re.search(_WORDS[market], title))
