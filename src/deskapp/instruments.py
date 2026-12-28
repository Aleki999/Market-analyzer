"""What the app shows besides listed stocks and funds, and how everything is grouped and marked in lists. No database.

A listing is known by its ticker. Everything else has a code with a colon, which no ticker has: `FX:EURUSD`, `COIN:BTC`, `INDEX:VIX`
or `RATE:US10Y`. So both fit in `watched`, and `watching.watched` can tell them apart.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace as Item

from tradingdesk import canada, regions
from tradingdesk.collectors.crypto import COINS

from .alternatives import FUNDS

GROUPS = {"indices": "Indices", "stocks": "Stocks", "funds": "Funds", "futures": "Futures", "forex": "Forex", "bonds": "Bonds", "crypto": "Crypto"}


@dataclass(frozen=True)
class Instrument:
    code: str
    symbol: str  # as shown, and in its page's address
    name: str
    group: str
    series: str | None = None  # of FRED
    source: str = ""

    @property
    def href(self) -> str:
        return f"/crypto/{self.symbol.removesuffix('USD')}" if self.group == "crypto" else f"/quote/{self.symbol}"


MONEY = {"USD": "US dollar", "CAD": "Canadian dollar", "EUR": "Euro", "GBP": "British pound", "JPY": "Japanese yen", "CHF": "Swiss franc",
         "AUD": "Australian dollar", "CNY": "Chinese yuan", "INR": "Indian rupee", "MXN": "Mexican peso"}
PAIRS = ("USDCAD", "EURUSD", "GBPUSD", "USDJPY", "EURCAD", "GBPCAD", "AUDUSD", "USDCHF", "USDCNY", "USDINR", "USDMXN")
_BANK = "the Bank of Canada's daily averages, for information and not to trade at"
OTHERS: Mapping[str, Instrument] = {x.code: x for x in (
    Instrument("INDEX:VIX", "VIX", "Volatility of the S&P 500", "indices", "VIXCLS", "Cboe, from FRED"),
    *(Instrument(f"FX:{p}", p, f"{MONEY[p[:3]]} / {MONEY[p[3:]]}", "forex", source=_BANK) for p in PAIRS),
    Instrument("INDEX:DOLLAR", "DOLLAR", "US dollar against many currencies", "forex", "DTWEXBGS", "the Federal Reserve, from FRED"),
    Instrument("RATE:US10Y", "US10Y", "US government bond yield, 10 years", "bonds", "DGS10", "the Federal Reserve, from FRED"),
    Instrument("RATE:US2Y", "US2Y", "US government bond yield, 2 years", "bonds", "DGS2", "the Federal Reserve, from FRED"),
    *(Instrument(f"COIN:{c}", f"{c}USD", f"{name} / US dollar", "crypto", source="Massive") for c, name in COINS.items()))}
_BY_SYMBOL = {x.symbol: x for x in OTHERS.values()}

# Funds that stand for something else than themselves, with the name of what they follow.
INDEX_FUNDS = {"SPY": "S&P 500", "DIA": "Dow 30", "ONEQ": "Nasdaq Composite", "QQQ": "Nasdaq 100", "IWM": "US 2000 small companies", "VTI": "Whole US market",
               "XIU.TO": "S&P/TSX 60", "XIC.TO": "S&P/TSX Composite", "EWC": "Canadian stocks",
               "AAXJ": "Asia without Japan", "EWJ": "Japan", "EEM": "Emerging markets", "EMXC": "Emerging markets without China"}
FUTURES_FUNDS = {t: name for t, (name, kind) in FUNDS.items() if kind == "Metals and commodities"}
BOND_FUNDS = {t: name for t, (name, kind) in FUNDS.items() if kind == "Bonds"}
STANDS_FOR = INDEX_FUNDS | FUTURES_FUNDS | BOND_FUNDS
START = ("SPY", "QQQ", "INDEX:VIX", "GLD", "USO", "FX:USDCAD", "FX:EURUSD", "RATE:US10Y", "COIN:BTC", "COIN:ETH")  # offered for an empty watchlist

# The mark in front of a name: a few letters on a color. All are dark enough for white letters on them.
_MARKS = {"SPY": ("500", "#b0303a"), "DIA": ("30", "#2a6f9b"), "ONEQ": ("N", "#1f6f9e"), "QQQ": ("100", "#1d678f"), "IWM": ("2000", "#6b2747"), "VTI": ("US", "#3a5a8c"),
          "XIU.TO": ("60", "#b0303a"), "XIC.TO": ("TSX", "#b0303a"), "EWC": ("CA", "#b0303a"),
          "GLD": ("Au", "#8a6200"), "SLV": ("Ag", "#666a75"), "CPER": ("Cu", "#9a4f2c"), "USO": ("Oil", "#33373f"), "DBA": ("Farm", "#3f7436"), "DBC": ("Mix", "#5b5470"),
          "INDEX:VIX": ("VIX", "#36793a"), "INDEX:DOLLAR": ("$", "#1f7463"), "RATE:US10Y": ("10Y", "#3f5673"), "RATE:US2Y": ("2Y", "#3f5673"),
          "COIN:BTC": ("₿", "#b35c00"), "COIN:ETH": ("Ξ", "#4d58a6")}
_SIGNS = {"USD": ("$", "#1f7463"), "CAD": ("C$", "#b0303a"), "EUR": ("€", "#2f4fa8"), "GBP": ("£", "#6b2747"), "JPY": ("¥", "#a83a55"), "CHF": ("Fr", "#a5342c"),
          "AUD": ("A$", "#2a6f9b"), "CNY": ("元", "#a5342c"), "INR": ("₹", "#8f5200"), "MXN": ("M$", "#36793a")}
_TINTS = ("#3f5673", "#5b5470", "#6b2747", "#1f7463", "#2a6f9b", "#7a4a2b", "#4d58a6", "#4a6a3a")


def find(typed: str) -> Instrument | None:
    """By its code or symbol, also when written as EUR/USD or BTC-USD."""
    typed = typed.strip().upper()
    return OTHERS.get(typed) or _BY_SYMBOL.get(typed.replace("/", "").replace("-", "").replace(" ", ""))


def named(typed: str) -> Instrument | None:
    """By a coin's or a thing's whole name, such as Bitcoin."""
    typed = typed.strip().casefold()
    return next((x for x in OTHERS.values() if typed == x.name.casefold() or x.group == "crypto" and typed == x.name.split(" / ")[0].casefold()), None)


def search(words: str, limit: int = 4) -> list[Instrument]:
    typed, joined = words.strip().casefold(), words.strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    if len(joined) < 2:
        return []
    return [x for x in OTHERS.values() if x.symbol.startswith(joined) or any(w.startswith(typed) for w in (x.name.casefold(), *x.name.casefold().split()))][:limit]


def href(code: str) -> str:
    return x.href if (x := OTHERS.get(code)) else f"/company/{code}"


def group_of(ticker: str, fund: bool) -> str:
    """The part of a list where a listing belongs. A commodity counts by the fund that follows its price."""
    if ticker in INDEX_FUNDS:
        return "indices"
    if ticker in FUTURES_FUNDS:
        return "futures"
    if ticker in BOND_FUNDS:
        return "bonds"
    coin = (x := regions.everything().get(ticker)) and x.coin or any(ticker in some for some in regions.TORONTO_FUNDS.values())
    return "crypto" if coin else "funds" if fund else "stocks"


def marks(code: str, name: str = "", fund: bool = False) -> list[tuple[str, str]]:
    """The letters and color in front of a name, two of them for a pair of currencies."""
    if code.startswith("FX:"):
        return [_SIGNS[code[3:6]], _SIGNS[code[6:9]]]
    if code in _MARKS:
        return [_MARKS[code]]
    short = code.partition(":")[2] or code.removesuffix(canada.SUFFIX)
    letters = short[:4] if fund or ":" in code else (name or short)[:1].upper()
    return [(letters, _TINTS[sum(map(ord, code)) % len(_TINTS)])]


def grouped(rows: Iterable[Item]) -> list[tuple[str, str, list[Item]]]:
    """The rows by group, in the order of `GROUPS`, each keeping its own order."""
    rows = list(rows)
    return [(key, title, some) for key, title in GROUPS.items() if (some := [r for r in rows if r.group == key])]
