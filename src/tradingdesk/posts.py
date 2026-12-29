"""The feed of X accounts the owner chose: which coins, futures, stocks and options a post is about, and its alerts.

Only plain rules read the posts. Claude never sees them, their text is never copied or shown, and nothing here trades. A
post is one person's word, so its alert says so, and it never confirms breaking news.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .breaking import Names, new_york_day, stocks
from .budget import NEW_YORK
from .collectors.crypto import COINS
from .config import MARKETS, Settings
from .tables import CollectorState, Evidence, XPost

SOURCE = "x_breaking"
MARKET_NAMES = {"crypto": "Crypto", "futures": "Futures", "stocks": "Stocks", "options": "Options"}
FRESH = timedelta(hours=1)  # an older post is shown without an alert
MOST_LINKS = 6


@dataclass(frozen=True)
class Future:
    name: str
    fund: str  # a fund that follows the same price, since we have no prices of the contracts
    words: str  # as people write it, for posts of the accounts in the futures group
    small: tuple[str, ...] = ()  # codes of the smaller contracts


FUTURES = {
    "ES": Future("S&P 500 futures", "SPY", r"S&P(?: 500)?|e-?minis?", ("MES",)), "NQ": Future("Nasdaq 100 futures", "QQQ", r"nasdaq(?: 100)?", ("MNQ",)),
    "RTY": Future("Russell 2000 futures", "IWM", r"russell(?: 2000)?", ("M2K",)), "YM": Future("Dow futures", "DIA", r"dow(?: jones)?", ("MYM",)),
    "CL": Future("Oil futures", "USO", r"crude(?: oil)?|oil|wti", ("MCL", "QM")), "NG": Future("Natural gas futures", "UNG", r"nat(?:ural)? ?gas", ("MNG",)),
    "GC": Future("Gold futures", "GLD", r"gold", ("MGC",)), "SI": Future("Silver futures", "SLV", r"silver", ("SIL",)),
    "HG": Future("Copper futures", "CPER", r"copper", ("MHG",)), "ZC": Future("Corn futures", "CORN", r"corn"),
    "ZS": Future("Soybean futures", "SOYB", r"soybeans?|beans"), "ZW": Future("Wheat futures", "WEAT", r"wheat"),
    "ZN": Future("10-year Treasury note futures", "IEF", r"10-?year (?:notes?|treasur\w+)"), "ZB": Future("Treasury bond futures", "TLT", r"30-?year (?:bonds?|treasur\w+)", ("UB",)),
    "6E": Future("Euro futures", "FXE", r"euros?|eurusd", ("M6E",))}
CODES = {code: root for root, f in FUTURES.items() for code in (root, *f.small)}
INDEXES = {"SPX": "SPY", "SPXW": "SPY", "NDX": "QQQ", "RUT": "IWM"}  # an index, by the fund that follows it
CRYPTO_STOCKS = {"COIN", "MSTR", "HOOD", "CRCL", "MARA", "RIOT", "CLSK", "HUT", "BMNR"}  # stocks that crypto accounts write about
PLAIN_COINS = {"BTC", "ETH", "XRP", "SOL", "DOGE"}  # codes that mean nothing else in capitals

_OPTIONS = re.compile(r"\b\d+(?:\.\d+)?\s?[cp]\b|\b0dte\b|\b(?:call|put)s? (?:options?|spreads?)\b"
                      r"|\b(?:bought|buying|long|short|sold|selling|weekly|monthly|\d+)\s+(?:\w+\s+)?(?:calls|puts)\b", re.I)
_NOT_A_SIDE = re.compile(r"\b(?:long|short)[- ]?(?:term|run|time|way|squeeze|sellers?|bonds?|ago)\b|\b(?:as|so|too|how|before|no) long(?:er)?\b"
                         r"|\bin short\b|\bshort of\b|\bbuying (?:back|time)\b|\bsold out\b", re.I)
_UP = re.compile(r"\b(?:long|longing|longed|bullish|buying|bought|accumulating)\b", re.I)
_DOWN = re.compile(r"\b(?:short|shorting|shorted|bearish|selling|sold)\b", re.I)
_UNSURE = re.compile(r"\?|\b(?:not|never|no|nobody|if|unless|closed|closing|stopped|covered)\b|n['\u2019]t\b", re.I)


# --- what a post is about


def _link(market: str, symbol: str, name: str, follows: str | None) -> dict:
    """`follows` is the symbol whose stored prices stand for it, or None if we have none."""
    return {"market": market, "symbol": symbol, "name": name, "follows": follows}


def links(text: str, group: str, names: Names, funds: Iterable[str] = ()) -> list[dict]:
    """The coins, futures, stocks and options a post names. `group` is the market the owner filed its account under."""
    text = re.sub(r"https?://\S+", " ", text)
    optioned, found = group == "options" or bool(_OPTIONS.search(text)), {}
    equity = "options" if optioned else "stocks"
    known_funds = {*funds, *(f.fund for f in FUTURES.values())}

    def add(*link) -> None:
        found.setdefault(link[:2], _link(*link))

    def coin(code: str) -> None:
        add("crypto", code, COINS.get(code, code), code if code in COINS else None)

    def future(code: str) -> None:
        add("futures", CODES[code], FUTURES[CODES[code]].name, FUTURES[CODES[code]].fund)

    # One code can mean several things: $CL is oil to a futures trader and Colgate to anyone else.
    for mark, code in re.findall(r"(?<![\w$/])([$/])([A-Za-z0-9][A-Za-z0-9.]{0,9})\b", text):
        code = code.upper().rstrip(".")
        if not re.search(r"[A-Z]", code) or re.fullmatch(r"\d.*[KMB]", code) and code not in CODES:  # $50 or $5M
            continue
        if mark == "/":
            if code in CODES:
                future(code)
        elif group == "futures" and code in CODES:
            future(code)
        elif group == "crypto" and code not in CRYPTO_STOCKS or code in COINS and code not in names.stocks:
            coin(code)
        elif code in INDEXES:
            add(equity, INDEXES[code], names.name(INDEXES[code]), INDEXES[code])
        elif code in names.stocks or code in known_funds:
            add(equity, code, names.name(code), code)
    for code, name in COINS.items():
        if re.search(rf"\b{name}\b", text) or code in PLAIN_COINS and re.search(rf"(?<![$\w]){code}\b", text):
            coin(code)
    for root, f in FUTURES.items():
        codes = "|".join((root, *f.small))
        if (group == "futures" and (re.search(rf"\b(?:{f.words})\b", text, re.I) or re.search(rf"(?<![$/\w])(?:{codes})\b", text))
                or re.search(rf"\b(?:{f.words}) futures\b", text, re.I)):
            future(root)
    if group != "futures":
        for ticker in names.find(text, common=False):
            add(equity, ticker, names.name(ticker), ticker)
    return list(found.values())[:MOST_LINKS]


def side(text: str, about: list[dict]) -> str:
    """Bullish or bearish if plain words say so about one single thing, otherwise unclear. It can misread a post."""
    text = _NOT_A_SIDE.sub(" ", text)
    if len(about) != 1 or _UNSURE.search(text):
        return "unclear"
    if about[0]["market"] == "options":
        calls = bool(re.search(r"\bcalls?\b|\d\s?c\b", text, re.I))
        puts = bool(re.search(r"\bputs?\b|\d\s?p\b", text, re.I))
        if calls or puts:  # who sells a put hopes for the opposite, so only plain buying counts
            sells = re.search(r"\b(?:sold|selling|sell|short|shorting|wrote|writing)\b", text, re.I)
            return "unclear" if sells or calls == puts else "bullish" if calls else "bearish"
    up, down = bool(_UP.search(text)), bool(_DOWN.search(text))
    return "unclear" if up == down else "bullish" if up else "bearish"


# --- storing it


def group_of(settings: Settings) -> dict[str, str]:
    """The market each account is filed under, by its name in small letters."""
    return {account.lower(): market for market, accounts in settings.monitor.x_accounts.items() for account in accounts}


def link(sessions: sessionmaker[Session], settings: Settings, now: datetime) -> int:
    """Work out what each new post is about, while its text is still there."""
    with sessions.begin() as session:
        waiting = session.scalars(select(Evidence).where(
            Evidence.source == SOURCE, Evidence.first_seen_at > now - timedelta(days=1), Evidence.first_seen_at <= now,
            Evidence.withdrawn_at.is_(None), ~select(XPost.id).where(XPost.evidence_id == Evidence.id).exists()).order_by(Evidence.id)).all()
        if not waiting:
            return 0
        state = session.scalar(select(CollectorState.state).where(CollectorState.collector == SOURCE)) or {}
        accounts, groups = state.get("accounts", {}), group_of(settings)
        names, rows = Names(session, settings, stocks(session, settings, now)), []
        for post in waiting:
            account = accounts.get(post.author)
            if account is None or account.lower() not in groups or not post.text:
                continue  # the owner took the account off the list
            about = links(post.text, groups[account.lower()], names, settings.benchmarks)
            rows.append(dict(evidence_id=post.id, account=account, market=groups[account.lower()], links=about, direction=side(post.text, about),
                             posted_at=post.published_at, seen_at=post.first_seen_at))
        if rows:
            session.execute(insert(XPost).values(rows).on_conflict_do_nothing())
        return len(rows)


# --- telling the owner


def message(post: XPost, url: str | None) -> str:
    about = ", ".join(f"{x['name']} ({x['symbol']}{' options' if x['market'] == 'options' else ''})" for x in post.links)
    says = {"bullish": "\nIts words sound bullish", "bearish": "\nIts words sound bearish"}.get(post.direction, "")
    markets = ", ".join(dict.fromkeys(MARKET_NAMES[x["market"]] for x in post.links))
    return "\n".join([f"@{post.account} on X: {about}{says}", f"{markets}, posted {post.posted_at.astimezone(NEW_YORK):%b %d, %H:%M} New York time",
                      *([url] if url else []), "One account's post, not confirmed. The price may have moved already. This is no advice."])


def tell(sessions: sessionmaker[Session], settings: Settings, send: Callable[[str], None], now: datetime) -> int:
    """Send posts that name something tradable, one message each, within a daily limit of their own."""
    wanted = [m for m in MARKETS if m in settings.monitor.x_alert_markets]
    with sessions() as session:
        room = settings.monitor.x_alerts_per_day - session.scalar(select(func.count()).where(XPost.told_at >= new_york_day(now)))
        fresh = session.scalars(select(XPost).where(XPost.posted_at > now - FRESH, XPost.told_at.is_(None)).order_by(XPost.posted_at)).all()
        ids = [p.id for p in fresh if any(x["market"] in wanted for x in p.links)]
    for post_id in ids[:max(0, room)]:
        with sessions.begin() as session:
            post = session.get_one(XPost, post_id, with_for_update=True)
            send(message(post, session.scalar(select(Evidence.url).where(Evidence.id == post.evidence_id))))
            post.told_at = now
    return len(ids[:max(0, room)])
