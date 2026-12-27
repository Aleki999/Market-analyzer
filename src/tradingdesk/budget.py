"""What a Claude call costs, and the daily cap on it."""

from datetime import UTC, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .config import ModelPrice, WebLimits
from .tables import AgentRun

NEW_YORK = ZoneInfo("America/New_York")
SEARCH_TOKENS = 10_000  # generous guess at the size of one search's results
_BUDGET_LOCK = 7_301_001  # arbitrary key for the advisory lock


def cost_usd(price: ModelPrice, *, input_tokens: int, output_tokens: int,
             cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> Decimal:
    prompt = input_tokens + cache_read_tokens + cache_write_tokens
    long = price.long_prompt_tokens is not None and prompt > price.long_prompt_tokens
    rates = ((price.long_input, price.long_output, price.long_cache_read, price.long_cache_write)
             if long else (price.input, price.output, price.cache_read, price.cache_write))
    counts = (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
    total = sum(Decimal(str(rate)) * count for rate, count in zip(rates, counts))
    return (total / 1_000_000).quantize(Decimal("0.000001"))


def worst_case_usd(price: ModelPrice, prompt: str, max_tokens: int) -> Decimal:
    """An upper bound: one token per two bytes is well above what real text uses."""
    return cost_usd(price, input_tokens=len(prompt.encode()) // 2 + 1000, output_tokens=max_tokens)


def worst_case_web_usd(price: ModelPrice, prompt: str, max_tokens: int, web: WebLimits,
                       search_usd: float) -> Decimal:
    """A cautious estimate for an agent that searches the web.

    Claude reads everything found so far again before each search or page. This assumes one at a time
    with the largest results first. PDFs can exceed page_tokens, so it is not a strict bound.
    """
    results = [SEARCH_TOKENS] * web.searches + [web.page_tokens] * web.pages
    read = (len(prompt.encode()) // 2 + 1000) * (len(results) + 1)
    read += sum(size * (len(results) - i) for i, size in enumerate(results))
    return (cost_usd(price, input_tokens=read, output_tokens=max_tokens)
            + Decimal(str(search_usd)) * web.searches)


def spent_today_usd(session: Session, now: datetime | None = None) -> Decimal:
    now = now or datetime.now(UTC)
    midnight = datetime.combine(now.astimezone(NEW_YORK).date(), time(), NEW_YORK)
    return session.scalar(
        select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(AgentRun.started_at >= midnight))


def lock_budget(session: Session) -> None:
    """Make check-then-reserve atomic, so parallel agents cannot both take the last dollar."""
    session.execute(text("select pg_advisory_xact_lock(:key)"), {"key": _BUDGET_LOCK})
