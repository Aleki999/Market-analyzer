"""Collectors, one module per source. Each registers itself with @collector."""

from . import alpaca, bluesky, finra, fred, gdelt, government, sec, x  # noqa: F401
from .base import COLLECTORS

__all__ = ["COLLECTORS"]
