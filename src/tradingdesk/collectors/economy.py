"""Economic figures from the agencies that publish them, and the dates of their next releases.

They replace FRED, whose terms forbid storing its data. The agencies offer only today's figures, so
those that get revised count as known from the day we first saw them, never from their release.
"""

import csv
import io
import re
import zipfile
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from ..http import SourceError
from .base import NEW_YORK, Context, collector, new_york

# Name: (publisher, what it is, unit). An index is read by its growth over a year.
FIGURES = {
    "fed_funds_rate": ("fed", "Federal funds rate", "percent"),
    "fed_target_upper": ("fed", "Fed target, upper limit", "percent"),
    "treasury_2y": ("fed", "2-year Treasury yield", "percent"),
    "treasury_10y": ("fed", "10-year Treasury yield", "percent"),
    "yield_curve": ("fed", "10-year minus 2-year yield", "percentage points"),
    "dollar_index": ("fed", "Broad dollar index", "index"),
    "credit_spread": ("fed", "Corporate bond spread, monthly", "percentage points"),
    "consumer_prices": ("bls", "Consumer prices", "index"),
    "core_consumer_prices": ("bls", "Core consumer prices", "index"),
    "payrolls": ("bls", "Payrolls", "thousands"),
    "unemployment": ("bls", "Unemployment rate", "percent"),
    "pce_prices": ("bea", "PCE prices", "index"),
    "core_pce_prices": ("bea", "Core PCE prices", "index"),
}
FED = "https://www.federalreserve.gov"
H15 = {"RIFSPFF_N.B": "fed_funds_rate", "RIFLGFCY02_N.B": "treasury_2y", "RIFLGFCY10_N.B": "treasury_10y"}
H10 = {"JRXWTFB_N.B": "dollar_index"}
BLS = {"CUSR0000SA0": "consumer_prices", "CUSR0000SA0L1E": "core_consumer_prices",
       "CES0000000001": "payrolls", "LNS14000000": "unemployment"}
BEA = {"DPCERG": "pce_prices", "DPCCRG": "core_pce_prices"}


def weekdays_after(day: date, count: int) -> date:
    while count:
        day += timedelta(days=1)
        count -= day.weekday() < 5
    return day


def _figure(series: str, day: date, value, public_at: datetime) -> dict:
    return dict(series=series, period_start=day, period_end=day, value=value, public_at=public_at)


def _need(found: Iterable[dict], wanted: Iterable[str]) -> list[dict]:
    rows = list(found)
    if missing := set(wanted) - {r["series"] for r in rows}:
        raise SourceError(f"no figures for {', '.join(sorted(missing))}")
    return rows


# --- the Federal Reserve Board


def _release(ctx: Context, http, name: str, wanted: dict[str, str]) -> Iterator[tuple[str, date, str]]:
    """The full history of a statistical release, which its page offers as zipped XML."""
    page = http.get(f"{FED}/releases/{name}/data/FRB_{name}_xml.zip")
    with zipfile.ZipFile(io.BytesIO(page.content)) as files, files.open(f"{name.upper()}_data.xml") as xml:
        for _, node in ElementTree.iterparse(xml):
            if not node.tag.endswith("}Series"):
                continue
            if series := wanted.get(node.get("SERIES_NAME")):
                for item in node:
                    if item.get("OBS_STATUS") == "A":  # others are holidays
                        day = date.fromisoformat(item.get("TIME_PERIOD"))
                        if day >= ctx.settings.figures_from:
                            yield series, day, item.get("OBS_VALUE")
            node.clear()


def _target(ctx: Context, http) -> Iterator[tuple[date, str]]:
    """The upper limit of the federal funds target, from the day each change took effect."""
    page = BeautifulSoup(http.get(f"{FED}/monetarypolicy/openmarket.htm").text, "lxml")
    for heading in page.find_all("h4"):
        year = heading.get_text(strip=True)
        table = heading.find_next("table") if re.fullmatch(r"20\d\d", year) else None
        for row in table.select("tbody tr") if table else ():
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            when = re.match(r"[A-Z][a-z]+ \d+", cells[0])
            level = re.search(r"([\d.]+)$", cells[-1])
            if when and level:
                yield datetime.strptime(f"{when[0]} {year}", "%B %d %Y").date(), level[1]


@collector("fed")
def fed(ctx: Context) -> None:
    http = ctx.make_http(min_interval=1)
    # Market rates are not revised. Rates come out a weekday later and the dollar index on the next
    # Monday, so these dates leave room for a holiday.
    rows = [_figure(series, day, value, new_york(weekdays_after(day, 3)))
            for series, day, value in _release(ctx, http, "h15", H15)]
    short, long = ({r["period_end"]: r for r in rows if r["series"] == s} for s in ("treasury_2y", "treasury_10y"))
    rows += [_figure("yield_curve", day, round(float(long[day]["value"]) - float(short[day]["value"]), 2),
                     long[day]["public_at"]) for day in short.keys() & long.keys()]
    rows += [_figure(series, day, value, new_york(day + timedelta(days=9 - day.weekday())))
             for series, day, value in _release(ctx, http, "h10", H10)]
    rows += [_figure("fed_target_upper", day, level, new_york(day))
             for day, level in _target(ctx, http) if day >= ctx.settings.figures_from]
    # Gilchrist and Zakrajsek's average spread of US companies' bonds, which Board staff recalculate monthly.
    spreads = csv.DictReader(io.StringIO(http.get(f"{FED}/econres/notes/feds-notes/ebp_csv.csv").text))
    rows += [_figure("credit_spread", day, round(float(r["gz_spread"]), 2), ctx.now) for r in spreads
             if (day := date.fromisoformat(r["date"])) >= ctx.settings.figures_from]
    ctx.save_figures(_need(rows, (name for name, (source, *_) in FIGURES.items() if source == "fed")))


# --- the Bureau of Labor Statistics and the Bureau of Economic Analysis


@collector("bls")
def bls(ctx: Context) -> None:
    """Docs: https://www.bls.gov/developers/api_signature.htm. Without a key: 25 requests a day."""
    page = ctx.make_http().json(
        "https://api.bls.gov/publicAPI/v1/timeseries/data/", method="POST",
        json={"seriesid": list(BLS), "startyear": str(ctx.settings.figures_from.year),
              "endyear": str(ctx.now.year)})
    if page.get("status") != "REQUEST_SUCCEEDED":
        raise SourceError(f"BLS refused: {'; '.join(page.get('message') or ['no reason given'])[:300]}")
    ctx.save_figures(_need(
        (_figure(BLS[s["seriesID"]], date(int(r["year"]), int(r["period"][1:]), 1), r["value"], ctx.now)
         for s in page["Results"]["series"] for r in s["data"]
         # M13 is the year's average, and "-" marks a month without a figure.
         if "M01" <= r["period"] <= "M12" and re.fullmatch(r"-?[\d.]+", r["value"])), BLS.values()))


@collector("bea", "bea_api_key")
def bea(ctx: Context) -> None:
    """Docs: https://apps.bea.gov/api/_pdf/bea_web_service_api_user_guide.pdf"""
    years = range(ctx.settings.figures_from.year, ctx.now.year + 1)
    page = ctx.make_http().json("https://apps.bea.gov/api/data", params={
        "UserID": ctx.env.bea_api_key.get_secret_value(), "method": "GetData", "DataSetName": "NIPA",
        "TableName": "T20804", "Frequency": "M", "Year": ",".join(map(str, years)), "ResultFormat": "JSON"})
    answer = page.get("BEAAPI", {})
    results = answer.get("Results") or {}
    if isinstance(results, list):
        results = results[0]
    if error := answer.get("Error") or results.get("Error"):
        reason = error.get("APIErrorDescription") if isinstance(error, dict) else None
        raise SourceError(f"BEA refused: {str(reason or 'no reason given')[:300]}")
    rows = []
    for r in results.get("Data", ()):
        month = re.fullmatch(r"(\d{4})M(\d{1,2})", r["TimePeriod"])
        if month and r["SeriesCode"] in BEA:
            rows.append(_figure(BEA[r["SeriesCode"]], date(int(month[1]), int(month[2]), 1),
                                r["DataValue"].replace(",", ""), ctx.now))
    ctx.save_figures(_need(rows, BEA.values()))


# --- when the figures come out


def _releases(ctx: Context, url: str, names: Iterable[str]) -> None:
    text = re.sub(r"\r?\n[ \t]", "", ctx.make_http().get(url).text)  # long lines are folded
    events, today = [], ctx.now.astimezone(NEW_YORK).date()
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        title = re.search(r"^SUMMARY[^:\n]*:(.*)$", block, re.M)
        start = re.search(r"^DTSTART[^:\n]*:(\d{8})(?:T(\d{6})(Z?))?", block, re.M)
        name = next((n for n in names if title and title[1].strip().startswith(n)), None)
        if not name or not start:
            continue
        day = datetime.strptime(start[1], "%Y%m%d").date()
        if start[3]:  # in UTC
            day = datetime.combine(day, time.fromisoformat(start[2]), UTC).astimezone(NEW_YORK).date()
        events.append((day, name))
    future = {name for day, name in events if day >= today}
    if not future:
        raise SourceError("the calendar lists no future release")
    if unlisted := set(names) - future:
        ctx.warning = "no future dates yet for " + ", ".join(sorted(unlisted))
    ctx.save_calendar(events)


@collector("bls_calendar")
def bls_calendar(ctx: Context) -> None:
    _releases(ctx, "https://www.bls.gov/schedule/news_release/bls.ics",
              ("Consumer Price Index", "Employment Situation"))


@collector("bea_calendar")
def bea_calendar(ctx: Context) -> None:
    _releases(ctx, "https://www.bea.gov/news/schedule/ics", ("Personal Income and Outlays",))
