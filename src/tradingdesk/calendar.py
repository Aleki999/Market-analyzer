"""US trading days, from weekdays and the holidays in the settings."""

from datetime import date, datetime, time, timedelta

from .budget import NEW_YORK
from .config import Settings

OPENS = time(9, 30)


def is_trading_day(settings: Settings, day: date) -> bool:
    if day.year > max(h.year for h in settings.market_holidays):
        raise ValueError(f"add the market holidays of {day.year} to config/settings.yaml")
    return day.weekday() < 5 and day not in settings.market_holidays


def next_trading_day(settings: Settings, day: date) -> date:
    day += timedelta(days=1)
    while not is_trading_day(settings, day):
        day += timedelta(days=1)
    return day


def last_trading_day(settings: Settings, before: date) -> date:
    day = before - timedelta(days=1)
    while not is_trading_day(settings, day):
        day -= timedelta(days=1)
    return day


def order_day(settings: Settings, now: datetime) -> date:
    """The next day whose opening still lies ahead."""
    local = now.astimezone(NEW_YORK)
    if is_trading_day(settings, local.date()) and local.time() < OPENS:
        return local.date()
    return next_trading_day(settings, local.date())


def horizon_end(settings: Settings, made: datetime, days: int) -> date:
    """The last of `days` trading days, counted from the first opening after the forecast was made."""
    day = order_day(settings, made)
    for _ in range(days - 1):
        day = next_trading_day(settings, day)
    return day
