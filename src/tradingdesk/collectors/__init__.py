"""Collectors, one module per source. Each registers itself with @collector."""

from . import bluesky, economy, feeds, gdelt, government, massive, sec, world_news, x  # noqa: F401
from .base import COLLECTORS

__all__ = ["COLLECTORS"]
