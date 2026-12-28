"""Canadian stocks for the app: prices, accounts, press releases and a few figures of the economy.

Prices come from two places. Where a company is also listed in the US, its US close times the Bank of Canada's rate of that day
is close to what it cost in Toronto, for free. Prices from Toronto itself need the owner's own EODHD key, whose plans for one
person are for private use only. A stock has prices of one kind at a time, and `feed` says which.

Accounts and press releases are from the SEC, so they exist only for companies that are listed in the US too.
Docs: https://eodhd.com/financial-apis/api-for-historical-data-and-volumes, https://www.bankofcanada.ca/valet/docs
"""

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select

from .. import canada
from ..budget import NEW_YORK
from ..http import Http, SourceError
from ..tables import Bar, Observation
from ..watching import held_rows, watched
from .base import Context, collector, html_to_text, new_york
from .sec import _http, _tickers

ESTIMATED, REAL = "US price in Canadian dollars", "Toronto"  # feed names
EODHD = "https://eodhd.com/api"
ODD_MOVE = 1.25  # raw and adjusted prices that part by this much in a day mean a split
FACTS_BACK, FILINGS_BACK = timedelta(days=4 * 366), timedelta(days=30)
RELEASES_PER_RUN = 10  # of one company
LONGEST_RELEASE = 20_000  # characters


@collector("canadian_prices")
def prices(ctx: Context) -> None:
    _estimate(ctx)
    if ctx.env.eodhd_api_key:
        _from_toronto(ctx)


def _estimate(ctx: Context) -> None:
    """US prices in Canadian dollars, on the days that have both a price and an exchange rate."""
    with ctx.sessions() as session:
        real = set(session.scalars(select(Bar.symbol).where(Bar.feed == REAL).distinct()))
        pairs = {x.us: x.symbol for x in canada.listings().values() if x.us and x.symbol not in real}
        rates = dict(session.execute(select(Observation.period_end, Observation.value).where(
            Observation.series == "cad_per", Observation.entity == "USD")).all())
        done = set(session.execute(select(Bar.symbol, Bar.start).where(Bar.feed == ESTIMATED)).tuples())
        bars = [b for b in session.execute(select(Bar.symbol, Bar.start, Bar.open, Bar.high, Bar.low, Bar.close, Bar.volume).where(
            Bar.symbol.in_(pairs), Bar.timeframe == "1Day")) if (pairs[b.symbol], b.start) not in done]
        splits = session.execute(select(Observation.entity, Observation.period_end, Observation.value).where(
            Observation.series == "split", Observation.entity.in_(pairs))).all()
    rows = []
    for b in bars:
        day = b.start.astimezone(NEW_YORK).date()
        if rate := rates.get(day):
            rate = float(rate)
            rows.append(dict(symbol=pairs[b.symbol], timeframe="1Day", feed=ESTIMATED, start=b.start, open=b.open * rate, high=b.high * rate,
                             low=b.low * rate, close=b.close * rate, volume=b.volume, public_at=new_york(day, 20, 15)))
    ctx.save_bars(rows)
    ctx.save_observations(_split(pairs[s.entity], s.period_end, s.value) for s in splits)


def _split(symbol: str, day: date, ratio: Decimal) -> dict:
    return dict(series="split", entity=symbol, period_start=day, period_end=day, value=ratio, public_at=new_york(day))


def _from_toronto(ctx: Context) -> None:
    """Prices from the Toronto Stock Exchange, for as many stocks as the owner's plan has calls a day.

    What the owner follows comes first, then the index fund, then what has no price otherwise, the oldest first.
    """
    per_day = ctx.settings.canada.eodhd_calls_per_day
    today = ctx.now.astimezone(NEW_YORK).date()
    expected = next(d for i in range(8) if (d := today - timedelta(days=i)).weekday() < 5 and new_york(d, 22) <= ctx.now)
    with ctx.sessions() as session:
        mine = {x.symbol for t in [*watched(session), *(r["listed"] for _, r in held_rows(session) if r["listed"])] if (x := canada.find(t))}
        newest = {s: start.astimezone(NEW_YORK).date() for s, start in session.execute(
            select(Bar.symbol, func.max(Bar.start)).where(Bar.feed == REAL).group_by(Bar.symbol))}
    asked = ctx.state.setdefault("asked", {})  # the day whose price was last asked for, so that a holiday isn't asked for twice
    everything = canada.listings().values()
    wanted = [x.symbol for x in everything if x.symbol in mine or x.symbol == canada.INDEX_FUND or not x.us or per_day >= len(everything)]
    wanted = [s for s in wanted if newest.get(s, date.min) < expected and asked.get(s, "") < expected.isoformat()]
    wanted.sort(key=lambda s: (s not in mine, s != canada.INDEX_FUND, newest.get(s, date.min), asked.get(s, "")))
    http, unknown, left = ctx.make_http(min_interval=.1), [], per_day - ctx.billed_today()
    key = ctx.env.eodhd_api_key.get_secret_value()

    def ask(what: str, symbol: str, start: date) -> list[dict]:
        nonlocal left
        left -= 1
        ctx.bill(1)
        return http.json(f"{EODHD}/{what}/{symbol}", params={"api_token": key, "fmt": "json", "from": start.isoformat()})

    for symbol in wanted:
        if left < 2:  # a split takes a second call
            break
        # A few days again, so that a split on the first new day shows.
        start = newest[symbol] - timedelta(days=7) if symbol in newest else today - timedelta(days=ctx.settings.canada.history_days)
        try:
            found = [r for r in ask("eod", symbol, start) if r.get("close")]
        except SourceError as e:
            if "status 404" not in str(e):
                raise
            found = []
        asked[symbol] = expected.isoformat()
        if not found:
            unknown.append(symbol)
            continue
        if any(_parts(a, b) for a, b in zip(found, found[1:])):
            ctx.save_observations(_split(symbol, day, Decimal(new) / Decimal(old)) for s in ask("splits", symbol, start)
                                  for day, (new, old) in [(date.fromisoformat(s["date"]), s["split"].split("/"))])
        with ctx.sessions.begin() as session:
            session.execute(delete(Bar).where(Bar.symbol == symbol, Bar.feed == ESTIMATED))
        ctx.save_bars(dict(symbol=symbol, timeframe="1Day", feed=REAL, start=new_york(day), open=r["open"], high=r["high"], low=r["low"], close=r["close"],
                           volume=r.get("volume") or 0, public_at=new_york(day, 20, 15)) for r in found for day in [date.fromisoformat(r["date"])])
    if unknown:
        ctx.warning = f"EODHD has no prices for {', '.join(unknown)}. Check their symbols in config/canada.csv"


def _parts(before: Mapping, after: Mapping) -> bool:
    if not before.get("adjusted_close") or not after.get("adjusted_close"):
        return False
    gap = (after["close"] / before["close"]) / (after["adjusted_close"] / before["adjusted_close"])
    return not 1 / ODD_MOVE < gap < ODD_MOVE


# --- accounts

# Most Canadian companies report by the international standards. What each figure is called there, the best match first, and the
# American name that the app reads.
INTERNATIONAL = {
    "Revenues": ("Revenue", "RevenueFromContractsWithCustomers"),
    "GrossProfit": ("GrossProfit",),
    "OperatingIncomeLoss": ("ProfitLossFromOperatingActivities",),
    "NetIncomeLoss": ("ProfitLossAttributableToOwnersOfParent", "ProfitLoss"),
    "NetCashProvidedByUsedInOperatingActivities": ("CashFlowsFromUsedInOperatingActivities",),
    "PaymentsToAcquirePropertyPlantAndEquipment": ("PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",),
    "CashAndCashEquivalentsAtCarryingValue": ("CashAndCashEquivalents",),
    "InventoryNet": ("Inventories",),
    "LongTermDebt": ("LongtermBorrowings",),
    "StockholdersEquity": ("EquityAttributableToOwnersOfParent", "Equity")}
AMERICAN = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenuesNetOfInterestExpense", "GrossProfit", "OperatingIncomeLoss",
            "NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "NetCashProvidedByUsedInOperatingActivities",
            "PaymentsToAcquirePropertyPlantAndEquipment", "CashAndCashEquivalentsAtCarryingValue", "LongTermDebt", "StockholdersEquity", "InventoryNet")
SHARES = (("dei", "EntityCommonStockSharesOutstanding"), ("ifrs-full", "WeightedAverageShares"), ("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasic"))
SHARES_FROM = timedelta(days=500)


@collector("canadian_accounts", "sec_user_agent")
def accounts(ctx: Context) -> None:
    """What the companies reported to the SEC, in the currency of their accounts."""
    http, first = _http(ctx), (ctx.now - FACTS_BACK).date()
    companies = {t: cik for cik, names in _tickers(http).items() for t in names}
    missing = []
    for x in canada.listings().values():
        if not x.us:
            continue
        try:
            facts = http.json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{companies[x.us]:010}.json")["facts"]
        except (KeyError, SourceError) as e:
            if isinstance(e, SourceError) and "status 404" not in str(e):
                raise
            missing.append(x.us)
            continue
        ctx.save_observations(dict(series=f"{name}:{unit}", entity=x.symbol, version=f["accn"], value=f["val"], period_start=f.get("start", f["end"]),
                                   period_end=f["end"], public_at=new_york(date.fromisoformat(f["filed"]) + timedelta(days=1)))
                              for name, unit, f in reported(facts) if f["end"] >= first.isoformat())
        if shares := _shares(facts, ctx.now.date()):
            ctx.save_observations([dict(series="EntityCommonStockSharesOutstanding:shares", entity=x.symbol, version=shares["accn"], value=shares["val"],
                                        period_start=shares["end"], period_end=shares["end"], public_at=new_york(date.fromisoformat(shares["filed"]) + timedelta(days=1)))])
    if missing:
        ctx.warning = f"the SEC has no accounts for {', '.join(missing)}"


def reported(facts: Mapping) -> Iterable[tuple[str, str, dict]]:
    """Name, currency and entry of each figure, from whichever of the two standards has the newer accounts."""
    def newest(names: Mapping, concepts: Iterable[str]) -> str:
        return max((f["end"] for c in concepts if c in names for entries in names[c]["units"].values() for f in entries), default="")

    ours, theirs = facts.get("us-gaap", {}), facts.get("ifrs-full", {})
    if newest(ours, ("NetIncomeLoss", "StockholdersEquity")) >= newest(theirs, ("ProfitLoss", "Equity")):
        chosen = [(name, ours[name]) for name in AMERICAN if name in ours]
    else:
        chosen = []
        for name, options in INTERNATIONAL.items():
            there = [o for o in options if o in theirs]
            if there:  # some change from one name to another, so take the one in use
                chosen.append((name, theirs[max(there, key=lambda o: (newest(theirs, [o]), -options.index(o)))]))
    for name, fact in chosen:
        for unit, entries in fact["units"].items():
            if re.fullmatch("[A-Z]{3}", unit):
                yield from ((name, unit, f) for f in entries)


def _shares(facts: Mapping, today: date) -> dict | None:
    """The latest count of all shares. An average over the last period stands in where no count is given."""
    for standard, concept in SHARES:
        entries = facts.get(standard, {}).get(concept, {}).get("units", {}).get("shares", [])
        last = max(entries, key=lambda f: (f["end"], f["filed"]), default=None)
        if last and last["val"] > 0 and date.fromisoformat(last["end"]) > today - SHARES_FROM:
            return last
    return None


# --- press releases

RELEASE = re.compile(r"news ?release|press release|media release|immediate release|newswire|/CNW/|announce|\((?:TSX|NYSE|NASDAQ)", re.I)
NO_RELEASE = re.compile(r"52-109|discussion\s+(?:and|&)\s+analysis|interim (?:condensed )?consolidated|technical report|agreement\b.{0,40}\bdated as of|auditor.s report|"
                        r"webcast|transcript|table of contents|report of foreign|material change report|notice of change in|annual information form|via edgar|securities commission", re.I)
HEADER = re.compile(r"^(?:document|news|\S*\d\S*|.*filed by newsfile.*|.*(?:street|telephone|suite \d+).*|exhibit.*|ex-?\s?99.*|\d+\.\d+|edgarfiling|tm\d+.*|page \d+|(?:news|press|media|earnings news)?\s?release\b.*|for immediate.*|stock symbol.*|.{0,12}\(?(?:tsx|nyse|nasdaq)\b.*|"
                    r"for further information.*|investor relations.*|\(?\d{3}\)?[ -]\d{3}-\d{4}|all amounts.*|\(all amounts.*|unless (?:specified |stated )?otherwise.*|otherwise noted\)|canada|saskat\w+|cad/us.*|"
                    r"trading symbols?.*|website.*|www\..*|(?:january|february|march|april|may|june|july|august|september|october|november|december)\W+\d{1,2},?\W+\d{4}\W*)$", re.I)
BEGINS = re.compile(r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december|nov|dec|oct|sept?|aug|jan|feb)\b\.?\W+\d{1,2}\W+20\d\d|\((?:tsx|nyse|nasdaq)|newswire|/CNW/|today announced|immediate release", re.I)


@collector("canadian_filings", "sec_user_agent")
def releases(ctx: Context) -> None:
    """Press releases that Canadian companies file with the SEC. Those that file 8-Ks are read by sec_filings already."""
    http, read, broken = _http(ctx), ctx.state.setdefault("read", {}), []
    companies = {t: cik for cik, names in _tickers(http).items() for t in names}
    for x in canada.listings().values():
        if not x.us or x.us not in companies:
            continue
        cik = companies[x.us]
        recent = http.json(f"https://data.sec.gov/submissions/CIK{cik:010}.json")["filings"]["recent"]
        after = max(read.get(x.symbol, ""), (ctx.now - FILINGS_BACK).strftime("%Y-%m-%dT%H:%M:%S"))
        new = [(at, accession) for at, accession, form in zip(recent["acceptanceDateTime"], recent["accessionNumber"], recent["form"]) if form == "6-K" and at > after]
        for at, accession in sorted(new)[-RELEASES_PER_RUN:]:
            try:
                _save_release(ctx, http, x, cik, accession, datetime.fromisoformat(at))
            except SourceError as e:
                if "status 404" not in str(e):
                    raise
                broken.append(accession)
        if new:
            read[x.symbol] = max(at for at, _ in new)
    if broken:
        ctx.warning = f"{len(broken)} filings could not be read, such as {broken[0]}"


def _save_release(ctx: Context, http: Http, x: canada.Listing, cik: int, accession: str, at: datetime) -> None:
    skip = re.compile(rb"<TYPE>(GRAPHIC|EX-101|XML|ZIP|JSON|EXCEL|EX-104)")
    raw = http.get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}.txt", stop=lambda tail: bool(skip.search(tail))).content.decode(errors="replace")
    for document in raw.split("<DOCUMENT>")[1:]:
        body = re.search(r"<TEXT>(.*?)(?:</TEXT>|\Z)", document, re.S)
        if not re.search(r"<TYPE>EX-99", document) or not body or "begin 644" in body[1][:300]:
            continue
        text = html_to_text(body[1])
        if headline := headline_of(text):
            ctx.save_evidence(kind="filing", external_id=accession, author=x.name, title=headline if headline.lower().startswith(x.name.split()[0].lower()) else f"{x.name}: {headline}", text=text[:LONGEST_RELEASE],
                              url=f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}-index.html", tickers=[x.us, x.symbol], published_at=at, public_at=at)
            return


def headline_of(text: str) -> str | None:
    """The headline of a press release, or none if the text is something else, such as a contract."""
    if not RELEASE.search(text[:2500]) or NO_RELEASE.search(text[:700]):
        return None
    lines = [" ".join(line.split()) for line in text.splitlines()]
    found = []
    for line in [x for x in lines if x][:20]:
        if HEADER.match(line) or len(line) < 4:
            continue
        if BEGINS.search(line) or line.startswith(("(", "-", "\u2013", "\u2022")) or (found and len(" ".join(found)) > 60 and len(line) > 90):
            if found:
                break
            continue
        found.append(line)
        if len(" ".join(found)) > 110:
            break
    title = re.sub(r"^(?:\w+ \d{1,2}, 20\d\d|(?:for )?(?:immediate )?distribution)\W+", "", " ".join(found), flags=re.I)
    if len(title) < 15:
        return None
    if title.isupper():
        title = title.title().replace("\u2019S ", "\u2019s ").replace("'S ", "'s ")
    return title if len(title) <= 160 else title[:160].rsplit(" ", 1)[0] + "\u2026"


# --- the economy

ECONOMY = {"V39079": "policy_rate", "V80691311": "prime_rate", "V80691335": "mortgage_5_years", "V41690973": "consumer_prices", "CPI_MEDIAN": "core_inflation",
           "W.BCPI": "commodities"}


@collector("canadian_economy")
def economy(ctx: Context) -> None:
    """Interest rates, inflation and commodity prices, from the Bank of Canada."""
    start = (ctx.now - timedelta(days=430 if ctx.rebuilding else 100)).date()  # a year to compare with
    found = ctx.make_http().json(f"https://www.bankofcanada.ca/valet/observations/{','.join(ECONOMY)}/json", params={"start_date": start.isoformat()}).get("observations")
    if not found:
        raise SourceError("The Bank of Canada sent no figures")
    ctx.save_changed(dict(series=name, period_start=day, period_end=day, value=Decimal(o[code]["v"])) for o in found for day in [date.fromisoformat(o["d"])]
                     for code, name in ECONOMY.items() if o.get(code, {}).get("v"))
