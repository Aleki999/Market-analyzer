"""SEC EDGAR: filings about mergers and takeovers of listed companies. For the app only. They are public domain.

The daily index lists every filing with its form. The header of each one says which company it is about.
Docs: https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data
"""

import html
import re
from datetime import date, datetime, timedelta

from sqlalchemy import select

from ..budget import NEW_YORK
from ..http import Http, SourceError
from ..tables import DealFiling
from .base import Context, collector
from .sec import _http, _tickers

FORMS = ("425", "S-4", "F-4", "PREM14A", "DEFM14A", "SC 14D9", "SC TO-T")
INDEX = "https://www.sec.gov/Archives/edgar/daily-index"
LINE = re.compile(r"(\S.*?)\s{2,}(\S.*?)\s{2,}(\d+)\s+\d{8}\s+edgar/data/\d+/(\S+)\.txt\s*$")
ENDS = timedelta(hours=22, minutes=30)  # when a day's index is complete, New York time


@collector("sec_deals", "sec_user_agent")
def deals(ctx: Context) -> None:
    http, broken = _http(ctx), []
    tickers = _tickers(http)
    with ctx.sessions() as session:
        known = set(session.scalars(select(DealFiling.accession)))
    now, day = ctx.now.astimezone(NEW_YORK), (ctx.since - timedelta(days=4)).astimezone(NEW_YORK).date()
    listed = {}
    while datetime.combine(day, datetime.min.time(), NEW_YORK) + ENDS <= now:
        folder = f"{INDEX}/{day.year}/QTR{(day.month + 2) // 3}"
        if folder not in listed:
            listed[folder] = {i["name"] for i in http.json(f"{folder}/index.json")["directory"]["item"]}
        if (name := f"form.{day:%Y%m%d}.idx") in listed[folder]:  # there is none for weekends and holidays
            _day(ctx, http, f"{folder}/{name}", tickers, known, broken)
        day += timedelta(days=1)
    if broken:
        ctx.warning = f"{len(broken)} filings could not be read, such as {broken[0]}"


def _day(ctx: Context, http: Http, url: str, tickers: dict[int, list[str]], known: set[str], broken: list[str]) -> None:
    filings, lines = {}, 0
    for line in http.get(url).text.splitlines():
        if match := LINE.match(line):
            lines += 1
            form, _, cik, accession = match.groups()
            if form.removesuffix("/A") in FORMS:
                filings.setdefault(accession, (form, []))[1].append(int(cik))
    if not lines:
        raise SourceError(f"The SEC's index at {url} has no filings")
    for accession, (form, ciks) in filings.items():
        if accession in known or not any(cik in tickers for cik in ciks):  # neither side is listed, as with most funds
            continue
        path = f"https://www.sec.gov/Archives/edgar/data/{ciks[0]}/{accession.replace('-', '')}/{accession}-index-headers.html"
        try:
            at, parties = header(http.get(path).text)
        except (AttributeError, ValueError):
            broken.append(accession)
            continue
        except SourceError as e:
            if "status 404" not in str(e):
                raise
            broken.append(accession)
            continue
        for p in parties:
            p["ticker"] = (tickers.get(p["cik"]) or [None])[0]
        ctx.save_rows(DealFiling, [dict(accession=accession, form=form, filed_at=at, parties=parties, **ctx.seen(at))])


def header(page: str) -> tuple[datetime, list[dict]]:
    """When the SEC accepted the filing, and the companies it names. `about` marks those that it is about."""
    text = html.unescape(re.sub(r"<[^>]*>", "", page))
    at = datetime.strptime(re.search(r"ACCEPTANCE-DATETIME>(\d{14})", text).group(1), "%Y%m%d%H%M%S").replace(tzinfo=NEW_YORK)
    parties = {}
    for part in re.split(r"\n(?=(?:SUBJECT COMPANY|FILED BY|FILER):)", text)[1:]:
        cik = int(re.search(r"CENTRAL INDEX KEY:\s*(\d+)", part).group(1))
        name = re.search(r"COMPANY CONFORMED NAME:\s*(\S.*?)\s*\n", part).group(1)
        party = parties.setdefault(cik, {"cik": cik, "name": name, "about": False, "shell": "[6770]" in part})
        party["about"] |= not part.startswith("FILED BY")
    if not parties:
        raise ValueError("no company")
    return at, list(parties.values())
