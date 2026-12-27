"""Alpaca: Benzinga headlines, and daily and 5-minute prices.

Docs: https://docs.alpaca.markets/us/docs/about-market-data-api
The free plan serves full-market (SIP) history except for the latest 15 minutes, so bars are
requested up to 16 minutes ago. That gives true volume, which the free live feed does not.
"""

from datetime import datetime, timedelta

from ..budget import NEW_YORK
from .base import Context, collector, html_to_text, new_york

BASE = "https://data.alpaca.markets"
FEED = "sip"


def _pages(ctx: Context, path: str, params: dict):
    http = ctx.make_http(min_interval=0.35, headers={  # 200 calls a minute on the free plan
        "APCA-API-KEY-ID": ctx.env.alpaca_api_key.get_secret_value(),
        "APCA-API-SECRET-KEY": ctx.env.alpaca_secret_key.get_secret_value()})
    while True:
        page = http.json(BASE + path, params=params)
        yield page
        if not page.get("next_page_token"):
            return
        params = {**params, "page_token": page["next_page_token"]}


@collector("alpaca_news", "alpaca_api_key", "alpaca_secret_key")
def news(ctx: Context) -> None:
    params = {"start": ctx.since.isoformat(), "end": ctx.now.isoformat(), "sort": "asc",
              "limit": 50, "include_content": "true"}
    for page in _pages(ctx, "/v1beta1/news", params):
        for item in page["news"]:
            ctx.save_evidence(
                kind="news", external_id=str(item["id"]), url=item.get("url"),
                author=item.get("author"), title=html_to_text(item["headline"]),
                text=html_to_text(item.get("content") or item.get("summary") or ""),
                tickers=item["symbols"],
                published_at=datetime.fromisoformat(item["created_at"]),
                public_at=datetime.fromisoformat(item["updated_at"]))


@collector("alpaca_bars", "alpaca_api_key", "alpaca_secret_key")
def bars(ctx: Context) -> None:
    watchlist = sorted(set(ctx.settings.watchlist))
    everything = sorted({*watchlist, *ctx.settings.benchmarks})
    available = ctx.now - timedelta(minutes=16)
    jobs = [("1Day", everything, ctx.since - timedelta(days=5)), ("5Min", watchlist, ctx.since)]
    for timeframe, symbols, start in jobs:
        if not symbols:
            continue
        params = {"symbols": ",".join(symbols), "timeframe": timeframe, "feed": FEED,
                  "adjustment": "raw", "start": start.isoformat(), "end": available.isoformat(),
                  "limit": 10000}
        for page in _pages(ctx, "/v2/stocks/bars", params):
            rows = []
            for symbol, items in (page["bars"] or {}).items():
                for b in items:
                    opened = datetime.fromisoformat(b["t"])
                    # A daily bar keeps changing until after-hours trading ends at 20:00.
                    done = (new_york(opened.astimezone(NEW_YORK).date(), 20, 15)
                            if timeframe == "1Day" else opened + timedelta(minutes=5))
                    if done <= available:
                        rows.append(dict(
                            symbol=symbol, timeframe=timeframe, feed=FEED, start=opened, open=b["o"],
                            high=b["h"], low=b["l"], close=b["c"], volume=b["v"],
                            trade_count=b.get("n"), vwap=b.get("vw"), public_at=done))
            ctx.save_bars(rows)
