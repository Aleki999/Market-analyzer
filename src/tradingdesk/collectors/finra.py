"""FINRA: short interest in every US stock, twice a month.

Docs: https://developer.finra.org/docs. Needs a free public credential. Non-commercial use only.
"""

from datetime import date, timedelta

from sqlalchemy import func, select

from ..http import SourceError
from ..tables import Observation
from .base import Context, collector, new_york

TOKEN_URL = "https://ews.fip.finra.org/fip/rest/ews/oauth2/access_token"
DATA_URL = "https://api.finra.org/data/group/otcMarket/name/consolidatedShortInterest"
PAGE = 5000
SERIES = {"short_shares": "currentShortPositionQuantity",
          "average_daily_volume": "averageDailyVolumeQuantity",
          "days_to_cover": "daysToCoverQuantity"}


def published_by(settled: date) -> date:
    """FINRA publishes 7 business days after settlement. Allow 10 weekdays, to cover holidays."""
    day, left = settled, 10
    while left:
        day += timedelta(days=1)
        left -= day.weekday() < 5
    return day


@collector("finra_short_interest", "finra_client_id", "finra_client_secret")
def short_interest(ctx: Context) -> None:
    http = ctx.make_http(min_interval=0.1)
    token = http.json(TOKEN_URL, method="POST", params={"grant_type": "client_credentials"}, auth=(
        ctx.env.finra_client_id.get_secret_value(),
        ctx.env.finra_client_secret.get_secret_value()))["access_token"]
    with ctx.sessions() as session:
        newest = session.scalar(select(func.max(Observation.period_end)).where(
            Observation.source == ctx.name))
    start = ctx.since.date() if ctx.rebuilding or newest is None else newest + timedelta(days=1)
    rows, offset = [], 0
    while True:
        response = http.request(
            "POST", DATA_URL, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            json={"limit": PAGE, "offset": offset, "dateRangeFilters": [{
                "fieldName": "settlementDate", "startDate": start.isoformat(),
                "endDate": ctx.now.date().isoformat()}]})
        page = response.json() if response.content else []
        for r in page:
            settled = date.fromisoformat(r["settlementDate"][:10])
            rows += [dict(series=name, entity=r["symbolCode"], value=r[column],
                          period_start=settled, period_end=settled, version=r.get("revisionFlag") or "",
                          public_at=new_york(published_by(settled)))
                     for name, column in SERIES.items() if r.get(column) is not None]
        offset += len(page)
        if len(page) < PAGE:
            break
    total = int(response.headers.get("Record-Total", offset))
    if offset != total:
        raise SourceError(f"FINRA sent {offset} of {total} records")
    ctx.save_observations(rows)  # all or nothing, since the next run starts after the newest date
