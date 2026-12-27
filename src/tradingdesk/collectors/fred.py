"""FRED: economic figures with every revision, so a past run sees the number known at the time.

Docs: https://fred.stlouisfed.org/docs/api/fred/series_observations.html
"""

from datetime import date, timedelta

from .base import Context, collector, new_york


@collector("fred", "fred_api_key")
def fred(ctx: Context) -> None:
    http = ctx.make_http(min_interval=0.6)
    start = ctx.settings.fred_vintages_from
    for series in ctx.settings.fred_series:
        offset = 0
        while True:
            page = http.json("https://api.stlouisfed.org/fred/series/observations", params={
                "series_id": series, "api_key": ctx.env.fred_api_key.get_secret_value(),
                "file_type": "json", "realtime_start": start.isoformat(), "realtime_end": "9999-12-31",
                "observation_start": start.replace(year=start.year - 2).isoformat(), "offset": offset})
            ctx.save_observations(
                dict(series=series, period_start=o["date"], period_end=o["date"],
                     version=o["realtime_start"], value=o["value"],
                     # FRED gives the release day but not the hour, so wait until it is over.
                     public_at=new_york(date.fromisoformat(o["realtime_start"]) + timedelta(days=1)))
                for o in page["observations"] if o["value"] != ".")  # "." means no figure
            offset += len(page["observations"])
            if offset >= page["count"] or not page["observations"]:
                break
