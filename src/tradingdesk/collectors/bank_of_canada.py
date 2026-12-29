"""The Bank of Canada's daily exchange rates. Its terms allow copying them with the Bank named as the source.

Docs: https://www.bankofcanada.ca/valet/docs. The rates are averages for information, not prices to trade at.
"""

import re
from datetime import date, timedelta
from decimal import Decimal

from ..budget import NEW_YORK
from ..http import SourceError
from .base import Context, collector, new_york

URL = "https://www.bankofcanada.ca/valet/observations/group/FX_RATES_DAILY/json"


@collector("bank_of_canada")
def rates(ctx: Context) -> None:
    """Canadian dollars for one of each other currency, once a day at 16:30."""
    start = (ctx.since - timedelta(days=7)).astimezone(NEW_YORK).date()
    found = ctx.make_http().json(URL, params={"start_date": start.isoformat()}).get("observations")
    if not found:
        raise SourceError("The Bank of Canada sent no exchange rates")
    rows = []
    for o in found:
        day = date.fromisoformat(o["d"])
        rows += [dict(series="cad_per", entity=match[1], period_start=day, period_end=day, value=Decimal(cell["v"]), public_at=new_york(day, 16, 30))
                 for name, cell in o.items() if (match := re.fullmatch(r"FX([A-Z]{3})CAD", name)) and cell.get("v")]
    ctx.save_observations(rows)
