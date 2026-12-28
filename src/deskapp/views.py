"""Checks Claude's buy, hold and sell views before the owner sees them. Plain functions, no database.

A view is an opinion for the owner only. Nothing in the pipeline reads it, and it never says how much to buy.
"""

from collections.abc import Sequence
from datetime import date, timedelta
from types import SimpleNamespace as Item

OLDEST_PRICE = timedelta(days=5)  # covers a long weekend
SOON = timedelta(days=14)
WORDS = {("buy", True): "Buy more", ("buy", False): "Buy", ("hold", True): "Keep", ("hold", False): "Wait", ("sell", True): "Sell", ("sell", False): "Stay away"}


def price_of(company: dict) -> tuple[float | None, str]:
    """The price of a looked-up company and its currency."""
    return (company["price_cad"], "CAD") if "price_cad" in company else (company.get("price_usd"), "USD")


def refused(company: dict | None, ticker: str, today: date) -> str | None:
    """Why a view can't be shown."""
    if company is None:
        return f"{ticker}, because Claude didn't look it up"
    if not price_of(company)[0] or not company.get("price_day"):
        return f"{ticker}, because there is no price of it"
    if today - date.fromisoformat(company["price_day"]) > OLDEST_PRICE:
        return f"{ticker}, because its last price is from {company['price_day']}"
    return None


def warnings(call: str, company: dict, goals: dict, today: date, news: date | None = None) -> list[str]:
    """What the owner has to know before acting, worked out by code. `news` is the day of news that the price can't contain yet."""
    found, ticker = [], company["ticker"]
    if call == "buy" and ticker in goals.get("never_buy", []):
        found.append("Your goals say never to buy it.")
    if news:
        found.append(f"Its last price here is from before the news of {news:%B} {news.day}, so the price may have moved a lot already. Check it before you act.")
    if day := company.get("next_results_estimate"):
        if today <= date.fromisoformat(day) <= today + SOON:
            found.append(f"Results are expected around {date.fromisoformat(day):%B} {date.fromisoformat(day).day}, by our estimate. The price can jump then.")
    if company.get("price_is_estimated"):
        found.append("The price is worked out from the US price and the exchange rate. Check the price in Toronto with your broker before you trade.")
    if company.get("takeover"):
        found.append("It is part of a takeover or merger, so its price follows the deal more than the business.")
    for f in company.get("forecasts", [])[:1]:
        if f["review"] == "reject":
            found.append("The second opinion rejected your research's latest forecast for it.")
        elif (call, f["stance"]) in (("buy", "bearish"), ("sell", "bullish")):
            found.append(f"Your research's latest forecast is {f['stance']}, so it disagrees.")
    if missing := company.get("not_collected"):
        found.append(f"Not collected for it: {', '.join(missing)}.")
    return found


def certainty(sure: str, company: dict, sources: int) -> str:
    """High needs a complete picture and a confirmed source."""
    return "medium" if sure == "high" and (company.get("not_collected") or not sources) else sure


def since(call: dict, closes: Sequence[tuple[date, float]], market: Sequence[tuple[date, float]]) -> Item | None:
    """How the stock and its market did after a view, or None before a new price has come in."""
    start, own, all_ = date.fromisoformat(call["day"]), dict(closes), dict(market)
    shared = [d for d in own if d in all_ and d > start]
    if start not in own or start not in all_ or not shared:
        return None
    last = max(shared)
    move, usual = own[last] / own[start] - 1, all_[last] / all_[start] - 1
    return Item(day=start, until=last, move=move, market=usual, right=(move > usual) == (call["call"] == "buy"))
