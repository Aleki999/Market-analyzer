"""SEC EDGAR: new filings from every company, and reported figures for companies we follow.

Docs: https://www.sec.gov/search-filings/edgar-application-programming-interfaces
Fair access: at most 10 requests a second, with a user agent that names a contact.
"""

import re
from datetime import datetime, timedelta

import feedparser

from ..budget import NEW_YORK
from ..http import Http, SourceError
from ..companies import chain_tickers
from ..triage import followed_tickers
from .base import Context, collector, html_to_text, new_york

FORMS = ("8-K", "10-Q", "10-K", "S-1")
PAGE = 100
MAX_PAGES = 30
CONCEPTS = (
    "EntityCommonStockSharesOutstanding",
    "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "GrossProfit",
    "OperatingIncomeLoss", "NetIncomeLoss", "NetCashProvidedByUsedInOperatingActivities",
    "PaymentsToAcquirePropertyPlantAndEquipment", "CashAndCashEquivalentsAtCarryingValue",
    "LongTermDebt", "StockholdersEquity", "InventoryNet",
)


def _http(ctx: Context) -> Http:
    return ctx.make_http(min_interval=0.15, headers={"User-Agent": ctx.env.sec_user_agent})


def _tickers(http: Http) -> dict[int, list[str]]:
    by_company: dict[int, list[str]] = {}
    for row in http.json("https://www.sec.gov/files/company_tickers.json").values():
        by_company.setdefault(row["cik_str"], []).append(row["ticker"])
    return by_company


@collector("sec_filings", "sec_user_agent")
def filings(ctx: Context) -> None:
    http = _http(ctx)
    tickers = _tickers(http)
    # The live list only covers the last few days, so older history comes from the daily indexes.
    old = ctx.now - ctx.since > timedelta(days=2)
    for accession, cik in dict(_from_indexes(ctx, http) if old else _latest(ctx, http)).items():
        if not ctx.has_evidence(accession):
            _save_filing(ctx, http, accession, cik, tickers)


def _latest(ctx: Context, http: Http):
    for form in FORMS:
        for page in range(MAX_PAGES):
            feed = feedparser.parse(http.get("https://www.sec.gov/cgi-bin/browse-edgar", params={
                "action": "getcurrent", "type": form, "owner": "include", "output": "atom",
                "count": PAGE, "start": page * PAGE}).content)
            if feed.bozo and not feed.entries:
                raise SourceError(f"SEC list of {form} filings could not be read")
            for entry in feed.entries:
                if entry.tags[0].term.removesuffix("/A") in FORMS:
                    found = re.search(r"/data/(\d+)/\d+/([\d-]{20})-index", entry.link)
                    yield found[2], int(found[1])
            if len(feed.entries) < PAGE or datetime.fromisoformat(feed.entries[-1].updated) < ctx.since:
                break
        else:
            raise SourceError(f"more than {MAX_PAGES * PAGE} new {form} filings; use --since to catch up")


def _from_indexes(ctx: Context, http: Http):
    day = ctx.since.astimezone(NEW_YORK).date()
    while day <= ctx.now.astimezone(NEW_YORK).date():
        folder = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{(day.month + 2) // 3}"
        if day.weekday() < 5:
            listing = {f["name"] for f in http.json(f"{folder}/index.json")["directory"]["item"]}
            name = f"master.{day:%Y%m%d}.idx"
            if name in listing:  # absent on holidays, and until the evening of the day itself
                for line in http.get(f"{folder}/{name}").text.splitlines():
                    parts = line.split("|")
                    if len(parts) == 5 and parts[2].removesuffix("/A") in FORMS:
                        yield parts[4].rsplit("/", 1)[1].removesuffix(".txt"), int(parts[0])
        day += timedelta(days=1)


def _save_filing(ctx: Context, http: Http, accession: str, cik: int, tickers: dict) -> None:
    # The full submission lists the main document first, then exhibits, then images and data.
    # An 8-K's news is usually in exhibit 99, so read on to the first attachment that isn't text.
    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}.txt"
    skip = re.compile(rb"<TYPE>(GRAPHIC|EX-101|XML|ZIP|JSON|EXCEL|EX-104)")
    raw = http.get(url, stop=lambda tail: bool(skip.search(tail))).content.decode(errors="replace")

    def header(label: str) -> str:
        found = re.search(rf"^\s*{label}:?\s*(.+)$", raw, re.M)
        if not found:
            raise SourceError(f"{accession}: no {label} in the filing header")
        return found[1].strip()

    accepted = datetime.strptime(header("<ACCEPTANCE-DATETIME>"), "%Y%m%d%H%M%S").replace(tzinfo=NEW_YORK)
    form, company = header("CONFORMED SUBMISSION TYPE"), header("COMPANY CONFORMED NAME")
    parts = []
    for document in raw.split("<DOCUMENT>")[1:]:
        kind = re.search(r"<TYPE>(\S+)", document)[1]
        if parts and not (form.startswith("8-K") and kind.startswith("EX-99")):
            continue
        body = re.search(r"<TEXT>(.*?)(?:</TEXT>|\Z)", document, re.S)
        if body:
            parts.append(f"[{kind}]\n{html_to_text(body[1])}")
    items = re.findall(r"^ITEM INFORMATION:\s*(.+)$", raw, re.M)
    ctx.save_evidence(
        source="sec_filings", kind="filing", external_id=accession, author=company,
        url=f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}-index.html",
        title=f"{company}: {form}" + (f" ({'; '.join(i.strip() for i in items)})" if items else ""),
        text="\n\n".join(parts), tickers=tickers.get(cik, []), published_at=accepted, public_at=accepted)


@collector("sec_annual", "sec_user_agent")
def annual_reports(ctx: Context) -> None:
    """The latest annual report of each company that a theme led to, for the company map."""
    ctx.rebuilding = True  # an old report must not look like today's news
    with ctx.sessions() as session:
        wanted = chain_tickers(session, ctx.settings, ctx.now)
    if not wanted:
        return
    http = _http(ctx)
    by_company = _tickers(http)
    companies = {t: cik for cik, names in by_company.items() for t in names}
    for cik in dict.fromkeys(companies[t.replace(".", "-")] for t in wanted if t.replace(".", "-") in companies):
        recent = http.json(f"https://data.sec.gov/submissions/CIK{cik:010}.json")["filings"]["recent"]
        # Newest first. Foreign companies file other forms and are left out.
        accession = next((a for a, form in zip(recent["accessionNumber"], recent["form"]) if form == "10-K"), None)
        if accession and not ctx.has_evidence(accession, "sec_filings"):
            _save_filing(ctx, http, accession, cik, by_company)


@collector("sec_facts", "sec_user_agent")
def facts(ctx: Context) -> None:
    with ctx.sessions() as session:
        followed = list(dict.fromkeys([*chain_tickers(session, ctx.settings, ctx.now),
                                       *followed_tickers(session, ctx.settings, ctx.now)]))
    if not followed:
        return
    http = _http(ctx)
    companies = {t: cik for cik, names in _tickers(http).items() for t in names}
    if unknown := {t.replace(".", "-") for t in ctx.settings.watchlist} - companies.keys():
        raise SourceError(f"not in the SEC's ticker list: {', '.join(sorted(unknown))}")
    for ticker in followed:
        if ticker.replace(".", "-") not in companies:  # the SEC writes BRK-B, and funds have no accounts
            continue
        data = http.json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{companies[ticker.replace(".", "-")]:010}.json")
        reported = {**data["facts"].get("us-gaap", {}), **data["facts"].get("dei", {})}
        ctx.save_observations(
            dict(series=f"{concept}:{unit}", entity=ticker, version=f["accn"], value=f["val"],
                 period_start=f.get("start", f["end"]), period_end=f["end"],
                 # Only the filing date is given, so treat it as public once that day is over.
                 public_at=new_york(datetime.fromisoformat(f["filed"]).date() + timedelta(days=1)))
            for concept in CONCEPTS if concept in reported
            for unit, entries in reported[concept]["units"].items()
            for f in entries)
