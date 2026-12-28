"""SEC EDGAR: when companies reported results, what their insiders traded and who owns more than 5%.

For the app only. The filings are public domain. Large owners are read from December 2024 on, when the SEC
began to take these forms as data instead of text.
Docs: https://www.sec.gov/search-filings/edgar-application-programming-interfaces
"""

from datetime import date, datetime, timedelta

from lxml import etree
from sqlalchemy import select

from ..companies import chain_tickers
from ..http import Http, SourceError
from ..tables import CompanyCode, CompanyEvent
from ..watching import followed
from .base import Context, collector
from .sec import _http, _tickers

INSIDERS, OWNERS = ("4", "4/A"), ("SCHEDULE 13G", "SCHEDULE 13G/A", "SCHEDULE 13D", "SCHEDULE 13D/A")
RESULTS = "2.02"  # the item of an 8-K that announces results
RESULTS_BACK, TRADES_BACK = timedelta(days=3 * 366), timedelta(days=366)
READ_PER_KIND = 80  # filings of one company in one run, newest first. The next run reads on


@collector("sec_events", "sec_user_agent")
def events(ctx: Context) -> None:
    with ctx.sessions() as session:
        tickers = list(dict.fromkeys([*followed(session), *chain_tickers(session, ctx.settings, ctx.now)]))
        known = set(session.execute(select(CompanyEvent.ticker, CompanyEvent.accession)
                                    .where(CompanyEvent.ticker.in_(tickers))))
    if not tickers:
        return
    http, broken = _http(ctx), []
    companies = {t: cik for cik, names in _tickers(http).items() for t in names}
    for ticker in tickers:
        cik = companies.get(ticker.replace(".", "-"))
        if cik is None:  # funds, and companies that don't report to the SEC
            continue
        filed = http.json(f"https://data.sec.gov/submissions/CIK{cik:010}.json")
        recent = filed["filings"]["recent"]
        if filed.get("sic", "").isdecimal():
            ctx.save_rows(CompanyCode, [dict(ticker=ticker, code=int(filed["sic"]), title=filed.get("sicDescription") or "", first_seen_at=ctx.now)])
        left = {"insider": READ_PER_KIND, "owner": READ_PER_KIND}
        for accession, form, accepted, items, document in zip(*(recent[k] for k in (
                "accessionNumber", "form", "acceptanceDateTime", "items", "primaryDocument"))):  # newest first
            at = datetime.fromisoformat(accepted)
            if (ticker, accession) in known:
                continue
            if form == "8-K" and RESULTS in items.split(",") and at > ctx.now - RESULTS_BACK:
                kind, data = "results", {}
            elif form in INSIDERS and at > ctx.now - TRADES_BACK and left["insider"]:
                left["insider"] -= 1
                kind, data = _read(http, cik, accession, document, "insider", insider, broken)
            elif form in OWNERS and left["owner"]:
                left["owner"] -= 1
                kind, data = _read(http, cik, accession, document, "owner", owner, broken)
            else:
                continue
            if kind:
                ctx.save_rows(CompanyEvent, [dict(ticker=ticker, cik=cik, accession=accession, kind=kind, form=form,
                                                  filed_at=at, data=data, **ctx.seen(at))])
    if broken:
        ctx.warning = f"{len(broken)} filings could not be read, such as {broken[0]}"


def _read(http: Http, cik: int, accession: str, document: str, kind: str, parse, broken: list[str]) -> tuple[str | None, dict]:
    """The filing's data, or kind "other" if it is about another company, whose shares this one owns."""
    # The listed document is a page for people. The data has the same name without the folder.
    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{document.rsplit('/', 1)[-1]}"
    try:
        root = etree.fromstring(http.get(url).content, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))
        issuer = int(_text(root, "issuerCik") or _text(root, "issuerCIK"))
        return (kind, parse(root)) if issuer == cik else ("other", {})
    except (etree.XMLSyntaxError, TypeError, ValueError):
        broken.append(accession)
        return None, {}
    except SourceError as e:
        if "status 404" not in str(e):
            raise
        broken.append(accession)
        return None, {}


def _all(node, name: str) -> list:
    return node.findall(f".//{{*}}{name}")


def _text(node, name: str) -> str | None:
    """The text of the first element with this name, which may be wrapped in a <value>."""
    for found in _all(node, name):
        value = found.find("{*}value")
        words = (found if value is None else value).text
        if words and words.strip():
            return words.strip()
    return None


def _number(node, name: str) -> float | None:
    words = _text(node, name)
    return None if words is None else float(words.replace(",", ""))


def insider(root) -> dict:
    """Trades in the shares themselves. Options and stock units are left out."""
    person = _all(root, "reportingOwner")[0]
    yes = ("1", "true")
    role = _text(person, "officerTitle") or ("Director" if _text(person, "isDirector") in yes else
                                             "Owner of more than 10%" if _text(person, "isTenPercentOwner") in yes else None)
    return {"name": _text(person, "rptOwnerName"), "role": role, "plan": _text(root, "aff10b5One") in yes, "trades": [
        {"day": date.fromisoformat(_text(t, "transactionDate")[:10]).isoformat(), "code": _text(t, "transactionCode"),
         "got": _text(t, "transactionAcquiredDisposedCode") == "A", "shares": _number(t, "transactionShares"),
         "price": _number(t, "transactionPricePerShare"), "left": _number(t, "sharesOwnedFollowingTransaction")}
        for t in _all(root, "nonDerivativeTransaction")]}


def owner(root) -> dict:
    """Who owns the most of those who file together, since they usually count the same shares."""
    people = _all(root, "coverPageHeaderReportingPersonDetails") or _all(root, "reportingPersonInfo")
    found = [{"name": _text(p, "reportingPersonName"), "percent": _number(p, "classPercent") if _all(p, "classPercent") else _number(p, "percentOfClass"),
              "shares": _number(p, "reportingPersonBeneficiallyOwnedAggregateNumberOfShares") or _number(p, "aggregateAmountOwned")}
             for p in people]
    most = max((f for f in found if f["name"] and f["percent"] is not None), key=lambda f: f["percent"], default=None)
    if most is None:
        raise ValueError("no owner")
    happened = _text(root, "eventDateRequiresFilingThisStatement") or _text(root, "dateOfEvent")
    return {**most, "day": datetime.strptime(happened, "%m/%d/%Y").date().isoformat(), "active": bool(_all(root, "percentOfClass"))}
