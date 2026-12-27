"""GDELT: how many news articles worldwide mention each topic, by day.

Docs: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
It asks for at most one request every five seconds, and reports errors as plain text.
"""

import hashlib
from datetime import UTC, datetime, timedelta

from ..http import SourceError
from .base import Context, collector


@collector("gdelt")
def gdelt(ctx: Context) -> None:
    http = ctx.make_http(min_interval=6)
    for topic, config in ctx.settings.topics.items():
        # More than a week returns daily steps. Three months is the longest range allowed.
        page = http.json("https://api.gdeltproject.org/api/v2/doc/doc", params={
            "query": config.gdelt, "mode": "TimelineVolRaw", "format": "json", "timespan": "3m"})
        if not page.get("timeline"):
            raise SourceError(f"GDELT returned no timeline for {topic}")
        # A changed query measures something else, so its counts must not mix with the old ones.
        version = hashlib.sha256(config.gdelt.encode()).hexdigest()[:8]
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
