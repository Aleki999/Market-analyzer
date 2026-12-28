"""Massive (formerly Polygon): US stock news, daily prices, splits, tickers and short interest.

Docs: https://massive.com/docs/rest/stocks. The free plan allows 5 calls a minute, end-of-day prices
and 2 years of history, for personal, non-commercial use.
"""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ..budget import NEW_YORK
from ..companies import chain_tickers
from ..http import Http, SourceError
from ..tables import Asset, Bar, Observation
from .base import Context, collector, new_york

BASE = "https://api.massive.com"
HOSTS = ("api.massive.com", "api.polygon.io")
MARKET = "US"  # the feed name of prices that cover every US exchange
FEWEST_STOCKS = 5000  # a list of the whole market that is shorter than this is incomplete
SHARES_PER_RUN = 40  # one call each, at 5 a minute
SHORT_SERIES = {"short_shares": "short_interest", "average_daily_volume": "avg_daily_volume",
                "days_to_cover": "days_to_cover"}


def _http(ctx: Context) -> Http:
    return ctx.make_http(min_interval=12.5, headers={
        "Authorization": f"Bearer {ctx.env.massive_api_key.get_secret_value()}"})


def _results(ctx: Context, path: str, params: dict) -> Iterator[list[dict]]:
    http, url = _http(ctx), BASE + path
    while url:
        if httpx.URL(url).host not in HOSTS:  # the key goes along with every request
            raise SourceError(f"Massive pointed to an unknown host: {httpx.URL(url).host}")
        page = http.json(url, params=params)
        yield page.get("results") or []
        url, params = page.get("next_url"), None  # that link already holds the parameters


@collector("massive_news", "massive_api_key")
def news(ctx: Context) -> None:
    # The feed is updated hourly, so look back further than the usual overlap.
    start = (ctx.since - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for page in _results(ctx, "/v2/reference/news", {
            "published_utc.gte": start, "sort": "published_utc", "order": "asc", "limit": 1000}):
        for item in page:
            published = datetime.fromisoformat(item["published_utc"])
            ctx.save_evidence(
                kind="news", external_id=item["id"], url=item["article_url"],
                # The outlet, not the journalist, because independent outlets are what gets counted.
                author=item["publisher"]["name"], title=item["title"], text=item.get("description") or "",
                tickers=item.get("tickers") or [], published_at=published, public_at=published)


@collector("massive_prices", "massive_api_key")
def prices(ctx: Context) -> None:
    """One call per trading day returns every stock. Prices are stored as traded, not split-adjusted."""
    done = [d for i in range((ctx.now - ctx.since).days + 7)
            if (d := ctx.now.astimezone(NEW_YORK).date() - timedelta(days=i)).weekday() < 5
            and new_york(d, 20, 15) <= ctx.now]  # after-hours trading ends at 20:00
    with ctx.sessions() as session:
        stored = {t.astimezone(NEW_YORK).date() for t in session.scalars(
            select(Bar.start).where(Bar.symbol == "SPY", Bar.timeframe == "1Day"))}
    http = _http(ctx)
    for day in sorted(set(done) - stored):
        try:
            page = http.json(f"{BASE}/v2/aggs/grouped/locale/us/market/stocks/{day}",
                             params={"adjusted": "false"})
        except SourceError as e:
            if day == done[0] and "status 403" in str(e):
                return  # the free plan releases a day some hours after it ends
            raise
        found = page.get("results") or []
        if not found:
            continue  # a holiday, or not out yet
        if len(found) < FEWEST_STOCKS:
            raise SourceError(f"Massive sent prices for only {len(found)} stocks on {day}")
        # SPY marks a day as stored, so it goes last: a run that stops halfway is then repeated.
        found.sort(key=lambda b: b["T"] == "SPY")
        ctx.save_bars(dict(symbol=b["T"], timeframe="1Day", feed=MARKET, start=new_york(day), open=b["o"],
                           high=b["h"], low=b["l"], close=b["c"], volume=b["v"], trade_count=b.get("n"),
                           vwap=b.get("vw"), public_at=new_york(day, 20, 15)) for b in found)


@collector("massive_history", "massive_api_key")
def history(ctx: Context) -> None:
    """Two years of daily closes, adjusted for splits, of the few funds under `history_symbols`.

    They are kept apart from `bars`, whose SPY rows say which days hold the whole market.
    Docs: https://massive.com/docs/rest/stocks/aggregates/custom-bars
    """
    http, today, empty = _http(ctx), ctx.now.astimezone(NEW_YORK).date(), []
    for symbol in ctx.settings.history_symbols:
        page = http.json(f"{BASE}/v2/aggs/ticker/{symbol}/range/1/day/{today - timedelta(days=725)}/{today}",
                         params={"adjusted": "true", "sort": "asc", "limit": 50000})
        days = [(datetime.fromtimestamp(b["t"] / 1000, NEW_YORK).date(), b["c"]) for b in page.get("results") or []]
        days = [(day, close) for day, close in days if new_york(day, 20, 15) <= ctx.now]
        if not days:
            empty.append(symbol)
        ctx.save_figures(dict(series=f"close_{symbol.lower()}", period_start=day, period_end=day, value=close,
                              public_at=new_york(day, 20, 15)) for day, close in days)
    if empty:
        raise SourceError(f"no prices for {', '.join(empty)}")


@collector("massive_splits", "massive_api_key")
def splits(ctx: Context) -> None:
    """New shares per old share, from the split date. Announced splits can lie in the future."""
    start = (ctx.since - timedelta(days=7)).date().isoformat()
    for page in _results(ctx, "/stocks/v1/splits", {"execution_date.gte": start, "limit": 5000}):
        ctx.save_observations(
            dict(series="split", entity=s["ticker"], period_start=s["execution_date"],
                 period_end=s["execution_date"], public_at=new_york(date.fromisoformat(s["execution_date"])),
                 value=Decimal(str(s["split_to"])) / Decimal(str(s["split_from"])))
            for s in page)


@collector("massive_tickers", "massive_api_key")
def tickers(ctx: Context) -> None:
    pages = _results(ctx, "/v3/reference/tickers", {"market": "stocks", "active": "true", "limit": 1000})
    rows = [dict(symbol=t["ticker"], name=t.get("name"), kind=t.get("type"),
                 exchange=t.get("primary_exchange"), first_seen_at=ctx.now) for page in pages for t in page]
    if len(rows) < FEWEST_STOCKS:
        raise SourceError(f"Massive listed only {len(rows)} stocks")
    ctx.received = len(rows)
    with ctx.sessions.begin() as session:
        for i in range(0, len(rows), 1000):
            ctx.added += len(session.scalars(insert(Asset).values(rows[i:i + 1000])
                                             .on_conflict_do_nothing().returning(Asset.id)).all())


@collector("massive_shares", "massive_api_key")
def shares(ctx: Context) -> None:
    """Shares outstanding of the companies that themes led to, once a week each.

    Unlike the SEC's figures this covers foreign companies and counts every share class.
    Docs: https://massive.com/docs/rest/stocks/tickers/ticker-overview
    """
    with ctx.sessions() as session:
        fresh = set(session.scalars(select(Observation.entity).where(
            Observation.source == ctx.name, Observation.first_seen_at > ctx.now - timedelta(days=7))))
        wanted = [t for t in chain_tickers(session, ctx.settings, ctx.now) if t not in fresh]
    http, today, unknown = _http(ctx), ctx.now.astimezone(NEW_YORK).date(), []
    for ticker in wanted[:SHARES_PER_RUN]:
        try:
            found = http.json(f"{BASE}/v3/reference/tickers/{ticker}").get("results") or {}
        except SourceError as e:
            if "status 404" not in str(e):
                raise
            found = {}
        count = found.get("weighted_shares_outstanding") or found.get("share_class_shares_outstanding")
        if not count:
            unknown.append(ticker)
            continue
        ctx.save_observations([dict(series="shares_outstanding", entity=ticker, value=count, period_start=today,
                                    period_end=today, public_at=ctx.now)])
    if unknown:
        ctx.warning = f"no share count for {', '.join(unknown)}"


def published_by(settled: date) -> date:
    """FINRA publishes 7 business days after settlement. Allow 10 weekdays, to cover holidays."""
    day, left = settled, 10
    while left:
        day += timedelta(days=1)
        left -= day.weekday() < 5
    return day


@collector("massive_short_interest", "massive_api_key")
def short_interest(ctx: Context) -> None:
    """FINRA's twice-monthly figures for every stock."""
    with ctx.sessions() as session:
        newest = session.scalar(select(func.max(Observation.period_end)).where(
            Observation.source == ctx.name))
    start = ctx.since.date() if ctx.rebuilding or newest is None else newest + timedelta(days=1)
    rows, stocks = [], {}
    for page in _results(ctx, "/stocks/v1/short-interest", {
            "settlement_date.gte": start.isoformat(), "limit": 50000}):
        for r in page:
            settled = date.fromisoformat(r["settlement_date"])
            stocks[settled] = stocks.get(settled, 0) + 1
            rows += [dict(series=name, entity=r["ticker"], value=r[key], period_start=settled,
                          period_end=settled, public_at=new_york(published_by(settled)))
                     for name, key in SHORT_SERIES.items() if r.get(key) is not None]
    if short := [str(d) for d, count in sorted(stocks.items()) if count < FEWEST_STOCKS]:
        raise SourceError(f"Massive sent incomplete short interest for {', '.join(short)}")
    ctx.save_observations(rows)  # all or nothing, since the next run starts after the newest date
