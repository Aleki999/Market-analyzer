"""The owner's real holdings, from a file that a broker lets them download. Plain functions without a database.

Every broker names its columns differently, so they are recognised by many names. What the file doesn't say stays empty.
"""

import csv
import io
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date
from types import SimpleNamespace as Item

LONGEST_FILE = 1_000_000  # characters
MOST_ROWS = 1000

# What each column can be called, the best match first. Brackets are read as words: "Book Value (CAD)" is "book value cad".
NAMES = {
    "ticker": ("symbol", "ticker", "ticker symbol", "equity symbol", "stock symbol", "security symbol", "instrument", "symbole"),
    "quantity": ("quantity", "qty", "shares", "units", "open quantity", "open qty", "position", "number of shares", "quantite"),
    "price": ("market price", "price", "last price", "current price", "close price", "closing price", "last", "mark price"),
    "value": ("market value", "market value market", "current value", "position value", "value", "mkt value", "market value cad", "market value usd"),
    "paid": ("book value market", "cost basis", "position cost", "total cost", "book cost", "book value", "cost", "book value cad", "book value usd"),
    "paid_each": ("average cost", "average price", "avg price", "avg cost", "cost per share", "cost share", "average cost per share", "purchase price",
                  "avg cost basis", "entry price"),
    "currency": ("market value currency", "market price currency", "currency", "position currency", "security currency", "ccy"),
    "account": ("account name", "account type", "account nickname", "account", "account number"),
    "name": ("name", "security name", "description", "equity description", "security description", "company", "company name", "security"),
    "kind": ("security type", "asset type", "asset class", "instrument type", "type", "asset category"),
    "exchange": ("exchange", "mic", "listing exchange", "market"),
    "direction": ("position direction", "direction", "side")}
CANADIAN = {"TSX", "XTSE", "TSXV", "TSX-V", "XTSX", "TSE", "CSE", "XCNQ", "NEO", "NEOE", "XNEO", "CBOE CANADA", "TORONTO"}
AMERICAN = {"NYSE", "NASDAQ", "XNYS", "XNAS", "ARCX", "XASE", "BATS", "AMEX", "ARCA", "NYSE ARCA", "NYSEARCA", "XNGS", "XNMS", "XNCM", "IEXG"}
CURRENCIES = ("CAD", "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "HKD", "SEK", "NOK", "MXN", "INR", "CNY", "KRW", "SGD", "NZD", "BRL", "ZAR")
KINDS = {"etf": "fund", "fund": "fund", "exchange traded": "fund", "crypto": "crypto", "option": "option", "call": "option", "put": "option",
         "bond": "bond", "fixed income": "bond", "cash": "cash", "future": "future"}


class FileError(ValueError):
    """Why a file can't be used, in words for the owner."""


def _words(header: str) -> str:
    plain = header.replace("\ufeff", "").lower().replace("é", "e")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain).split())


def number(text: str) -> float | None:
    """Reads 1,234.50, (12.00), $5 and 1 234,50."""
    text = text.strip().replace("\u2212", "-").replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    negative = text.startswith("(") and text.endswith(")") or "-" in text[:2]
    text = re.sub(r"[^0-9.,]", "", text)
    if re.fullmatch(r"[0-9.]*,[0-9]{1,2}|[0-9]{1,3}(\.[0-9]{3})+,[0-9]+", text):
        text = text.replace(".", "").replace(",", ".")
    try:
        found = float(text.replace(",", ""))
    except ValueError:
        return None
    return -found if negative else found


def _table(text: str) -> tuple[list[str], list[list[str]], dict[str, int]]:
    """The rows under the first line that names a ticker and a quantity. Many files begin with a few lines about the account."""
    best = None
    for mark in ",;\t":
        lines = list(csv.reader(io.StringIO(text), delimiter=mark))
        for i, line in enumerate(lines[:30]):
            heads = [_words(h) for h in line]
            at = {}
            for column, known in NAMES.items():
                match = next((k for k in known if k in heads), None)
                if match is not None:
                    at[column] = heads.index(match)
            if {"ticker", "quantity"} <= at.keys() and (best is None or len(at) > len(best[2])):
                best = heads, lines[i + 1:], at
    if best is None:
        raise FileError("The file has no line that names both a symbol and a quantity column. Choose the list of holdings, not of transactions, "
                        "and save an Excel file as CSV first.")
    return best


def read(text: str, usual_currency: str) -> tuple[list[dict], list[str], date | None]:
    """The holdings, the lines that could not be read, and the day that the file says it is from."""
    text = text.lstrip("\ufeff")
    if len(text) > LONGEST_FILE:
        raise FileError("The file is too large to be a list of holdings.")
    heads, lines, at = _table(text)
    if any(h in heads for h in ("transaction date", "trade date", "activity type", "action")):
        raise FileError("This looks like a list of transactions. Choose the list of what you hold now.")
    held, skipped = {}, []
    for line in lines[:MOST_ROWS]:
        cell = {column: line[i].strip() if i < len(line) else "" for column, i in at.items()}
        ticker, quantity = _ticker(cell["ticker"]), number(cell["quantity"])
        if not ticker and quantity is None:
            continue  # an empty line, or one of text under the table
        if not ticker or quantity is None or abs(quantity) > 1e12:
            skipped.append((cell["ticker"] or cell.get("name") or "a line without a symbol")[:60])
            continue
        if not quantity:
            continue
        row = _row(cell, heads, at, ticker, quantity, usual_currency)
        key = row["account"], row["ticker"], row["currency"], row["exchange"]
        held[key] = _together(held[key], row) if key in held else row
    if not held:
        raise FileError("The file has the right columns, but no holding under them could be read.")
    day = re.search(r"\bas of\b[^0-9A-Za-z]{0,4}(\d{4})-(\d{2})-(\d{2})", text, re.I)
    try:
        day = date(*map(int, day.groups())) if day else None
    except ValueError:
        day = None
    return list(held.values()), skipped, day


def _ticker(text: str) -> str:
    text = text.upper().strip().lstrip("$")
    return text if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-/: ]{0,30}", text) else ""


def _row(cell: dict[str, str], heads: list[str], at: dict[str, int], ticker: str, quantity: float, usual: str) -> dict:
    exchange = cell.get("exchange", "").upper()
    if match := re.fullmatch(r"(.+)\.(TO|V|CN|NE|TSX|VN)", ticker):  # how Yahoo, Questrade and others mark Canadian listings
        ticker, exchange = match[1], exchange or "TSX"
    ticker = re.sub(r"[ /-](?=[A-Z]$)", ".", ticker)  # share classes: BRK B, BRK-B and BRK/B
    currency = cell.get("currency", "").upper()[:3]
    if currency not in CURRENCIES:
        currency = _named(heads[at["value"]]) if "value" in at and _named(heads[at["value"]]) else "USD" if exchange in AMERICAN else usual
    kind = next((k for word, k in KINDS.items() if word in cell.get("kind", "").lower()), "stock")
    if ticker in (*CURRENCIES, "CASH"):
        kind, currency, ticker = "cash", ticker if ticker in CURRENCIES else currency, "CASH"
    if cell.get("direction", "").lower() == "short":
        quantity = -abs(quantity)
    value, price, paid = (number(cell.get(k, "")) for k in ("value", "price", "paid"))
    if kind == "cash":
        price, value, paid = 1.0, quantity, None
    if price is None and value is not None and kind != "option":
        price = value / quantity
    if value is None and price is not None and kind != "option":  # one contract stands for many shares
        value = price * quantity
    paid_in = (_named(heads[at["paid"]]) if "paid" in at else None) or currency
    if paid is None and kind not in ("cash", "option") and (each := number(cell.get("paid_each", ""))) is not None:
        paid, paid_in = each * quantity, currency
    if value is not None:
        value = abs(value) if quantity > 0 else -abs(value)
    if paid is not None:
        paid = abs(paid) if quantity > 0 else -abs(paid)
    account = cell.get("account", "")
    if re.search(r"\d{4,}", account):  # never keep an account's number
        account = f"Account ending in {re.sub(r'[^0-9A-Za-z]', '', account)[-3:]}"
    return dict(ticker=ticker, name=cell.get("name", "")[:120], account=account[:60], kind=kind, exchange=exchange[:20], currency=currency,
                quantity=quantity, price=price, value=value, paid=paid, paid_in=paid_in)


def _named(header: str) -> str | None:
    last = header.split()[-1].upper()
    return last if last in CURRENCIES else None


def _together(a: dict, b: dict) -> dict:
    """The same holding on two lines."""
    def add(key):
        return None if a[key] is None or b[key] is None else a[key] + b[key]
    return a | dict(quantity=add("quantity"), value=add("value"), paid=add("paid") if a["paid_in"] == b["paid_in"] else None, price=b["price"])


# Which industry the SEC's business codes belong to: the last code of each stretch, and the industry up to there.
CODES = ((999, "consumer_staples"), (1299, "materials"), (1399, "energy"), (1499, "materials"), (1799, "industrials"), (2199, "consumer_staples"),
         (2399, "consumer_discretionary"), (2499, "materials"), (2599, "consumer_discretionary"), (2699, "materials"), (2799, "communication"),
         (2829, "materials"), (2836, "health_care"), (2839, "materials"), (2844, "consumer_staples"), (2899, "materials"), (2999, "energy"),
         (3029, "consumer_discretionary"), (3199, "consumer_discretionary"), (3399, "materials"), (3569, "industrials"), (3579, "technology"), (3629, "industrials"),
         (3659, "consumer_discretionary"), (3699, "technology"), (3716, "consumer_discretionary"), (3799, "industrials"), (3829, "technology"),
         (3851, "health_care"), (3999, "consumer_discretionary"), (4599, "industrials"), (4619, "energy"), (4799, "industrials"), (4899, "communication"), (4991, "utilities"),
         (5046, "industrials"), (5047, "health_care"), (5099, "industrials"), (5121, "consumer_discretionary"),
         (5122, "health_care"), (5139, "consumer_discretionary"), (5199, "consumer_staples"), (5399, "consumer_discretionary"), (5499, "consumer_staples"),
         (5899, "consumer_discretionary"), (5912, "consumer_staples"), (5999, "consumer_discretionary"), (6411, "financials"), (6799, "real_estate"),
         (7299, "consumer_discretionary"), (7319, "communication"), (7369, "industrials"), (7379, "technology"), (7399, "industrials"),
         (7799, "consumer_discretionary"), (7841, "communication"), (7999, "consumer_discretionary"), (8099, "health_care"), (8999, "industrials"))
EXCEPTIONS = {6770: None, 6221: None, 4953: "industrials", 4955: "industrials", 5331: "consumer_staples", 6324: "health_care", 6792: "energy",
              6794: "industrials", 8731: "health_care"}  # 6770 is a company without a business yet


def industry(code: int | None) -> str | None:
    """The industry of an SEC business code. The codes are from 1987, so it is a rough sorting."""
    if code is None or code in EXCEPTIONS:
        return EXCEPTIONS.get(code)
    return next((name for last, name in CODES if code <= last), None)


def exchange_rate(rates: dict[str, float], given: str, wanted: str) -> float | None:
    """How much of `wanted` one `given` is worth. `rates` hold Canadian dollars for one of each currency."""
    if given == wanted:
        return 1.0
    a, b = (1.0 if c == "CAD" else rates.get(c) for c in (given, wanted))
    return a / b if a and b else None


def total(rows: Sequence[Item], rates: dict[str, float], shown_in: str) -> Item:
    """Values every holding in one currency and adds them up. What can't be valued is listed, not guessed.

    `rows` have value and paid in their own currencies, and industry.
    """
    counted, missing = [], []
    for r in rows:
        rate, paid_rate = exchange_rate(rates, r.currency, shown_in), exchange_rate(rates, r.paid_in or r.currency, shown_in)
        if r.value is None or rate is None:
            missing.append(r)
            continue
        r.shown = r.value * rate
        r.cost = None if r.paid is None or paid_rate is None or r.kind == "cash" else r.paid * paid_rate
        r.gain = None if r.cost is None else r.shown - r.cost
        r.gain_pct = r.gain / abs(r.cost) if r.gain is not None and r.cost else None
        counted.append(r)
    worth = sum(r.shown for r in counted)
    known = [r for r in counted if r.gain is not None]
    cost = sum(r.cost for r in known)
    for r in counted:
        r.part = r.shown / worth if worth > 0 else None
    counted.sort(key=lambda r: -r.shown)
    return Item(rows=counted, missing=missing, worth=worth, cash=sum(r.shown for r in counted if r.kind == "cash"),
                gain=sum(r.gain for r in known) if known else None, gain_pct=sum(r.gain for r in known) / cost if cost > 0 else None,
                without_cost=sum(r.gain is None and r.kind != "cash" for r in counted))


def split_by(rows: Sequence[Item], key: Callable[[Item], str], worth: float) -> list[Item]:
    parts = defaultdict(float)
    for r in rows:
        parts[key(r)] += r.shown
    return [Item(name=name, value=value, part=value / worth if worth > 0 else 0) for name, value in sorted(parts.items(), key=lambda kv: -kv[1])]
