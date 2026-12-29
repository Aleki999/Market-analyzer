"""Collectors, one module per source. Each registers itself with @collector."""

from . import bank_of_canada, bluesky, breaking, canada, crypto, feeds, fred, gdelt, government, massive, sec, sec_deals, sec_events, world, world_news, x  # noqa: F401
from .base import COLLECTORS

__all__ = ["COLLECTORS"]
