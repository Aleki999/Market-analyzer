"""GDELT: how many news articles worldwide mention each topic, by day.

Docs: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
It asks for at most one request every five seconds, and reports errors as plain text. Connections
often drop, so each topic is tried even if another fails; three months are re-read every time.

Whole days are missing from its data, and its daily total of articles swings several-fold. Compare
topics by their share, articles / all_articles, and never read a missing day as zero.
"""

import hashlib
from datetime import UTC, date, datetime, timedelta

from ..http import Http, SourceError
from .base import Context, collector


def query_version(query: str) -> str:
    return hashlib.sha256(query.encode()).hexdigest()[:8]


@collector("gdelt")
def gdelt(ctx: Context) -> None:
    http = ctx.make_http(min_interval=6)
    failures, days = [], set()
    for topic, config in ctx.settings.topics.items():
        try:
            days |= _save_topic(ctx, http, topic, config.gdelt)
        except SourceError as e:
            failures.append(f"{topic}: {e}")
    if failures:
        raise SourceError("; ".join(failures))
    last = (ctx.now - timedelta(days=1, hours=6)).date()
    missing = [d for i in range(3) if (d := last - timedelta(days=i)) not in days]
    if missing:
        ctx.warning = "GDELT has no data for " + ", ".join(map(str, sorted(missing)))


def _save_topic(ctx: Context, http: Http, topic: str, query: str) -> set[date]:
    # More than a week returns daily steps. Three months is the longest range allowed.
    page = http.json("https://api.gdeltproject.org/api/v2/doc/doc", params={
        "query": query, "mode": "TimelineVolRaw", "format": "json", "timespan": "3m"})
    if not page.get("timeline"):
        raise SourceError("GDELT returned no timeline")
    # A changed query measures something else, so its counts must not mix with the old ones.
    version = query_version(query)
    rows = []
    for point in page["timeline"][0]["data"]:
        start = datetime.strptime(point["date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        settled = start + timedelta(days=1, hours=6)
        if settled <= ctx.now:
            common = dict(entity=topic, version=version, period_start=start.date(),
                          period_end=start.date(), public_at=settled)
            rows.append(dict(series="articles", value=point["value"], **common))
            rows.append(dict(series="all_articles", value=point["norm"], **common))
    ctx.save_observations(rows)
    return {row["period_end"] for row in rows}
