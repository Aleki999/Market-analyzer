"""Collectors, one module per source. Each registers itself with @collector."""

from . import bluesky, fred, gdelt, government, massive, sec, x  # noqa: F401
from .base import COLLECTORS

__all__ = ["COLLECTORS"]
