"""FRED: economic figures with every revision, so a past run sees the number known at the time.

Docs: https://fred.stlouisfed.org/docs/api/fred/series_observations.html
"""

from datetime import date, timedelta

from ..http import SourceError
from .base import NEW_YORK, Context, collector, new_york


@collector("fred", "fred_api_key")
def fred(ctx: Context) -> None:
    http = ctx.make_http(min_interval=0.6)
    start = ctx.settings.fred_vintages_from
    for series in [*ctx.settings.fred_series, *ctx.settings.fred_market_series]:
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


@collector("fred_calendar", "fred_api_key")
def fred_calendar(ctx: Context) -> None:
    """When the configured series are next published.

    Docs: https://fred.stlouisfed.org/docs/api/fred/release_dates.html
    """
    http = ctx.make_http(min_interval=0.6)
    common = {"api_key": ctx.env.fred_api_key.get_secret_value(), "file_type": "json"}
    today = ctx.now.astimezone(NEW_YORK).date()
    releases = {}
    for series in ctx.settings.fred_series:
        page = http.json("https://api.stlouisfed.org/fred/series/release", params={
            **common, "series_id": series})
        releases |= {r["id"]: r["name"] for r in page["releases"]}
    events, future, unlisted = [], False, []
    for release, name in releases.items():
        # Newest first, as future dates are few and the history can be long.
        page = http.json("https://api.stlouisfed.org/fred/release/dates", params={
            **common, "release_id": release, "include_release_dates_with_no_data": "true",
            "sort_order": "desc", "limit": 1000})
        dates = {date.fromisoformat(r["date"]) for r in page["release_dates"]}
        days = [d for d in dates if d >= today]
        future |= bool(days)
        # Daily figures are not events. Look back too, since next year's dates may not be listed yet.
        month = timedelta(days=28)
        if max(sum(today <= d < today + month for d in dates),
               sum(today - month <= d < today for d in dates)) > 6:
            continue
        events += [(day, name) for day in days]
        if not days:
            unlisted.append(name)
    if not future:
        raise SourceError("FRED lists no future release dates")
    if unlisted:
        ctx.warning = "no future dates yet for " + ", ".join(sorted(unlisted))
    ctx.save_calendar(events)
