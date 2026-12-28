"""Other economies, geopolitical risk and shipping lanes. For the app only: no agent and no signal reads them.

World Bank indicators (CC BY 4.0): https://datahelpdesk.worldbank.org/knowledgebase/articles/889392
AI-GPR index (CC BY, Iacoviello and Tong 2026): https://www.matteoiacoviello.com/ai_gpr.html
IMF PortWatch (free with the IMF as source, not for commercial use): https://portwatch.imf.org/pages/data-and-methodology
"""

import csv
import io
from datetime import date, timedelta
from decimal import Decimal

from ..http import SourceError
from .base import Context, collector

# Country: the World Bank's code, and the currency that the Bank of Canada has a rate for, if any.
ECONOMIES = {
    "United States": ("USA", "USD"), "Canada": ("CAN", "CAD"), "China": ("CHN", "CNY"), "Germany": ("DEU", "EUR"), "Japan": ("JPN", "JPY"),
    "India": ("IND", "INR"), "United Kingdom": ("GBR", "GBP"), "France": ("FRA", "EUR"), "Italy": ("ITA", "EUR"), "Brazil": ("BRA", "BRL"),
    "South Korea": ("KOR", "KRW"), "Mexico": ("MEX", "MXN"), "Australia": ("AUS", "AUD"), "Spain": ("ESP", "EUR"), "Indonesia": ("IDN", "IDR"),
    "Turkey": ("TUR", "TRY"), "Netherlands": ("NLD", "EUR"), "Saudi Arabia": ("SAU", "SAR"), "Switzerland": ("CHE", "CHF"), "Poland": ("POL", None),
    "Sweden": ("SWE", "SEK"), "Norway": ("NOR", "NOK"), "South Africa": ("ZAF", "ZAR"), "Vietnam": ("VNM", None),
    "Hong Kong": ("HKG", "HKD"), "Singapore": ("SGP", "SGD"), "Thailand": ("THA", None), "Malaysia": ("MYS", None), "Philippines": ("PHL", None),
    "Argentina": ("ARG", None), "Chile": ("CHL", None), "Colombia": ("COL", None), "Peru": ("PER", "PEN"), "United Arab Emirates": ("ARE", None)}
INDICATORS = {"growth": "NY.GDP.MKTP.KD.ZG", "inflation": "FP.CPI.TOTL.ZG", "unemployment": "SL.UEM.TOTL.ZS", "size": "NY.GDP.MKTP.CD"}
# The lanes that much of the world's trade has no short way around.
LANES = {"chokepoint1": "Suez Canal", "chokepoint2": "Panama Canal", "chokepoint3": "Bosporus Strait", "chokepoint4": "Bab el-Mandeb Strait",
         "chokepoint5": "Malacca Strait", "chokepoint6": "Strait of Hormuz", "chokepoint7": "Cape of Good Hope", "chokepoint8": "Gibraltar Strait",
         "chokepoint9": "Dover Strait", "chokepoint11": "Taiwan Strait"}
PORTWATCH = "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Chokepoints_Data/FeatureServer/0/query"
RISK = "https://www.matteoiacoviello.com/ai_gpr_files/"
PAGE = 1000  # rows that PortWatch sends at once


@collector("world_bank")
def economies(ctx: Context) -> None:
    http, codes = ctx.make_http(min_interval=1), ";".join(code for code, _ in ECONOMIES.values())
    for series, indicator in INDICATORS.items():
        reply = http.json(f"https://api.worldbank.org/v2/country/{codes}/indicator/{indicator}", params={"format": "json", "mrv": 12, "per_page": 1000})
        if not isinstance(reply, list) or len(reply) != 2 or not reply[1]:
            raise SourceError(f"The World Bank sent no figures for {indicator}")
        ctx.save_changed(dict(series=series, entity=r["countryiso3code"], period_start=date(int(r["date"]), 1, 1), period_end=date(int(r["date"]), 12, 31),
                              value=Decimal(str(r["value"]))) for r in reply[1] if r["value"] is not None)


@collector("geopolitical_risk")
def risk(ctx: Context) -> None:
    """A daily index from newspapers, 100 on average from 1985 to 2019, and each country's part of it by month."""
    http, start = ctx.make_http(min_interval=1), (ctx.now - timedelta(days=3 * 366)).date()
    days = [r for r in csv.DictReader(io.StringIO(http.get(RISK + "ai_gpr_data_daily.csv").text)) if date.fromisoformat(r["Date"]) >= start]
    if not days:
        raise SourceError("The geopolitical risk index has no recent days")
    ctx.save_changed(dict(series=series, entity="", period_start=(day := date.fromisoformat(r["Date"])), period_end=day, value=Decimal(r[column]))
                     for r in days for series, column in (("risk", "GPR_AI"), ("oil_risk", "GPR_OIL")) if r[column])
    months = [r for r in csv.DictReader(io.StringIO(http.get(RISK + "ai_gpr_country_monthly.csv").text)) if date.fromisoformat(r["Date"]) >= start]
    ctx.save_changed(dict(series="country_risk", entity=column.removesuffix("_all"), period_start=(day := date.fromisoformat(r["Date"])), period_end=day,
                          value=Decimal(value)) for r in months[-13:] for column, value in r.items() if column.endswith("_all") and value)


@collector("shipping_lanes")
def lanes(ctx: Context) -> None:
    """Ships a day through each lane, counted from their signals. New days come weekly, and recent ones are still corrected."""
    http, start, at = ctx.make_http(min_interval=1), (ctx.since - timedelta(days=30)).date(), 0
    listed = ",".join(f"'{lane}'" for lane in LANES)
    while True:
        reply = http.json(PORTWATCH, params={
            "where": f"portid IN ({listed}) AND date >= '{start}'", "outFields": "date,portid,n_total,n_tanker", "orderByFields": "date,portid",
            "resultOffset": at, "resultRecordCount": PAGE, "f": "json"})
        if "features" not in reply:  # errors come with status 200
            raise SourceError(f"PortWatch: {str(reply.get('error'))[:200]}")
        found = [f["attributes"] for f in reply["features"]]
        ctx.save_changed(dict(series=series, entity=r["portid"], period_start=(day := date.fromisoformat(r["date"])), period_end=day, value=Decimal(r[column]))
                         for r in found for series, column in (("ships", "n_total"), ("tankers", "n_tanker")) if r[column] is not None)
        at += len(found)
        if not found or not reply.get("exceededTransferLimit"):
            break
    if not at:
        raise SourceError("PortWatch sent no days")
