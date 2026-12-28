"""Daily prices of the largest cryptocurrencies, from Massive's free currencies plan. For the app only.

Docs: https://massive.com/docs/rest/crypto/aggregates/custom-bars. One call gives a coin's whole history of up to 2 years.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ..http import SourceError
from .base import Context, collector
from .massive import BASE, _http

COINS = {"BTC": "Bitcoin", "ETH": "Ethereum", "XRP": "XRP", "SOL": "Solana", "DOGE": "Dogecoin", "ADA": "Cardano", "LINK": "Chainlink",
         "AVAX": "Avalanche", "LTC": "Litecoin", "BCH": "Bitcoin Cash"}


@collector("massive_crypto", "massive_api_key")
def prices(ctx: Context) -> None:
    http, missing = _http(ctx), []
    today = ctx.now.astimezone(UTC).date()  # a coin's day ends at midnight UTC
    for coin in COINS:
        try:
            bars = http.json(f"{BASE}/v2/aggs/ticker/X:{coin}USD/range/1/day/{(ctx.since - timedelta(days=3)).date()}/{today}",
                             params={"adjusted": "true", "sort": "asc", "limit": 5000}).get("results") or []
        except SourceError as e:
            if "status 403" not in str(e):
                raise
            ctx.warning = "Massive's free currencies plan isn't active in the account, so there are no crypto prices"
            return
        rows = [(datetime.fromtimestamp(b["t"] / 1000, UTC).date(), b["c"]) for b in bars]
        rows = [(day, close) for day, close in rows if day < today]  # today isn't over
        if not rows:
            missing.append(coin)
        ctx.save_changed(dict(series="crypto_close", entity=coin, period_start=day, period_end=day, value=Decimal(str(close))) for day, close in rows)
    if missing:
        ctx.warning = f"no prices for {', '.join(missing)}"
