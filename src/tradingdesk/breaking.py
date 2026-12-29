"""Breaking news: plain rules drop most items, Claude reads the rest, and code confirms them and alerts the owner.

Nothing here trades, and no other agent reads its results. Confirmed means that an official source says so, or that two
outlets report it in their own words. Posts on X never confirm anything and never reach Claude.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit

from rapidfuzz import fuzz
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, Client, run_agent
from .budget import NEW_YORK
from .companies import TickerCheck, company_key
from .config import Settings
from .records import BreakingItem, BreakingReport
from .tables import Asset, Bar, BreakingEvent, BreakingRead, Evidence, TradingHalt
from .triage import FOR_THE_APP
from .watching import followed

OFFICIAL = ("filing", "macro")
STOCKS = ("CS", "ADRC")  # common stock, and foreign companies listed in the US
PRINTED_LATER = ("federal_register",)  # a day or more after the decision
SAME_WORDS = 85  # from this likeness on, two titles are one report on two sites
LONGEST_NAME = 4  # words
SITE_WORDS, TITLE_WORDS = 5, 4  # after a dash, so few words following this many are the site's name
ALERT_FROM = 3    # importance
ALERT_FROM_FOLLOWED = 2
KEPT_FROM = 2
TYPES = {"takeover": "Takeover", "results": "Results", "outlook": "Outlook changed", "contract": "Contract or order", "regulator": "Regulator's decision",
         "legal": "Court or investigation", "product": "Product", "money_trouble": "Money trouble", "leadership": "Change at the top",
         "security_incident": "Cyberattack or breach", "supply": "Supply", "policy": "Government policy", "other": "Other"}
EFFECT = {"bullish": "Should help", "bearish": "Should hurt", "unclear": "Could go either way for"}


class NotReady(RuntimeError):
    """The monitor lacks data that another collector brings."""


# --- which companies a text is about


def stocks(session: Session, settings: Settings, now: datetime) -> set[str]:
    """Stocks that trade enough for the news to matter, and those the owner follows."""
    days = session.scalars(select(Bar.start).where(Bar.symbol == "SPY", Bar.timeframe == "1Day", Bar.first_seen_at <= now)
                           .order_by(Bar.start.desc()).limit(5)).all()
    config = settings.monitor
    traded = set(session.scalars(
        select(Bar.symbol).join(Asset, Asset.symbol == Bar.symbol)
        .where(Bar.timeframe == "1Day", Bar.start.in_(days), Asset.kind.in_(STOCKS)).group_by(Bar.symbol)
        .having(func.avg(Bar.close * Bar.volume) >= config.min_dollar_volume, func.avg(Bar.close) >= config.min_price)))
    if not traded:
        raise NotReady("no prices or list of stocks yet: run `desk collect massive_tickers` and `desk collect massive_prices`")
    return traded | set(followed(session)) | set(settings.watchlist)


class Names:
    """Finds listed companies in a title by their names. It can be wrong, so Claude and `TickerCheck` judge again."""

    def __init__(self, session: Session, settings: Settings, wanted: set[str]):
        self.stocks, self._tickers, self._common, self._called = wanted, {}, set(settings.monitor.common_names), {}
        for symbol, name in session.execute(select(Asset.symbol, Asset.name).where(Asset.symbol.in_(wanted | set(settings.benchmarks)))):
            self._called[symbol] = name or symbol
            if symbol not in wanted:
                continue
            for known in (name, *settings.known_as.get(symbol, ())):
                key = company_key(known or "")
                if len(key) > 3 and not key.isdigit():
                    self._tickers.setdefault(key, symbol)

    def name(self, symbol: str) -> str:
        return self._called.get(symbol, symbol)

    def find(self, title: str, *, common: bool = True) -> list[str]:
        """`common=False` leaves out names that are also ordinary words, whatever the capitals."""
        words = re.findall(r"[\w&.\-]+", re.sub(r"['\u2019]s\b", "", title))
        long = [w for w in words if len(w) > 3]
        every_word = sum(w[0].isupper() for w in long) > 0.7 * len(long)  # so a capital letter says nothing
        found, i = [], 0
        while i < len(words):
            for size in range(min(LONGEST_NAME, len(words) - i), 0, -1):
                part = words[i:i + size]
                if part[0][0].isupper() or part[0][0].isdigit():  # a name, where "target" is not Target
                    key = company_key(" ".join(part))
                    if (symbol := self._tickers.get(key)) and not (key in self._common and (every_word or not common)):
                        found.append(symbol)
                        i += size - 1
                        break
            i += 1
        return list(dict.fromkeys(found))


def without_site(title: str) -> str:
    """The title without the name of the news site at its end. Otherwise "Cedar News" is taken for News Corp."""
    title = re.split(r"\s\|+\s", title)[0]
    while (found := re.fullmatch(r"(.+\S)\s[\u2013\u2014-]\s(.+)", title, re.S)) and len(found[2].split()) <= SITE_WORDS and len(found[1].split()) >= TITLE_WORDS:
        title = found[1]
    return title


def title_pattern(words: Iterable[str]) -> re.Pattern:
    parts = (re.escape(w.removesuffix("*")) + (r"\w*" if w.endswith("*") else "") for w in words)
    return re.compile(r"\b(?:" + "|".join(parts) + r")\b", re.I)


# --- the rules, which cost nothing


def excerpt(evidence: Evidence, limit: int) -> str:
    """What to show of a filing: from its first item on, past the cover page, and the start of its press release."""
    if evidence.kind != "filing":
        return evidence.text[:limit]
    main, _, attached = evidence.text.partition("\n\n[EX-99")
    item = re.search(r"\bItem\s+\d\.\d\d", main, re.I)
    main = main[item.start() if item else 0:]
    shown = main[:limit // 2 if attached else limit]
    return shown + ("\n\n[...]\n\n" + attached[:limit - len(shown)] if attached else "")


def why_not(evidence: Evidence, settings: Settings, now: datetime, wanted: set[str], names: Names, words: re.Pattern,
            settled: set[str]) -> str | None:
    """Why an item goes no further, or None if Claude should read it. `settled` are tickers with important, confirmed news."""
    config = settings.monitor
    tickers = {t.replace("-", ".") for t in evidence.tickers}
    if evidence.kind == "social":
        return "a post on X, which is only shown"
    if evidence.published_at and evidence.published_at < now - timedelta(hours=config.max_age_hours):
        return "published too long ago"
    if evidence.duplicate_of:
        return "a near copy"
    if evidence.source in PRINTED_LATER:
        return "decided days earlier"
    if any(phrase.lower() in evidence.title.lower() for phrase in settings.triage.skip_titles):
        return "routine or advertising"
    if evidence.kind == "filing":
        if ": 8-K" not in evidence.title:
            return "a regular report"
        if not tickers & wanted:
            return "a company that hardly trades"
        if any(kind.lower() in evidence.title.lower() for kind in config.filing_items):
            return None
        return None if words.search(excerpt(evidence, config.text_chars)) else "a routine filing"
    if evidence.kind == "news":
        if not words.search(evidence.title):
            return "none of the words for breaking news"
        about = (tickers & wanted) or set(names.find(without_site(evidence.title)))
        if not about:
            return "no company that trades enough"
        if about <= settled:
            return "news you already have"
    return None


def waiting(session: Session, settings: Settings, now: datetime) -> Sequence[Evidence]:
    """What arrived lately and has not been looked at, newest first."""
    return session.scalars(select(Evidence).where(
        Evidence.first_seen_at > now - timedelta(hours=settings.monitor.max_age_hours), Evidence.first_seen_at <= now,
        Evidence.backfilled.is_(False), Evidence.withdrawn_at.is_(None), Evidence.source.not_in((*FOR_THE_APP, "world_events")),
        Evidence.kind.in_(("news", *OFFICIAL)) | (Evidence.source == "x_breaking"),
        ~select(BreakingRead.id).where(BreakingRead.evidence_id == Evidence.id).exists())
        .order_by(Evidence.first_seen_at.desc(), Evidence.id.desc())).all()


def sift(sessions: sessionmaker[Session], settings: Settings, now: datetime) -> list[int]:
    """Apply the rules to everything waiting, and return what is left for Claude, newest first."""
    with sessions.begin() as session:
        items = waiting(session, settings, now)
        if not items:
            return []
        wanted = stocks(session, settings, now)
        names, words = Names(session, settings, wanted), title_pattern(settings.monitor.words)
        settled = set(session.scalars(select(BreakingEvent.ticker).where(
            BreakingEvent.importance >= ALERT_FROM,
            BreakingEvent.confirmed_at > now - timedelta(hours=settings.monitor.max_age_hours))))
        left = []
        for item in items:
            if reason := why_not(item, settings, now, wanted, names, words, settled):
                _mark(session, [item.id], now, dropped=reason)
            else:
                left.append(item.id)
        return left


def _mark(session: Session, ids: Iterable[int], now: datetime, **fields) -> None:
    session.execute(insert(BreakingRead).values([dict(evidence_id=i, read_at=now, **fields) for i in ids]).on_conflict_do_nothing())


def new_york_day(now: datetime) -> datetime:
    """When this day began in New York."""
    return datetime.combine(now.astimezone(NEW_YORK).date(), time(), NEW_YORK)


def read_today(session: Session, now: datetime) -> int:
    return session.scalar(select(func.count()).where(BreakingRead.run_id.is_not(None), BreakingRead.read_at >= new_york_day(now)))


# --- what Claude reads


@dataclass
class ReadResult:
    read: int = 0
    unusable: int = 0
    events: list[int] = field(default_factory=list)
    over_limit: int = 0  # left out because the day's limit was reached


def read(sessions: sessionmaker[Session], settings: Settings, client: Client, ids: Sequence[int], *,
         clock: Callable[[], datetime]) -> ReadResult:
    """Have Claude read these items, a few at a time. Raises on a budget stop or a failed call, keeping what was done."""
    result, size = ReadResult(), settings.monitor.batch_size
    with sessions() as session:
        room = max(0, settings.monitor.items_per_day - read_today(session, clock()))
    result.over_limit = len(ids[room:])
    if result.over_limit:
        with sessions.begin() as session:
            _mark(session, ids[room:], clock(), dropped="over the day's limit")
    for start in range(0, len(ids[:room]), size):
        _read(sessions, settings, client, list(ids[:room][start:start + size]), clock, result)
    return result


def _read(sessions, settings: Settings, client: Client, ids: list[int], clock, result: ReadResult) -> None:
    def complete(report: BreakingReport) -> None:
        if sorted(i.evidence_id for i in report.items) != sorted(ids):
            raise ValueError("the reply does not have exactly one entry per item")

    with sessions() as session:
        items = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_(ids)))}
        session.expunge_all()
    shown = {i: excerpt(e, settings.monitor.text_chars) for i, e in items.items()}
    try:
        reply = run_agent(sessions, settings, client, "breaking", BreakingReport, evidence_ids=ids, as_of=clock(),
                          inputs={"funds": settings.benchmarks, "source_tickers": {str(i): e.tickers[:10] for i, e in items.items() if e.tickers}},
                          text_chars=settings.monitor.text_chars, excerpts=shown, check=complete)
    except BadReply as e:
        if len(ids) > 1:  # one odd item can spoil a batch
            for one in ids:
                _read(sessions, settings, client, [one], clock, result)
            return
        with sessions.begin() as session:
            _mark(session, ids, clock(), run_id=e.run_id, dropped="Claude gave no usable answer")
        result.unusable += 1
        return
    now = clock()
    with sessions.begin() as session:
        check = TickerCheck(session, settings.known_as)
        for item in reply.output.items:
            evidence, companies, reason = items[item.evidence_id], [], None
            claims = [c for c in item.claims if c.evidence_id == item.evidence_id]
            if not claims:
                reason = "no quote held up"
            elif not item.is_new or item.manipulation_risk == "high":
                reason = "not new" if not item.is_new else "looks like promotion"
            else:
                companies = _companies(item, check, settings)
                if not companies:
                    reason = "no listed company"
                elif item.importance < KEPT_FROM:
                    reason = "not important"
            _mark(session, [item.evidence_id], now, run_id=reply.run_id, dropped=reason, companies=companies)
            if reason is None:
                saying = item.model_copy(update={"claims": claims, "headline": headline_of(item.headline, claims, evidence.title)})
                result.events += [_event(session, settings, saying, c, evidence, now) for c in companies]
            result.read += 1


def _companies(item: BreakingItem, check: TickerCheck, settings: Settings) -> list[dict]:
    found = {}
    for c in item.companies[:3]:
        ticker = c.ticker.upper().lstrip("$")
        symbol = ticker if ticker in settings.benchmarks else check(c.ticker, c.company) or check.find(c.company)
        if symbol:
            found.setdefault(symbol, {"ticker": symbol, "direction": c.direction})
    return list(found.values())


def headline_of(said: str, claims, title: str) -> str:
    """Claude's sentence, unless it has a number that none of its quotes has. Then the source's own title."""
    def numbers(text: str) -> set[str]:
        return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}
    quoted = set().union(*(numbers(c.quote) for c in claims)) | numbers(title)
    return said.strip() if numbers(said) <= quoted else title


# --- events


def _event(session: Session, settings: Settings, item: BreakingItem, about: dict, evidence: Evidence, now: datetime) -> int:
    """Add the report to the event it belongs to, or start a new one."""
    event = session.scalars(select(BreakingEvent).where(
        BreakingEvent.ticker == about["ticker"], BreakingEvent.direction == about["direction"], BreakingEvent.event_type == item.event_type,
        BreakingEvent.made_at > now - timedelta(hours=settings.monitor.same_event_hours)).order_by(BreakingEvent.id.desc()).limit(1)).first()
    if event is None:
        event = BreakingEvent(ticker=about["ticker"], direction=about["direction"], event_type=item.event_type, importance=item.importance,
                              headline=item.headline, claims=[c.model_dump() for c in item.claims], evidence_ids=[], made_at=now)
        session.add(event)
    if evidence.id not in event.evidence_ids:
        event.evidence_ids = [*event.evidence_ids, evidence.id]
    event.importance = max(event.importance, item.importance)
    if event.confirmed_at is None:
        reports = session.scalars(select(Evidence).where(Evidence.id.in_(event.evidence_ids))).all()
        event.confirmed_by = confirmed_by(reports)
        event.confirmed_at = now if event.confirmed_by else None
    session.flush()
    return event.id


def confirmed_by(reports: Sequence[Evidence]) -> str | None:
    if any(e.kind in OFFICIAL for e in reports):
        return "official"
    own: list[tuple[str, str]] = []  # outlets that wrote their own report
    for e in reports:
        site = (e.author or urlsplit(e.url or "").hostname or e.source).lower().removeprefix("www.")
        title = re.split(r"\s[|\u2013\u2014-]\s", e.title)[0].lower()
        if not any(site == other or fuzz.token_set_ratio(title, said) >= SAME_WORDS for other, said in own):
            own.append((site, title))
    return "outlets" if len(own) >= 2 else None


# --- telling the owner


# Nasdaq's codes: https://www.nasdaqtrader.com/Trader.aspx?id=TradeHaltCodes
HALT_REASONS = {"M1": "for a change to the shares, such as a split", "H11": "by order of a regulator",
                "T1": "for news to come", "T2": "while its news was coming out", "T12": "because an exchange asked it for information",
                "LUDP": "after a sharp move", "LUDS": "after a sharp move", "T5": "after a sharp move", "H10": "by order of the SEC"}


def halts(session: Session, tickers: Iterable[str], since: datetime) -> dict[str, TradingHalt]:
    """The latest halt of each stock."""
    return {h.symbol: h for h in session.scalars(select(TradingHalt).where(
        TradingHalt.symbol.in_(set(tickers)), TradingHalt.halted_at >= since).order_by(TradingHalt.halted_at))}


def worth_an_alert(event: BreakingEvent, mine: set[str]) -> bool:
    if event.ticker in mine:
        return event.importance >= ALERT_FROM_FOLLOWED
    return event.importance >= ALERT_FROM and event.direction != "unclear"


def message(event: BreakingEvent, name: str, reports: Sequence[Evidence], halt: TradingHalt | None) -> str:
    first = next((e for e in reports if e.kind in OFFICIAL), reports[0])
    said = f"{first.published_at.astimezone(NEW_YORK):%b %d, %H:%M} New York time" if first.published_at else "time unknown"
    source = "an SEC filing" if first.kind == "filing" else "an official announcement" if first.kind == "macro" else \
        f"{len(reports)} news reports"
    lines = [f"{EFFECT[event.direction]} {name} ({event.ticker})", event.headline, f"{TYPES[event.event_type]}, from {source}, {said}"]
    if halt:
        lines.append(f"Trading was stopped at {halt.halted_at.astimezone(NEW_YORK):%H:%M} {HALT_REASONS.get(halt.reason, f'(code {halt.reason})')}")
    return "\n".join([*lines, *([first.url] if first.url else []), "The price may have moved already. This is no advice."])


def tell(sessions: sessionmaker[Session], settings: Settings, send: Callable[[str], None], now: datetime) -> int:
    """Send confirmed events that matter and were not told yet, one message each, within the day's limit."""
    told = 0
    fresh = now - timedelta(hours=settings.monitor.max_age_hours)
    with sessions() as session:
        mine = set(followed(session)) | set(settings.watchlist)
        room = settings.monitor.alerts_per_day - session.scalar(select(func.count()).where(BreakingEvent.told_at >= new_york_day(now)))
        ids = [e.id for e in session.scalars(select(BreakingEvent).where(
            BreakingEvent.confirmed_at > fresh, BreakingEvent.told_at.is_(None)).order_by(BreakingEvent.importance.desc(), BreakingEvent.id))
            if worth_an_alert(e, mine)]
    for event_id in ids[:max(0, room)]:
        with sessions.begin() as session:
            event = session.get_one(BreakingEvent, event_id, with_for_update=True)
            reports = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_(event.evidence_ids)))}
            name = session.scalar(select(Asset.name).where(Asset.symbol == event.ticker)) or event.ticker
            halt = halts(session, [event.ticker], event.made_at - timedelta(hours=settings.monitor.max_age_hours)).get(event.ticker)
            # Sent before the time is stored, so a failed message is tried again.
            send(message(event, name, [reports[i] for i in event.evidence_ids if i in reports], halt))
            event.told_at = now
        told += 1
    return told


def today(session: Session, now: datetime) -> tuple[int, int, Counter]:
    """How many items came in today, how many Claude read, and why the rest were dropped."""
    rows = session.execute(select(BreakingRead.dropped, BreakingRead.run_id.is_not(None), func.count()).where(
        BreakingRead.read_at >= new_york_day(now)).group_by(BreakingRead.dropped, BreakingRead.run_id.is_not(None))).all()
    reasons = Counter()
    for reason, by_claude, count in rows:
        if reason and not by_claude:
            reasons[reason] += count
    return sum(r[2] for r in rows), sum(r[2] for r in rows if r[1]), reasons
