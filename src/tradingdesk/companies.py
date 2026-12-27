"""The company map: who supplies whom, who buys from whom, each tie with a source and a date."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from rapidfuzz import fuzz
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, Client, run_agent
from .config import Settings
from .evidence import normalize
from .records import CompanyMapReport, Relation
from .tables import AgentRun, Asset, ChainLink, CompanyRelation, Evidence

SUFFIXES = re.compile(r"\b(incorporated|inc|corporation|corp|company|co|limited|ltd|llc|plc|lp|ag|sa|nv|se|"
                      r"holdings?|group|class [a-c]|common stock|the)\b")
# Where annual reports name customers and suppliers.
TIES = re.compile(
    r"\d+(\.\d+)?\s*%\s+(or more\s+)?of\s+(our|the company.s|its|total|net|consolidated)[^.]{0,40}(revenue|sales)"
    r"|(major|principal|significant|largest) (customer|supplier)|customer concentration"
    r"|(sole|single|limited number of)[- ](source|supplier)|raw materials?|contract manufacturer", re.I)
AROUND = 500


def company_key(name: str) -> str:
    plain = re.sub(r"[^\w\s]", "", normalize(name).lower().replace("&", " and "))
    return " ".join(SUFFIXES.sub(" ", plain).split()) or plain.strip()


class TickerCheck:
    """Accepts a ticker only if it is listed and its registered name resembles the company's."""

    def __init__(self, session: Session, known_as: dict[str, list[str]] | None = None):
        self.names = dict(session.execute(select(Asset.symbol, Asset.name)).all())
        self.known_as = {symbol: {company_key(n) for n in names} for symbol, names in (known_as or {}).items()}
        self.rejected: list[str] = []
        self._symbols: dict[str, list[str]] = {}
        for symbol, name in self.names.items():
            if name:
                self._symbols.setdefault(company_key(name), []).append(symbol)

    def __call__(self, ticker: str | None, company: str) -> str | None:
        if not ticker:
            return None
        symbol = ticker.upper().lstrip("$").replace("-", ".")
        name = self.names.get(symbol)
        if symbol in self.names and (
                name is None or company_key(company) in self.known_as.get(symbol, ()) or fuzz.token_set_ratio(company_key(company), company_key(name)) >= 60):
            return symbol
        self.rejected.append(f"{ticker[:12]} for {company}" + (f" (it belongs to {name})" if name else " (not listed)"))
        return None


    def find(self, company: str) -> str | None:
        """The ticker of a company given without one: only on an exact name that a single stock has."""
        key = company_key(company)
        if found := [s for s, names in self.known_as.items() if key in names and s in self.names]:
            return found[0]
        found = self._symbols.get(key, [])
        return found[0] if len(found) == 1 else None


def states(number: float, quotes: Iterable[str]) -> bool:
    """Whether one of the quotes contains this number."""
    return any(abs(float(found) - number) < 0.051
               for quote in quotes for found in re.findall(r"\d+(?:\.\d+)?", quote.replace(",", "")))


def save_relations(session: Session, relations: Sequence[Relation], check: TickerCheck, run_id: int,
                   moment: datetime) -> int:
    """Store each supported tie once per source. Social posts never get here, so quotes can be kept."""
    published = dict(session.execute(select(Evidence.id, Evidence.published_at).where(
        Evidence.id.in_({c.evidence_id for r in relations for c in r.claims}))).all())
    rows = [dict(
        run_id=run_id, evidence_id=claim.evidence_id, company=r.company, company_key=company_key(r.company),
        ticker=check(r.ticker, r.company), relation=r.relation, other=r.other, other_key=company_key(r.other),
        other_ticker=check(r.other_ticker, r.other), quote=claim.quote,
        revenue_pct=r.revenue_pct if r.revenue_pct is not None and states(r.revenue_pct, [claim.quote]) else None,
        source_date=published[claim.evidence_id], first_seen_at=moment) for r in relations for claim in r.claims]
    if not rows:
        return 0
    return len(session.scalars(insert(CompanyRelation).values(rows).on_conflict_do_nothing()
                               .returning(CompanyRelation.id)).all())


def known_ties(session: Session, tickers: Iterable[str], names: Iterable[str], as_of: datetime,
               limit: int) -> list[dict]:
    """The latest source for each tie within two steps of the given companies."""
    symbols, keys, found = set(tickers), {company_key(n) for n in names}, []
    for _ in range(2):
        found = session.scalars(
            select(CompanyRelation).where(CompanyRelation.first_seen_at <= as_of, or_(
                CompanyRelation.ticker.in_(symbols), CompanyRelation.other_ticker.in_(symbols),
                CompanyRelation.company_key.in_(keys), CompanyRelation.other_key.in_(keys)))
            .order_by(CompanyRelation.source_date.desc().nulls_last(), CompanyRelation.id.desc())).all()
        symbols |= {t for r in found for t in (r.ticker, r.other_ticker) if t}
        keys |= {k for r in found for k in (r.company_key, r.other_key)}
    ties = {}
    for r in found:
        ties.setdefault((r.company_key, r.relation, r.other_key), {
            "company": r.company, "ticker": r.ticker, "relation": r.relation, "other": r.other,
            "other_ticker": r.other_ticker, "revenue_pct": r.revenue_pct,
            "source_date": r.source_date and r.source_date.date().isoformat()})
    return list(ties.values())[:limit]


def chain_tickers(session: Session, settings: Settings, as_of: datetime) -> list[str]:
    """The watchlist, then companies that a theme led to in the past 30 days, newest first."""
    recent = session.scalars(
        select(ChainLink.ticker).where(ChainLink.ticker.is_not(None), ChainLink.created_at <= as_of,
                                       ChainLink.created_at > as_of - timedelta(days=30))
        .group_by(ChainLink.ticker).order_by(func.max(ChainLink.created_at).desc(), ChainLink.ticker))
    return list(dict.fromkeys([*settings.watchlist, *recent]))


# --- reading annual reports


@dataclass
class FilingResult:
    read: int = 0
    unusable: int = 0
    ties: int = 0
    dropped: int = 0
    cost_usd: Decimal = Decimal(0)


def passages(text: str, limit: int, pattern: re.Pattern = TIES) -> str:
    """The parts of a report around the given words, by default those about customers and suppliers."""
    spans: list[list[int]] = []
    for match in pattern.finditer(text):
        start, end = max(0, match.start() - AROUND), match.end() + AROUND
        if spans and start <= spans[-1][1]:
            spans[-1][1] = end
        else:
            spans.append([start, end])
    # Passages that give a percentage say the most, so they come first when there is too much.
    parts = sorted((text[a:b] for a, b in spans), key=lambda p: "%" not in p)
    return "\n\n[...]\n\n".join(parts)[:limit]


def unread_reports(session: Session, tickers: Sequence[str], as_of: datetime) -> list[Evidence]:
    """The latest annual report of each company, unless it was read before."""
    done = select(func.unnest(AgentRun.input_evidence_ids)).where(
        AgentRun.agent == "company_map", or_(AgentRun.status == "succeeded", AgentRun.bad_reply))
    found = session.scalars(select(Evidence).where(
        Evidence.source == "sec_filings", Evidence.title.like("%: 10-K"), Evidence.first_seen_at <= as_of,
        Evidence.tickers.overlap([t.replace(".", "-") for t in tickers]))
        .order_by(Evidence.published_at.desc())).all()
    latest = {tuple(e.tickers): e for e in reversed(found)}
    read = set(session.scalars(done))
    order = {t.replace(".", "-"): i for i, t in enumerate(tickers)}
    return sorted((e for e in latest.values() if e.id not in read),
                  key=lambda e: min(order.get(t, len(order)) for t in e.tickers))


def read_reports(sessions: sessionmaker[Session], settings: Settings, client: Client, *,
                 as_of: datetime) -> FilingResult:
    """Add the customers and suppliers named in annual reports to the map, a few reports at a time."""
    result = FilingResult()
    with sessions() as session:
        reports = unread_reports(session, chain_tickers(session, settings, as_of), as_of)
        session.expunge_all()
    for report in reports[:settings.chains.filings_per_day]:
        shown = passages(report.text, settings.chains.filing_chars) or report.text[:settings.chains.filing_chars]
        try:
            reply = run_agent(sessions, settings, client, "company_map", CompanyMapReport,
                              inputs={"company": report.author, "tickers": report.tickers},
                              evidence_ids=[report.id], excerpts={report.id: shown}, as_of=as_of)
        except BadReply as e:
            result.unusable += 1
            result.cost_usd += e.cost_usd
            continue
        with sessions.begin() as session:
            result.ties += save_relations(session, reply.output.relations, TickerCheck(session),
                                          reply.run_id, as_of)
        result.read += 1
        result.dropped += len(reply.dropped_claims)
        result.cost_usd += reply.cost_usd
    return result
