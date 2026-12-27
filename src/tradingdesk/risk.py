"""The risk limits: plain functions with no AI, no network and no database."""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from .config import Limits, TradingConfig


@dataclass(frozen=True)
class Idea:
    ticker: str
    theme_id: int
    stance: str
    trade_type: str
    verdict: str | None  # the skeptic's
    skeptic_probability: float | None


@dataclass(frozen=True)
class Holding:
    ticker: str
    theme_id: int
    value: float


@dataclass(frozen=True)
class Account:
    equity: float
    cash: float  # what is left after open buy orders
    holdings: Sequence[Holding]  # positions and open buy orders
    new_today: int  # buy orders already placed for the day
    halts: Sequence[str]  # why no new trades are allowed, if so


@dataclass(frozen=True)
class Market:
    close: float | None
    atr: float | None
    dollar_volume: float | None
    market_value: float | None
    change_5d: float | None


@dataclass(frozen=True)
class Decision:
    refusals: list[str]
    quantity: int = 0
    limit_price: float = 0
    stop_price: float = 0
    small_risky: bool = False
    caps_usd: dict[str, float] = field(default_factory=dict)  # the most each limit would allow
    decided_by: str = ""


def commission(quantity: float, trading: TradingConfig) -> float:
    return max(trading.commission_min_usd, quantity * trading.commission_per_share_usd)


def price_tick(price: float) -> float:
    return round(price, 2 if price >= 1 else 4)


def decide_buy(idea: Idea, account: Account, market: Market, limits: Limits, trading: TradingConfig) -> Decision:
    """Refuse a buy with every reason that applies, or size it to the smallest of the limits."""
    refusals = list(account.halts)
    if idea.stance != "bullish":
        refusals.append("only a bullish forecast can be bought")
    if idea.verdict is None:
        refusals.append("the skeptic has not reviewed it")
    elif idea.verdict == "reject":
        refusals.append("the skeptic rejected it")
    elif idea.skeptic_probability is None or idea.skeptic_probability <= 0.5:
        refusals.append("the skeptic sees no better than even odds")
    if any(h.ticker == idea.ticker for h in account.holdings):
        refusals.append("already held or on order")
    if account.new_today >= limits.max_new_positions_per_day:
        refusals.append(f"{limits.max_new_positions_per_day} new positions a day is the limit")
    if account.equity <= 0:
        refusals.append("the account is empty")
    unknown = [name for name, value in (
        ("price", market.close), ("average daily range", market.atr), ("trading volume", market.dollar_volume),
        ("5-day return", market.change_5d)) if value is None or not math.isfinite(value)]
    if unknown:
        return Decision([*refusals, f"no recent {', '.join(unknown)}"])
    if idea.trade_type == "sentiment" and market.change_5d * 100 > limits.sentiment_max_5day_gain_pct:
        refusals.append(f"already up {market.change_5d:.0%} in 5 days, too late for a sentiment trade")

    small_risky = (market.close < limits.small_risky_price_below_usd or market.market_value is None
                   or market.market_value < limits.small_risky_market_value_below_usd)
    limit = price_tick(market.close * (1 + trading.entry_limit_above_close_pct / 100))
    stop = price_tick(market.close - trading.stop_atr * market.atr)
    if stop <= 0 or stop >= limit:
        return Decision([*refusals, "its daily swings are too large or too small to place a stop"])
    if refusals:
        return Decision(refusals, small_risky=small_risky)

    equity = account.equity
    invested = sum(h.value for h in account.holdings)
    theme = sum(h.value for h in account.holdings if h.theme_id == idea.theme_id)
    largest = limits.small_risky_max_position_pct if small_risky else limits.max_position_pct
    caps = {
        "risk per trade": equity * limits.risk_per_trade_pct / 100 / (limit - stop) * limit,
        "position size": equity * largest / 100,
        "theme exposure": equity * limits.max_theme_exposure_pct / 100 - theme,
        "total invested": equity * limits.max_invested_pct / 100 - invested,
        "cash": account.cash - trading.commission_min_usd,
        "trading volume": market.dollar_volume * limits.max_order_pct_of_daily_dollar_volume / 100}
    decided_by = min(caps, key=caps.get)
    quantity = max(0, math.floor(caps[decided_by] / limit + 1e-9))
    # A large order can cost more than the minimum fee, so check the cash again.
    while quantity and quantity * limit + commission(quantity, trading) > account.cash:
        quantity -= 1
    caps = {k: round(v, 2) for k, v in caps.items()}
    if quantity == 0 or quantity * limit < trading.min_order_usd:
        return Decision([f"the {decided_by} limit leaves ${max(0, caps[decided_by]):,.0f}, too little for an order"],
                        small_risky=small_risky, caps_usd=caps, decided_by=decided_by)
    return Decision([], quantity, limit, stop, small_risky, caps, decided_by)
