"""Sample data for looking at the app before the research has run.

It fills a separate database whose name ends in `_demo`. Companies, news and forecasts are invented.
Trades are not: they go through the real simulator (`tradingdesk.paper`), so the account adds up.
"""

import math
import os
import random
from datetime import UTC, date, datetime, timedelta

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from tradingdesk import canada, regions
from tradingdesk.budget import NEW_YORK
from tradingdesk.calendar import next_trading_day, order_day
from tradingdesk.collectors import COLLECTORS
from tradingdesk.collectors.base import new_york
from tradingdesk.collectors.canada import ESTIMATED, REAL
from tradingdesk.collectors.crypto import COINS
from tradingdesk.collectors.world import ECONOMIES, LANES
from tradingdesk.config import ROOT, Settings
from tradingdesk.daily import STEPS
from tradingdesk.evidence import add_evidence
from tradingdesk.paper import settle
from tradingdesk.risk import price_tick
from tradingdesk.tables import (
    AgentRun, Asset, Bar, BreakingEvent, BreakingRead, CalendarEvent, CollectorState, TradingHalt, XPost, Candidate, ChainLink, CollectorRun, CompanyRelation, DailyRun,
    CompanyCode, CompanyEvent, DailyStep, DealFiling, Dividend, HoldingsImport, Note, Observation, Order, OwnerGoals, PriceAlert, Proposal, Question, RiskDecision, Signal, Strategy, StrategyPractice, StrategyRun, Theme, ThemeChain, ThemeUpdate, Thesis, Triage,
    Verdict, Watched, WorldEvent,
)

from . import holdings, queries
from .alternatives import FUNDS as FUNDS_HELD
from .lab import EXAMPLES, task
from .strategy_run import work

DAYS = 100  # trading days of prices that the sample story uses
EARLIER = 170  # more before them, for the long averages
ACCOUNT_DAYS = 34  # trading days since the practice account opened

FUNDS = {"SPY": ("S&P 500 fund", 684, .0004), "QQQ": ("Nasdaq 100 fund", 622, .0006), "IWM": ("Small companies fund", 251, .0001),
         "XLB": ("Materials fund", 91, .0002), "XLC": ("Communication fund", 117, .0003), "XLE": ("Energy fund", 88, -.0004),
         "XLF": ("Financials fund", 54, .0002), "XLI": ("Industrials fund", 156, .0009), "XLK": ("Technology fund", 289, .0007),
         "XLP": ("Consumer staples fund", 78, -.0003), "XLRE": ("Real estate fund", 41, -.0001),
         "XLU": ("Utilities fund", 88, .001), "XLV": ("Health care fund", 153, .0003),
         "XLY": ("Consumer discretionary fund", 238, .0001)}

# Ticker: name, starting price, daily drift, daily swing, millions of shares.
COMPANIES = {
    "NGTX": ("Northgrid Transformers", 61.4, .0046, .019, 118), "ALDS": ("Alder Specialty Steel", 38.2, .0028, .018, 164),
    "KSTL": ("Kestrel Insulating Oils", 17.9, .0021, .021, 72), "HVLC": ("Havelock Cable", 84.6, .0024, .016, 95),
    "PRWS": ("Prairie Switchgear", 29.7, .0009, .022, 60), "CLRP": ("Clearpath Pipe", 44.3, .0022, .017, 88),
    "BRSS": ("Brasswell Valves", 26.8, .0031, .02, 51), "TRNX": ("Trenchline Equipment", 112.5, .0007, .015, 140),
    "ORAX": ("Oravex Capsules", 52.1, .0017, .02, 130), "SNKR": ("Sunday Snacks", 71.9, -.0021, .013, 310),
    "MDWL": ("Meadowell Pharma", 203.4, .0012, .016, 420), "LGHT": ("Lighterage Lines", 33.6, -.0034, .023, 76),
    "PNTN": ("Pontoon Containers", 21.2, -.0018, .022, 98), "SKYF": ("Skyferry Drones", 9.4, .0052, .038, 84),
    "RURL": ("Ruralink Pharmacies", 18.8, .0008, .019, 67), "CELL": ("Cellwright Batteries", 14.6, .0011, .029, 150)}

# Ticker: yearly sales in millions, their growth a year, the share kept as profit.
ACCOUNTS = {"NGTX": (3400, .31, .14), "ALDS": (5200, .08, .07), "KSTL": (610, .12, .1), "HVLC": (4100, .19, .11), "PRWS": (890, .05, .04),
            "CLRP": (2100, .14, .12), "BRSS": (780, .22, .13), "TRNX": (6900, .03, .09), "ORAX": (2700, .17, .16), "SNKR": (9800, -.04, .1),
            "MDWL": (21000, .27, .24), "LGHT": (3900, -.13, .05), "PNTN": (1500, -.06, .12), "SKYF": (95, .74, -.41), "RURL": (2300, .02, .01),
            "CELL": (410, .36, -.08)}

# Listings in Toronto: symbol, name, US ticker, industry, price, daily drift, daily swing. Those with a US ticker get their price from it.
CANADA = [
    ("NGTX", "Northgrid Transformers", "NGTX", "industrials", 0, 0, 0), ("HVLC", "Havelock Cable", "HVLC", "industrials", 0, 0, 0),
    ("KSTL", "Kestrel Insulating Oils", "KSTL", "materials", 0, 0, 0),
    ("MAPL", "Maple Harbour Bank", "", "financials", 97.2, .0006, .009), ("PRLN", "Prairie Loan & Trust", "", "financials", 41.8, .0009, .011),
    ("STLW", "St. Lawrence Insurance", "", "financials", 63.5, .0004, .008), ("CNTR", "Centre Rail", "", "industrials", 163.4, .0002, .01),
    ("TKNA", "Takhini Gold", "", "materials", 12.6, .0042, .026), ("RDCH", "Red Chalk Copper", "", "materials", 31.1, .0025, .022),
    ("ATHB", "Athabasca Bend Energy", "", "energy", 28.7, -.0011, .017), ("PCEP", "Peace Pipelines", "", "energy", 52.9, .0005, .008),
    ("LKMN", "Lakeman Oil", "", "energy", 9.8, -.0019, .024), ("TIMB", "Timberline Grocers", "", "consumer_staples", 118.2, .0003, .009),
    ("SGNY", "Saguenay Software", "", "technology", 86.3, -.0014, .021), ("XIU", "Toronto 60 index fund", "", "fund", 44.6, .0005, .006)]

# Asia, emerging markets and crypto, listed in the US: symbol, name, country, industry, coin, price, daily drift, daily swing.
REGIONS = [
    ("AAXJ", "Asia without Japan fund", "Asia", "fund", "", 92, .0007, .006), ("EWJ", "Japan fund", "Japan", "fund", "", 81, .0004, .006), ("MCHI", "China fund", "China", "fund", "", 64, .0014, .01),
    ("EWT", "Taiwan fund", "Taiwan", "fund", "", 66, .001, .009), ("EWY", "South Korea fund", "South Korea", "fund", "", 95, -.0006, .009), ("INDA", "India fund", "India", "fund", "", 54, -.0002, .006),
    ("EEM", "Emerging markets fund", "Emerging markets", "fund", "", 55, .0006, .006), ("EMXC", "Emerging markets without China fund", "Emerging markets", "fund", "", 71, .0002, .006),
    ("EWZ", "Brazil fund", "Brazil", "fund", "", 32, .0012, .011), ("EWW", "Mexico fund", "Mexico", "fund", "", 68, -.0008, .009), ("EZA", "South Africa fund", "South Africa", "fund", "", 62, .0005, .01),
    ("KTNA", "Kitano Robotics", "Japan", "industrials", "", 74.2, .0021, .015), ("HOSH", "Hoshizora Motors", "Japan", "consumer_discretionary", "", 38.4, -.0012, .014),
    ("LNGW", "Longwater Commerce", "China", "consumer_discretionary", "", 118.6, .0026, .022), ("JADE", "Jade River Games", "China", "communication", "", 41.9, .0008, .021),
    ("TWCS", "Taoyuan Chip Works", "Taiwan", "technology", "", 212.4, .0024, .018), ("HANB", "Hanbit Memory", "South Korea", "technology", "", 66.1, -.0021, .024),
    ("INDS", "Indus Software", "India", "technology", "", 22.7, -.0004, .012), ("MKNG", "Mekong Rides", "Singapore", "industrials", "", 6.3, .0017, .025),
    ("RIOV", "Rio Verde Mining", "Brazil", "materials", "", 14.8, .0019, .019), ("BNCP", "Banco Pampulha", "Brazil", "financials", "", 9.6, .0011, .018), ("SOLN", "Sonora Cement", "Mexico", "materials", "", 8.7, -.0015, .017),
    ("KARO", "Karoo Gold", "South Africa", "materials", "", 27.5, .0031, .024),
    ("IBIT", "Sample Bitcoin fund", "Crypto", "fund", "BTC", 52, .0006, .024), ("ETHA", "Sample Ethereum fund", "Crypto", "fund", "ETH", 24, .0004, .032),
    ("CNHB", "Coin Harbor Exchange", "Crypto", "financials", "", 188, .0016, .033), ("HSHM", "Hashmere Mining", "Crypto", "technology", "", 13.4, -.0024, .042)]

RELEASES = [  # Toronto symbol, headline, sentence, age in days, then the marks: sentiment, industry, topic, relevance
    ("HVLC", "Havelock Cable wins a five-year order from two utilities", "The order is worth C$640 million.", .3, "bullish", "industrials", "grid_spending", 3),
    ("NGTX", "Northgrid opens a transformer plant in Ontario", "The plant in Sudbury will build 60 large transformers a year.", .9, "bullish", "industrials", "transformer_shortage", 3),
    ("TKNA", "Takhini Gold finds more gold below its Yukon mine", "Drilling reached gold 300 metres deeper than before.", 1.1, "bullish", "materials", "gold_mining", 2),
    ("LKMN", "Lakeman Oil cuts its output plan for next year", "The company now expects to pump 9% less oil.", 1.5, "bearish", "energy", "oil_output", 3),
    ("MAPL", "Maple Harbour Bank sets aside less for bad loans", "Provisions fell by a fifth from the quarter before.", 1.9, "bullish", "financials", "bank_lending", 2),
    ("HVLC", "Havelock Cable raises its dividend by 8%", "The board raised the quarterly dividend by 8%.", 2.4, "bullish", "industrials", "grid_spending", 2),
    ("ATHB", "Athabasca Bend Energy delays a pipeline by a year", "The line now opens in 2029.", 2.7, "bearish", "energy", "pipelines", 2),
    ("PCEP", "Peace Pipelines runs at full pressure again", "Repairs finished two weeks early.", 3.6, "bullish", "energy", "pipelines", 2),
    ("RDCH", "Red Chalk Copper gets its last permit", "Work at the mine can start in spring.", 4.8, "bullish", "materials", "copper_supply", 2),
    ("KSTL", "Kestrel Insulating Oils names a new chief financial officer", "The change takes effect on February 1.", 8, "neutral", "materials", "", 1)]

# What the sample news says: ticker or none, outlet, title, sentence that is quoted, age in days.
NEWS = [
    ("NGTX", "Grid Weekly", "Transformer waits stretch to four years as data centers sign up for power",
     "Utilities now wait up to four years for a large power transformer, twice as long as in 2023.", .3),
    ("NGTX", "Northgrid Transformers", "Northgrid books record orders and adds a second plant",
     "Orders on hand rose 46% to $3.1 billion, and the new plant opens in the second quarter.", 46),
    ("ALDS", "Metals Ledger", "Only three mills in North America make the steel transformers need",
     "Alder is one of three North American makers of the electrical steel used in transformer cores.", 6),
    ("ALDS", "Alder Specialty Steel", "Alder annual report",
     "Electrical steel made up 38% of our revenue this year.", 21),
    ("KSTL", "Kestrel Insulating Oils", "Kestrel signs a five-year supply deal with Northgrid",
     "Kestrel will supply all insulating oil for Northgrid's new plant for five years.", 3),
    ("HVLC", "Havelock Cable", "Havelock raises its outlook on grid demand",
     "Power cable for utilities is 61% of our sales and the fastest growing part.", 33),
    ("CLRP", "Public Works Today", "Cities speed up lead pipe replacement ahead of the deadline",
     "Forty-two cities moved their lead pipe replacement forward by at least two years.", .6),
    ("BRSS", "Brasswell Valves", "Brasswell quarterly report",
     "Water utilities bought 54% of the valves we sold this quarter.", 12),
    (None, "Environment desk", "Agency releases $4.2 billion for water pipes",
     "The agency released $4.2 billion in loans and grants for replacing lead service lines.", 1.1),
    ("ORAX", "Pharma Current", "Weight-loss tablets win over patients who avoid injections",
     "Prescriptions for the tablet form passed one million in its first ten weeks.", 14),
    ("SNKR", "Retail Brief", "Snack makers see smaller baskets in homes that take weight-loss drugs",
     "Households with a user bought 9% fewer salty snacks than before.", 13),
    ("LGHT", "Harbor Notes", "Carriers return to the canal as insurance costs fall",
     "Two of the five largest carriers sent their ships back through the canal this month.", .8),
    ("SKYF", "Aviation Monitor", "Regulator clears longer drone flights over farmland",
     "The final rule allows flights beyond the pilot's sight in thinly populated areas from March.", 5),
    ("RURL", "Skyferry Drones", "Skyferry and Ruralink will deliver medicine in nine states",
     "Ruralink will offer drone delivery from 210 pharmacies in nine states.", 6),
    (None, "Central bank watch", "Fed holds rates and signals patience",
     "The committee left its target range unchanged and said it wants to see more progress on inflation.", 5),
    (None, "Labor report", "Hiring cooled again in November",
     "Employers added 71,000 jobs in November, fewer than in October.", 9)]

# What triage says about each item above: sentiment, industry, topic.
MARKS = [("bullish", "industrials", "transformer_shortage"), ("bullish", "industrials", "transformer_shortage"), ("bullish", "materials", "electrical_steel"),
         ("neutral", "materials", "electrical_steel"), ("bullish", "materials", "transformer_shortage"), ("bullish", "industrials", "grid_spending"),
         ("bullish", "industrials", "lead_pipe_replacement"), ("neutral", "industrials", "lead_pipe_replacement"), ("bullish", "industrials", "lead_pipe_replacement"),
         ("bullish", "health_care", "weight_loss_tablets"), ("bearish", "consumer_staples", "weight_loss_tablets"), ("bearish", "industrials", "shipping_rates"),
         ("bullish", "industrials", "drone_delivery"), ("bullish", "consumer_staples", "drone_delivery"), ("neutral", "none", "interest_rates"),
         ("bearish", "none", "hiring")]

# More stories for the home page's brief: ticker, outlet, title, age in days, sentiment, industry, topic, relevance.
SHORT_NEWS = [
    (None, "Harbor Notes", "Port reopens its second terminal", 2.8, None, None, "shipping_rates", 2),  # tagged before marks were asked for
    ("MDWL", "Pharma Current", "Insurer adds Meadowell's weight-loss tablet to its standard plan", .2, "bullish", "health_care", "weight_loss_tablets", 3),
    ("CELL", "Battery Report", "Cellwright delays its Ohio plant by nine months", .4, "bearish", "industrials", "battery_plants", 3),
    ("PNTN", "Harbor Notes", "Container prices fall for the third week in a row", .5, "bearish", "industrials", "shipping_rates", 2),
    ("SNKR", "Retail Brief", "Sunday Snacks cuts its sales outlook for the spring", .7, "bearish", "consumer_staples", "weight_loss_tablets", 3),
    ("PRWS", "Grid Weekly", "Three utilities order switchgear two years ahead", .9, "bullish", "industrials", "grid_spending", 2),
    (None, "Energy desk", "Gas storage ends the year well above normal", 1.2, "bearish", "energy", "gas_storage", 2),
    ("ORAX", "Pharma Current", "Capsule makers run night shifts to keep up with tablet demand", 1.4, "bullish", "health_care", "weight_loss_tablets", 2),
    (None, "Chip Ledger", "Memory prices rise again as data centers stock up", 1.6, "bullish", "technology", "memory_prices", 2),
    (None, "Chip Ledger", "New export rules cover older chip tools", 1.9, "mixed", "technology", "export_rules", 2),
    ("RURL", "Health Wire", "Rural pharmacies win a higher refund rate", 2.2, "bullish", "health_care", "pharmacy_refunds", 2),
    (None, "Cloud Notes", "Cloud companies lift next year's building plans", 2.6, "bullish", "technology", "data_centers", 2),
    (None, "Utility Watch", "Regulator approves faster grid connections", 3.4, "bullish", "utilities", "grid_spending", 2),
    (None, "Utility Watch", "Power demand forecast raised for the third time this year", 4.5, "bullish", "utilities", "grid_spending", 2),
    (None, "Energy desk", "Two refineries shut for repairs", 5.1, "mixed", "energy", "refinery_outages", 2),
    (None, "Utility Watch", "Storm repairs push up costs for two utilities", 5.6, "bearish", "utilities", "storm_damage", 2),
    (None, "Energy desk", "Drillers cut rigs for a fifth week", 6.2, "bearish", "energy", "drilling", 2),
    (None, "Bank Review", "Lenders loosen terms for small firms", 7.5, "bullish", "financials", "bank_lending", 2),
    (None, "Bank Review", "Card losses level off", 8.4, "bullish", "financials", "card_losses", 2),
    (None, "Energy desk", "Oil slips on larger stocks", 9.2, "bearish", "energy", "oil_stocks", 2),
    (None, "Bank Review", "Regional banks raise reserves for offices", 10.3, "bearish", "financials", "office_loans", 2),
    (None, "Energy desk", "Pipeline returns to full pressure", 11.5, "bullish", "energy", "pipelines", 2),
    (None, "Chip Ledger", "Phone makers trim chip orders", 12.4, "bearish", "technology", "phone_demand", 2)]

# Stories about the other markets, as above.
REGION_NEWS = [
    ("TWCS", "Chip Ledger", "Taoyuan Chip Works raises its sales outlook on data center orders", .3, "bullish", "technology", "chip_demand", 3),
    ("HANB", "Chip Ledger", "South Korea's Hanbit delays a memory plant", .8, "bearish", "technology", "memory_prices", 2),
    (None, "Asia desk", "Taiwan speeds up power permits for chip makers", 1.3, "bullish", "technology", "chip_demand", 2),
    ("LNGW", "Asia desk", "China cuts fees for online sellers", .6, "bullish", "consumer_discretionary", "china_retail", 3),
    ("KTNA", "Robot Report", "Kitano wins an order for 4,000 warehouse robots in Japan", 1.8, "bullish", "industrials", "warehouse_robots", 2),
    ("RIOV", "Metals Ledger", "Brazil approves Rio Verde's second copper mine", .5, "bullish", "materials", "copper_supply", 3),
    ("SOLN", "Metals Ledger", "Mexico's builders buy less cement for a third month", 1.5, "bearish", "materials", "cement_demand", 2),
    ("KARO", "Metals Ledger", "Power cuts in South Africa ease for gold miners", 2.4, "bullish", "materials", "mine_power", 2),
    ("CNHB", "Coin Notes", "Coin Harbor wins a crypto licence in three more countries", .4, "bullish", "financials", "crypto_rules", 3),
    ("HSHM", "Coin Notes", "Hashmere switches off a third of its Bitcoin machines", .9, "bearish", "technology", "crypto_mining", 3),
    (None, "Coin Notes", "Senate committee puts off its vote on stablecoins", 1.7, "bearish", "financials", "crypto_rules", 2),
    (None, "Coin Notes", "Two large funds add Ethereum for the first time", 2.2, "bullish", "financials", "crypto_funds", 2)]

# Breaking news: ticker, outlets, title, quote, trading days ago, direction, kind, importance.
BREAKING = [
    ("NGTX", None, "Northgrid agreed to supply transformers worth $900 million to a group of utilities.", "a five-year supply agreement worth $900 million", 0, "bullish", "contract", 3),
    ("CELL", ("Battery Report", "Ohio Ledger"), "Cellwright stopped work at its Ohio plant after a fire.", "work at the plant has stopped", 0, "bearish", "supply", 3),
    ("SKYF", ("Aviation Monitor",), "Skyferry is said to be in talks about a sale.", "is in early talks about a sale", 0, "bullish", "takeover", 2),
    ("SNKR", None, "Sunday Snacks lowered its sales forecast for the year.", "now expects sales to fall by 6%", 6, "bearish", "outlook", 3),
    ("MDWL", None, "The regulator approved a second use of Meadowell's tablet.", "approved the tablet for a second use", 12, "bullish", "regulator", 3),
    ("LGHT", ("Harbor Notes", "Shipping Daily"), "A court ordered Lighterage to pay $120 million over an oil spill.", "ordered to pay $120 million", 19, "bearish", "legal", 2),
    ("BRSS", None, "Brasswell's chief executive is leaving at once.", "resigned with immediate effect", 27, "bearish", "leadership", 2)]

GOLD, NORTHGRID = ("futures", "GC", "Gold futures", "GLD"), ("NGTX", "Northgrid Transformers", "NGTX")
X_POSTS = [
    ("coin_harbor", "crypto", [("crypto", "BTC", "Bitcoin", "BTC")], "bullish", 0), ("pit_notes", "futures", [GOLD], "bearish", 0),
    ("tape_reader", "stocks", [("stocks", *NORTHGRID)], "bullish", 0), ("strike_desk", "options", [("options", "CELL", "Cellwright", "CELL")], "bearish", 0),
    ("coin_harbor", "crypto", [("crypto", "PEBBL", "PEBBL", None)], "unclear", 0), ("tape_reader", "stocks", [], "unclear", 0),
    ("pit_notes", "futures", [GOLD], "bullish", 4), ("coin_harbor", "crypto", [("crypto", "ETH", "Ethereum", "ETH")], "bullish", 7),
    ("tape_reader", "stocks", [("stocks", "MDWL", "Meadowell", "MDWL")], "bullish", 11), ("strike_desk", "options", [("options", *NORTHGRID)], "bullish", 16),
    ("coin_harbor", "crypto", [("crypto", "SOL", "Solana", "SOL")], "bearish", 25)]

THEMES = [
    dict(name="Data centers are outgrowing the power grid", stage="building", direction="bullish", confidence=.78,
         horizon_days=90, seen=26, news=[0, 1, 2],
         summary="New data centers need more power than the grid can deliver, so utilities are ordering transformers and "
                 "cable years ahead. The few companies that make them can raise prices.",
         gains=["Electrical equipment", "Specialty steel", "Cable makers"], loses=["Utilities that must buy late"],
         expected_signs=["More utilities raise their spending plans in January", "Transformer makers report longer waiting times"],
         disproof="Large technology companies cancel or delay data center orders, or waiting times start to shorten.",
         change="A trade report now puts the wait at four years, up from three."),
    dict(name="Cities are replacing lead pipes sooner", stage="emerging", direction="bullish", confidence=.64,
         horizon_days=120, seen=8, news=[6, 8],
         summary="New federal money and a firm deadline are pushing cities to replace lead water pipes years earlier than "
                 "planned. Demand for pipes and valves rises before most investors have noticed.",
         gains=["Pipe and valve makers", "Trenching equipment"], loses=["City budgets"],
         expected_signs=["More cities publish earlier start dates", "Pipe makers report larger orders"],
         disproof="The deadline is moved back, or the money is paid out more slowly than announced.",
         change="The agency released the first $4.2 billion."),
    dict(name="Weight-loss drugs are moving to tablets", stage="building", direction="mixed", confidence=.7,
         horizon_days=90, seen=19, news=[9, 10],
         summary="Tablets reach people who would not take injections. Drug and capsule makers gain, while snack makers sell less.",
         gains=["Drug makers", "Capsule makers"], loses=["Snack makers"],
         expected_signs=["Weekly prescriptions keep rising", "Food companies mention smaller baskets"],
         disproof="Many patients stop within three months, or insurers refuse to pay for tablets.",
         change="Prescriptions passed one million."),
    dict(name="Drones can fly further over farmland", stage="emerging", direction="bullish", confidence=.52,
         horizon_days=60, seen=5, news=[12, 13],
         summary="A final rule allows long drone flights in thinly populated areas from March. Rural pharmacies are the first "
                 "customers.",
         gains=["Drone operators", "Rural pharmacies"], loses=["Local couriers"],
         expected_signs=["More delivery contracts before March"], disproof="A court suspends the rule.",
         change="New theme."),
    dict(name="Ships are returning to the short route", stage="fading", direction="bearish", confidence=.66,
         horizon_days=45, seen=29, news=[11],
         summary="Shorter routes free up ships, so freight prices and the profits of shipping lines fall.",
         gains=["Importers"], loses=["Shipping lines", "Container lessors"],
         expected_signs=["Freight prices fall for a third week"], disproof="Attacks resume and insurers raise prices again.",
         change="Two more carriers went back, and prices already reflect most of it.")]

# Per theme: key, parent, ticker or name, product, mechanism, direction, share of revenue, sure, news item.
CHAINS = {
    0: [("a", None, "NGTX", "Large power transformers", "Utilities order years ahead, so its order book and prices rise.", "bullish", None, .9, 1),
        ("b", "a", "ALDS", "Electrical steel", "Every transformer core needs this steel, and only three mills in North America make it.", "bullish", 38, .8, 3),
        ("c", "a", "KSTL", "Insulating oil", "Large transformers are filled with it, and Northgrid buys from Kestrel alone.", "bullish", None, .75, 4),
        ("d", "b", "Tanager Silicon", "Silicon for steel", "Electrical steel needs high-purity silicon. The company is private.", "bullish", None, .5, 2),
        ("e", None, "HVLC", "Power cable", "New connections to the grid need cable as well as transformers.", "bullish", 61, .85, 5),
        ("f", "e", "PRWS", "Switchgear", "Each new connection needs switches that cut the power safely.", "bullish", None, .6, 0)],
    1: [("a", None, "CLRP", "Water pipes", "Cities buy its pipes when they replace lead lines.", "bullish", None, .8, 6),
        ("b", "a", "BRSS", "Service valves", "Every replaced line gets a new valve.", "bullish", 54, .75, 7),
        ("c", None, "TRNX", "Trenching machines", "Contractors need more machines to open the streets.", "bullish", None, .55, 6)],
    2: [("a", None, "MDWL", "Weight-loss tablets", "It sells the best-known tablet.", "bullish", None, .8, 9),
        ("b", "a", "ORAX", "Capsules and coatings", "It makes the coating that lets the drug survive the stomach.", "bullish", None, .7, 9),
        ("c", None, "SNKR", "Salty snacks", "Households that take the drug buy fewer snacks.", "bearish", None, .65, 10)],
    3: [("a", None, "SKYF", "Drone delivery", "The rule allows the long flights its business depends on.", "bullish", None, .7, 12),
        ("b", "a", "RURL", "Rural pharmacies", "Delivery by drone brings customers who live far away.", "bullish", None, .5, 13)],
    4: [("a", None, "LGHT", "Container shipping", "Shorter trips free up ships, and freight prices fall.", "bearish", None, .75, 11),
        ("b", "a", "PNTN", "Container leasing", "Shipping lines return leased containers when trips get shorter.", "bearish", None, .6, 11)]}

# Ticker, theme, stance, type, probability, benchmark, days, age in trading days, verdict, the skeptic's probability, texts.
FORECASTS = [
    ("NGTX", 0, "bullish", "fundamental", .66, "XLI", 40, 26, "pass", .61, [1],
     "Orders grew 46% and the wait for a transformer is still getting longer. A second plant lets Northgrid turn those orders into sales next year.",
     "The stock has already risen a lot, so much of this may be in the price.", "Orders fall for one quarter, or the new plant is delayed past June.",
     ["The growth in orders is confirmed by the company's own report.", "The price already reflects part of it, so I lowered the odds a little."]),
    ("HVLC", 0, "bullish", "fundamental", .62, "XLI", 60, 17, "pass", .58, [5],
     "Utility cable is most of its sales and the fastest growing part, and the company just raised its outlook.",
     "Copper prices can eat the gain, because contracts pass on higher costs with a delay.", "The company lowers its outlook, or copper rises more than 15%.",
     ["The sales share is stated by the company.", "Copper is a real risk, but contracts limit it."]),
    ("BRSS", 1, "bullish", "fundamental", .63, "XLI", 60, 7, "pass", .59, [7],
     "More than half of its valves go to water utilities, and every replaced lead line needs one. Few analysts cover the company.",
     "Cities are slow buyers, so orders may arrive after this forecast ends.", "The next quarterly report shows no growth in orders from utilities.",
     ["The link from pipes to valves is well supported.", "Timing is the weak point."]),
    ("ALDS", 0, "bullish", "fundamental", .6, "XLB", 60, 2, "weaken", .54, [3, 2],
     "It is one of three makers of a steel that every transformer needs, and that steel is 38% of its sales.",
     "The other 62% of its sales depend on cars, where demand is falling.", "A new mill is announced, or car demand drops faster than steel for the grid grows.",
     ["The shortage is well documented.", "The forecast understates how much the car business can weigh on results."]),
    ("SKYF", 3, "bullish", "event", .57, "IWM", 40, 1, "reject", .46, [12, 13],
     "The new rule removes the biggest limit on its business and takes effect in March.",
     "The company loses money and may sell new shares.", "The rule is suspended, or new shares are sold below today's price.",
     ["The rule was expected for months, and the stock has nearly doubled.", "No source shows how much money the new flights bring in."]),
    ("SNKR", 2, "bearish", "fundamental", .58, "XLP", 60, 5, "pass", .56, [10],
     "Homes that take weight-loss drugs buy 9% fewer salty snacks, and tablets reach far more homes than injections did.",
     "The company can raise prices or sell smaller packs.", "The next report shows sales volumes growing again.",
     ["The effect is measured, but only in a survey."]),
    ("MDWL", 2, "no_view", "fundamental", .5, "XLV", 60, 5, None, None, [9],
     "Demand is strong, but the price already assumes several more years of it. The evidence does not favor either side.",
     "", "", [])]

BUYS = {"NGTX": 25, "HVLC": 16, "BRSS": 6}  # ticker and how many trading days ago it was bought

OVERVIEW = [("industry_trends", [(0, "Large power transformers now take up to four years to arrive"),
                                 (9, "Weight-loss tablets passed one million prescriptions in ten weeks")]),
            ("regulation_spending_courts", [(8, "$4.2 billion was released to replace lead water pipes"),
                                            (12, "Drones may fly beyond the pilot's sight over farmland from March")]),
            ("trade_and_foreign_affairs", [(11, "Two of the five largest carriers are back on the shorter sea route")]),
            ("central_banks", [(14, "The Fed left its interest rate unchanged")]),
            ("growth_inflation_jobs_credit", [(15, "Employers added 71,000 jobs in November, fewer than in October")]),
            ("technology_and_events", [])]

FIGURES = {"DFEDTARU": (3.75, 3.75, 1), "UNRATE": (4.4, 4.3, 30), "CPIAUCSL": (325.4, 324.9, 30), "DGS10": (4.12, 4.15, 1),
           "DGS2": (3.55, 3.56, 1), "PAYEMS": (159_700, 159_629, 30), "DTWEXBGS": (120.8, 121.1, 1)}


def open_demo(url: URL, settings: Settings, now: datetime | None = None) -> sessionmaker[Session]:
    """Create or refill the sample database next to the real one. Its name must end in `_demo`."""
    url = url.set(database=f"{(url.database or 'desk').removesuffix('_demo')}_demo")
    server = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with server.connect() as c:
        if not c.scalar(text("select 1 from pg_database where datname = :name"), {"name": url.database}):
            c.execute(text(f'create database "{url.database}"'))
    server.dispose()
    engine = create_engine(url)
    with engine.begin() as c:
        c.execute(text("drop schema public cascade; create schema public"))
    # The migrations read this variable. It stays set, so nothing in a demo can reach the real database.
    os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
    command.upgrade(Config(ROOT / "alembic.ini"), "head")
    sessions = sessionmaker(engine)
    fill(sessions, settings, now or datetime.now(UTC))
    return sessions


def fill(sessions: sessionmaker[Session], settings: Settings, now: datetime) -> None:
    canada.invent(canada.read(["symbol,name,us,industry", *(",".join(x[:4]) for x in CANADA)]))
    regions.invent(regions.read(["symbol,name,country,industry,coin", *(",".join(x[:5]) for x in REGIONS)]))
    rng = random.Random(11)
    earlier, days = (all_days := _price_days(settings, now))[:EARLIER], all_days[EARLIER:]
    with sessions.begin() as s:
        _prices(s, rng, earlier, days)
        run = _run(s, "macro_research", now - timedelta(hours=2, minutes=9), minutes=4)
        evidence = [_news(s, i, now) for i in range(len(NEWS))]
        _figures(s, now)
        _market(s, now)
        _accounts(s, now)
        _watchlist(s, days, now)
        _events(s, days, now)
        _holdings(s, days, now)
        _canada(s, [*earlier, *days], now)
        _regions(s, [*earlier, *days], now)
        _world(s, now)
        _other(s, days, now)
        overview = [{"area": area, "claims": [_claim(evidence, i, said) for i, said in facts]} for area, facts in OVERVIEW]
        run = _run(s, "macro_themes", now - timedelta(hours=2, minutes=5), minutes=3, output={
            "overview": overview, "upcoming": [], "themes": [], "ended": []})
        s.add_all(Triage(run_id=run.id, evidence_id=i, seen_at=now - timedelta(hours=1), topics=[MARKS[n][2]],
                         tickers=[t] if t else [], rejected_tickers=[], event_type="other", real_world_action=True,
                         relevance=3 - (n % 2), manipulation_risk="low", sentiment=MARKS[n][0], industry=MARKS[n][1])
                  for n, ((t, *_), i) in enumerate(zip(NEWS, evidence)))
        _short_news(s, run, now)
        themes = _themes(s, run, evidence, now)
        links = _chains(s, themes, evidence, now)
        _candidates(s, settings, links, now)
        _collectors(s, settings, now)
        _breaking(s, days, now)
        _daily(s, now)
        theses = _forecasts(s, days, themes, links, evidence, now)
        _view(s, theses, evidence, days, now)
        _question(s, theses, evidence, now)
        _canadian_view(s, days, now)
        _region_views(s, days, now)
    _trades(sessions, settings, days, theses, now)
    with sessions.begin() as s:
        _strategies(s, settings, days, now)


def _price_days(settings: Settings, now: datetime) -> list[date]:
    """The last trading days whose prices would have arrived by now."""
    found, day = [], now.astimezone(NEW_YORK).date()
    while len(found) < DAYS + EARLIER:
        if day.weekday() < 5 and day not in settings.market_holidays and new_york(day, 20, 15) <= now:
            found.append(day)
        day -= timedelta(days=1)
    return found[::-1]


def _prices(s: Session, rng: random.Random, earlier: list[date], days: list[date]) -> None:
    seen = datetime.combine(earlier[0], datetime.min.time(), UTC)
    market = [rng.gauss(0, .007) for _ in days]
    drift_away = sum(market) / len(market)
    market = [m - drift_away for m in market]  # so that the index ends near where it began
    before_story = random.Random(7)  # its own, so that the story stays the same
    for symbol, (name, price, drift, swing, shares) in {
            **{k: (n, p, d, .004, 900) for k, (n, p, d) in FUNDS.items()}, **COMPANIES}.items():
        fund = symbol in FUNDS
        s.add(Asset(symbol=symbol, name=name, kind="ETF" if fund else "CS", exchange="XNYS", first_seen_at=seen))
        if not fund:
            s.add(Observation(source="demo", series="shares_outstanding", entity=symbol, period_start=days[-9],
                              period_end=days[-9], value=shares * 1_000_000, first_seen_at=seen))
        later = price
        for day in reversed(earlier):  # backwards from where the story starts
            opened = later / (1 + drift / 2 + before_story.gauss(0, max(swing, .006)))
            volume = (60e6 if fund else shares * 9_000) * before_story.uniform(.7, 1.5)
            wide = later * swing * .35
            s.add(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=round(opened, 2),
                      high=round(max(opened, later) + wide, 2), low=round(min(opened, later) - wide, 2), close=round(later, 2),
                      volume=round(volume), first_seen_at=new_york(day, 20, 15)))
            later = opened
        for day, shared in zip(days, market):
            before, price = price, price * (1 + drift + shared + rng.gauss(0, 0 if symbol == "SPY" else swing))
            opened = before + (price - before) * rng.uniform(0, .5)
            wide = price * swing * .35
            volume = (60e6 if fund else shares * 9_000) * rng.uniform(.7, 1.5)
            s.add(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=round(opened, 2),
                      high=round(max(opened, price) + wide, 2), low=round(min(opened, price) - wide, 2), close=round(price, 2),
                      volume=round(volume), first_seen_at=new_york(day, 20, 15)))


def _run(s: Session, agent: str, at: datetime, minutes: float = 2, output: dict | None = None) -> AgentRun:
    run = AgentRun(agent=agent, prompt_version="sample", model="claude-opus-5-6", as_of=at, started_at=at,
                   finished_at=at + timedelta(minutes=minutes), inputs={}, input_evidence_ids=[], output=output,
                   billing="plan", cost_usd=0, status="succeeded")
    s.add(run)
    s.flush()
    return run


def _news(s: Session, index: int, now: datetime) -> int:
    ticker, outlet, title, sentence, age = NEWS[index]
    at = now - timedelta(days=age)
    return add_evidence(s, source="sample", kind="news", url=f"https://example.com/news/{index + 1}", author=outlet,
                        title=title, text=f"{title}. {sentence}", published_at=at, first_seen_at=at,
                        tickers=[ticker] if ticker else [])[0]


def _short_news(s: Session, run: AgentRun, now: datetime) -> None:
    for n, (ticker, outlet, title, age, sentiment, industry, topic, relevance) in enumerate([*SHORT_NEWS, *REGION_NEWS]):
        at = now - timedelta(days=age)
        item, _ = add_evidence(s, source="sample", kind="news", url=f"https://example.com/brief/{n + 1}", author=outlet, title=title, text=f"{title}.",
                               published_at=at, first_seen_at=at, tickers=[ticker] if ticker else [])
        s.add(Triage(run_id=run.id, evidence_id=item, seen_at=now - timedelta(hours=1), topics=[topic], tickers=[ticker] if ticker else [],
                     rejected_tickers=[], event_type="other", real_world_action=True, relevance=relevance, manipulation_risk="low",
                     sentiment=sentiment, industry=industry))
    for topic, count, usual, value in (("transformer_shortage", 14, 4.2, 4.8), ("weight_loss_tablets", 11, 4.0, 3.5), ("lead_pipe_replacement", 6, 1.7, 3.3),
                                       ("shipping_rates", 9, 4.6, 2.1), ("interest_rates", 12, 11.0, .3)):
        s.add(Signal(as_of=now - timedelta(minutes=50), entity_type="topic", entity=topic, name="mention_z", source="sample", value=value,
                     detail={"count": count, "expected": usual, "baseline_days": 28}))


def _claim(evidence: list[int], index: int, statement: str | None = None) -> dict:
    return {"statement": statement or NEWS[index][3], "evidence_id": evidence[index], "quote": NEWS[index][3]}


def _market(s: Session, now: datetime) -> None:
    """An invented VIX and high-yield spread that rise when the sample S&P 500 swings and falls."""
    rng = random.Random(11)
    rows = [(start.astimezone(NEW_YORK).date(), close) for start, close in
            s.query(Bar.start, Bar.close).filter(Bar.symbol == "SPY").order_by(Bar.start)]
    while rows[0][0] > now.date() - timedelta(days=580):  # further back than the sample prices go
        day, close = rows[0]
        rows.insert(0, (day - timedelta(days=3 if day.weekday() == 0 else 1), close / (1 + rng.gauss(.0004, .007))))
    closes = [close for _, close in rows]
    for i in range(20, len(rows)):
        day = rows[i][0]
        moves = [closes[j] / closes[j - 1] - 1 for j in range(i - 14, i + 1)]
        nerves = 1600 * (sum(m * m for m in moves) / len(moves)) ** .5 - 60 * sum(moves)
        for series, value in (("SP500", closes[i] * 10), ("VIXCLS", max(10.5, 5 + nerves * .9 + rng.gauss(0, .5))),
                              ("BAMLH0A0HYM2", 2.6 + nerves * .04 + rng.gauss(0, .03))):
            s.add(Observation(source="fred", series=series, period_start=day, period_end=day, value=round(value, 2),
                              first_seen_at=new_york(day, 23)))


def _figures(s: Session, now: datetime) -> None:
    for series, (value, before, step) in FIGURES.items():
        day = now.date() - timedelta(days=3 if step == 1 else 27)
        for on, number in ((day, value), (day - timedelta(days=step), before), (day - timedelta(days=365), value / 1.027)):
            s.add(Observation(source="fred", series=series, period_start=on, period_end=on, value=number,
                              first_seen_at=now - timedelta(days=2)))
    rng = random.Random(5)
    for series in ("DGS10", "DGS2", "DTWEXBGS"):  # the days before, for their charts
        value, step = FIGURES[series][1], .3 if series == "DTWEXBGS" else .03
        for back in range(5, 330):
            day = now.date() - timedelta(days=back)
            value += rng.gauss(0, step)
            if day.weekday() < 5:
                s.add(Observation(source="fred", series=series, period_start=day, period_end=day, value=round(value, 2), first_seen_at=now - timedelta(days=2)))
    today = now.astimezone(NEW_YORK).date()
    for ahead, name in ((2, "Pending home sales"), (4, "Weekly jobless claims"), (9, "Jobs report"), (12, "Consumer prices")):
        s.add(CalendarEvent(source="sample", name=name, day=today + timedelta(days=ahead), first_seen_at=now - timedelta(days=9)))


def _accounts(s: Session, now: datetime) -> None:
    """Three years of reports as companies file them: quarters, then the whole year, and cash flows since January."""
    today, rng = now.date(), random.Random(5)
    for ticker, (sales, growth, margin) in ACCOUNTS.items():
        for year in range(today.year - 3, today.year + 1):
            so_far = dict.fromkeys(("Revenues", "GrossProfit", "OperatingIncomeLoss", "NetIncomeLoss", "NetCashProvidedByUsedInOperatingActivities",
                                    "PaymentsToAcquirePropertyPlantAndEquipment"), 0)
            for quarter, end in enumerate((date(year, 3, 31), date(year, 6, 30), date(year, 9, 30), date(year, 12, 31)), 1):
                if end + timedelta(days=45) > today:
                    break
                sold = sales * 1e6 / 4 * (1 + growth) ** ((end - today).days / 365) * rng.uniform(.96, 1.04)
                profit = sold * margin * rng.uniform(.85, 1.15)
                for name, amount in zip(so_far, (sold, sold * (abs(margin) + .22), profit * 1.35, profit, profit * 1.2 + sold * .03, sold * .05)):
                    so_far[name] += round(amount, -3)
                    whole = name.startswith(("NetCash", "Payments")) or quarter == 4
                    start = date(year, 1, 1) if whole else date(year, 3 * quarter - 2, 1)
                    _reported(s, ticker, name, start, end, so_far[name] if whole else round(amount, -3))
                for name, amount in (("CashAndCashEquivalentsAtCarryingValue", sales * .12), ("LongTermDebt", sales * .3),
                                     ("StockholdersEquity", sales * (.5 + .1 * (year - today.year))), ("InventoryNet", sales * .14)):
                    _reported(s, ticker, name, end, end, round(amount * 1e6 * rng.uniform(.95, 1.05), -3))


def _reported(s: Session, ticker: str, name: str, start: date, end: date, value: float) -> None:
    s.add(Observation(source="demo", series=f"{name}:USD", entity=ticker, period_start=start, period_end=end, value=value,
                      first_seen_at=datetime.combine(end + timedelta(days=40), datetime.min.time(), UTC)))


def _events(s: Session, days: list[date], now: datetime) -> None:
    """Results every 13 weeks, a few trades by insiders, large owners and dividends."""
    rng, today = random.Random(3), days[-1]

    def event(ticker, kind, form, at, **data):
        n = s.query(CompanyEvent).count() + 1
        s.add(CompanyEvent(ticker=ticker, cik=1, accession=f"0000000000-26-{n:06}", kind=kind, form=form, filed_at=at, first_seen_at=at, data=data))
        s.flush()

    for i, ticker in enumerate(ACCOUNTS):
        ahead = 5 + 9 * i % 80  # days until the next results
        for back in range(1, 9):
            event(ticker, "results", "8-K", new_york(today + timedelta(days=ahead - 91 * back), 16 if i % 2 else 7, 15))
        price = s.query(Bar.close).filter(Bar.symbol == ticker, Bar.start == new_york(days[-1])).scalar()
        for name, role, back, buys, shares in (("Marlow Ines T", "Chief Executive Officer", 20 + 5 * i, i % 3 != 1, 4000), ("OKAFOR DEAN JR", "Director", 47 + 3 * i, i % 4 == 0, 1500),
                                               ("Lindqvist Sara", "Chief Financial Officer", 130 + i, False, 9000)):
            day = today - timedelta(days=back)
            event(ticker, "insider", "4", new_york(day + timedelta(days=1), 18), name=name, role=role, plan=not buys and i % 2 == 0, trades=[
                {"day": day.isoformat(), "code": "P" if buys else "S", "got": buys, "shares": shares, "price": round(price * rng.uniform(.8, 1), 2), "left": 60000}])
        for name, percent, active in (("Harrowgate Index Funds", 9.4 - i % 3, False), ("Quillon Partners", 5.3 + i % 2, i % 5 == 0)):
            day = today - timedelta(days=60 + i)
            event(ticker, "owner", "SCHEDULE 13D" if active else "SCHEDULE 13G", new_york(day, 17), name=name, percent=round(percent, 1),
                  shares=round(COMPANIES[ticker][4] * 1e4 * percent), day=day.isoformat(), active=active)
    for ticker, amount in (("SPY", 1.8), ("XLU", .62), ("MDWL", 1.15), ("ALDS", .22), ("SNKR", .41), ("HVLC", .18)):
        for quarter in range(-1, 5):
            ex = today + timedelta(days=9 - 91 * (quarter + 1))
            s.add(Dividend(ticker=ticker, ex_day=ex, pay_day=ex + timedelta(days=20), amount=round(amount * (1 - .02 * max(quarter, 0)), 4),
                           currency="USD", a_year=4, first_seen_at=now - timedelta(days=9)))


def _holdings(s: Session, days: list[date], now: datetime) -> None:
    """What the owner holds in two invented accounts, read from files as the app reads them."""
    codes = {"NGTX": 3612, "ALDS": 3312, "HVLC": 3357, "BRSS": 3490, "MDWL": 2834, "ORAX": 2834, "SNKR": 2096, "TRNX": 3531, "SKYF": 3721, "CLRP": 3317,
             "CELL": 3690, "RURL": 5912, "LGHT": 4412, "PNTN": 7359, "KSTL": 2990, "PRWS": 3613}
    s.add_all(CompanyCode(ticker=t, code=c, title="", first_seen_at=now) for t, c in codes.items())
    for back in range(600):
        if (day := now.date() - timedelta(days=back)).weekday() < 5:
            s.add_all(Observation(source="bank_of_canada", series="cad_per", entity=c, period_start=day, period_end=day, first_seen_at=now - timedelta(days=back),
                                  value=round(v * (1 + .03 * math.sin(back / 60 + i) + .004 * math.sin(back * 1.7 + i * i)), 6)) for i, (c, v) in enumerate(
                                      {"USD": 1.37, "EUR": 1.6, "GBP": 1.83, "JPY": .0091, "CNY": .193, "MXN": .0745, "INR": .0162, "KRW": .00098, "BRL": .25, "ZAR": .078, "HKD": .176, "SGD": 1.06, "AUD": .9, "CHF": 1.71}.items()))
    s.flush()
    first = """Account Name,Symbol,Exchange,Name,Security Type,Quantity,Market Price,Market Price Currency,Book Value (CAD),Market Value,Market Value Currency
TFSA,NGTX,NYSE,Northgrid Transformers,EQUITY,40,88.10,USD,3650,3524,USD
TFSA,MDWL,NYSE,Meadowell Pharma,EQUITY,12,204.00,USD,3180,2448,USD
TFSA,MAPL,TSX,Maple Harbour Bank,EQUITY,55,96.40,CAD,4620,5302,CAD
RRSP,SPY,NYSE,S&P 500 fund,EXCHANGE_TRADED_FUND,9,640.00,USD,6900,5760,USD
RRSP,XLU,NYSE,Utilities fund,EXCHANGE_TRADED_FUND,30,101.00,USD,3550,3030,USD
RRSP,SNKR,NYSE,Sunday Snacks,EQUITY,35,52.00,USD,3020,1820,USD
RRSP,CAD,,Cash,CASH,1850,1,CAD,1850,1850,CAD"""
    second = """Equity Symbol,Equity Description,Quantity,Cost/share,Market price,Market value,Currency
HVLC,Havelock Cable,20,74.10,78.20,1564,USD
CNTR.TO,Centre Rail,24,151.30,162.75,3906,CAD"""
    for name, text_, age in (("Wealthsimple", first, 6), ("Questrade", second, 5)):
        rows, _, _ = holdings.read(text_, "CAD")
        queries.find_listings(s, rows)
        s.add(HoldingsImport(name=name, imported_at=now - timedelta(days=age), day=now.date() - timedelta(days=age), rows=rows))
    s.add_all([Note(ticker="NGTX", text="Bought because the wait for transformers keeps growing. Sell if two reports in a row show fewer orders.", written_at=now - timedelta(days=40)),
               Note(ticker=None, text="Keep at least three months of expenses outside the market.", written_at=now - timedelta(days=12))])


def _canada(s: Session, days: list[date], now: datetime) -> None:
    """Prices in Toronto, press releases and Canada's economy. As in reality, companies with a US listing get their price from it."""
    rng, first = random.Random(23), new_york(days[0], 20)
    rates = dict(s.query(Observation.period_end, Observation.value).filter(Observation.series == "cad_per", Observation.entity == "USD").all())
    for code, _, us, _, price, drift, swing in CANADA:
        symbol = code + canada.SUFFIX
        if us:
            for b in s.query(Bar).filter(Bar.symbol == us, Bar.timeframe == "1Day").all():
                rate = float(rates[b.start.astimezone(NEW_YORK).date()])
                s.add(Bar(symbol=symbol, timeframe="1Day", feed=ESTIMATED, start=b.start, open=round(b.open * rate, 2), high=round(b.high * rate, 2),
                          low=round(b.low * rate, 2), close=round(b.close * rate, 2), volume=b.volume, first_seen_at=b.first_seen_at))
            for o in s.query(Observation).filter(Observation.entity == us, Observation.series.endswith(":USD")).all():
                s.add(Observation(source="canadian_accounts", series=o.series, entity=symbol, version=o.version, period_start=o.period_start, period_end=o.period_end,
                                  value=o.value, first_seen_at=o.first_seen_at))
            continue
        for day in reversed(days):  # backwards from the price of today
            opened = price / (1 + drift + rng.gauss(0, swing))
            wide = price * swing * .3
            s.add(Bar(symbol=symbol, timeframe="1Day", feed=REAL, start=new_york(day), open=round(opened, 2), high=round(max(opened, price) + wide, 2),
                      low=round(min(opened, price) - wide, 2), close=round(price, 2), volume=round(1.4e6 * rng.uniform(.7, 1.5)), first_seen_at=new_york(day, 20, 15)))
            price = opened
    s.add_all(Watched(ticker=t, added_at=first + timedelta(minutes=i)) for i, t in enumerate(("MAPL.TO", "TKNA.TO", "HVLC.TO")))
    s.add(PriceAlert(ticker="TKNA.TO", rises=True, price=14, set_at=new_york(days[-15], 20)))
    run = _run(s, "triage", now - timedelta(hours=1))
    for i, (code, headline, sentence, age, sentiment, industry, topic, relevance) in enumerate(reversed(RELEASES)):
        at, x = now - timedelta(days=age), canada.find(code + canada.SUFFIX)
        item, _ = add_evidence(s, source="canadian_filings", kind="filing", url=f"https://example.com/releases/{i + 1}", author=x.name, title=headline,
                               text=f"{headline}. {sentence}", published_at=at, first_seen_at=at, tickers=[t for t in (x.us, x.symbol) if t])
        s.add(Triage(run_id=run.id, evidence_id=item, seen_at=now - timedelta(hours=1), topics=[topic] if topic else [], tickers=[x.us] if x.us else [], rejected_tickers=[x.symbol],
                     event_type="other", real_world_action=True, relevance=relevance, manipulation_risk="low", sentiment=sentiment, industry=industry))
    today, month = now.astimezone(NEW_YORK).date(), now.date().replace(day=1)
    for back in range(0, 420, 7):
        day = today - timedelta(days=back)
        for name, value in (("policy_rate", 2.25 if back < 90 else 2.5), ("prime_rate", 4.45 if back < 90 else 4.7), ("mortgage_5_years", 6.09),
                            ("commodities", 640 - back * .12 + 9 * math.sin(back / 30))):
            s.add(Observation(source="canadian_economy", series=name, period_start=day, period_end=day, value=round(value, 2), first_seen_at=first))
    for back in range(1, 15):
        day = date(month.year - (back - month.month + 12) // 12, (month.month - back - 1) % 12 + 1, 1)
        for name, value in (("consumer_prices", 166.4 / 1.0018 ** back), ("core_inflation", 2.4 + .05 * back)):
            s.add(Observation(source="canadian_economy", series=name, period_start=day, period_end=day, value=round(value, 2), first_seen_at=first))


def _world(s: Session, now: datetime) -> None:
    """Invented figures for the world page, shaped like the real ones."""
    rng, today = random.Random(9), now.date()

    def figure(source, series, entity, start, end, value):
        s.add(Observation(source=source, series=series, entity=entity, period_start=start, period_end=end, value=round(value, 2), first_seen_at=now))

    for i, (code, _) in enumerate(ECONOMIES.values()):
        for series, middle, wide in (("growth", 2.2, 1.6), ("inflation", 3.1, 1.4), ("unemployment", 5.6, 1.8), ("size", 28e12 / (i + 1) ** 1.2, 0)):
            figure("world_bank", series, code, date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), middle + rng.uniform(-wide, wide))
    for back in range(400):
        day = today - timedelta(days=20 + back)
        figure("geopolitical_risk", "risk", "", day, day, max(20, 165 + 40 * math.sin(back / 50) + rng.gauss(0, 35)))
    for country, part in (("USA", 84), ("Russia", 41), ("China", 33), ("Iran", 28), ("Ukraine", 25), ("Israel", 17), ("France", 5)):
        figure("geopolitical_risk", "country_risk", country, today.replace(day=1) - timedelta(days=31), today.replace(day=1) - timedelta(days=31), part)
    for (lane, _), usual, now_part in zip(LANES.items(), (48, 33, 104, 51, 212, 96, 74, 141, 165, 240), (1.32, 1.04, .97, 1.41, 1.02, .88, .79, 1.01, .99, 1)):
        for back in range(8, 400):
            figure("shipping_lanes", "ships", lane, today - timedelta(days=back), today - timedelta(days=back),
                   round(usual * (now_part if back < 45 else 1) * rng.uniform(.88, 1.12)))


def _regions(s: Session, days: list[date], now: datetime) -> None:
    rng = random.Random(31)
    for symbol, name, _, industry, _, last, drift, swing in REGIONS:
        s.add(Asset(symbol=symbol, name=name, kind="ETF" if industry == "fund" else "ADRC", exchange="XNYS", first_seen_at=new_york(days[0], 20)))
        price = last
        for day in reversed(days):
            opened = price / (1 + rng.gauss(drift, swing))
            s.add(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=round(opened, 2), high=round(max(opened, price) * 1.004, 2), low=round(min(opened, price) * .996, 2),
                      close=round(price, 2), volume=round(2e6 * rng.uniform(.7, 1.5)), first_seen_at=new_york(day, 20, 15)))
            price = opened
    s.add_all(Watched(ticker=t, added_at=now - timedelta(days=3)) for t in ("TWCS", "RIOV", "CNHB"))
    rows, _, _ = holdings.read("""Symbol,Name,Security Type,Quantity,Market Price,Market Value,Market Value Currency,Book Value (Market)
TWCS,Taoyuan Chip Works,EQUITY,6,205.10,1230.60,USD,1010
IBIT,Sample Bitcoin fund,EXCHANGE_TRADED_FUND,20,50.20,1004,USD,1120
ETH,Ethereum,CRYPTOCURRENCY,0.4,3050,1220,USD,900""", "USD")
    queries.find_listings(s, rows)
    s.add(HoldingsImport(name="Interactive Brokers", imported_at=now - timedelta(days=4), day=now.date() - timedelta(days=4), rows=rows))


def _other(s: Session, days: list[date], now: datetime) -> None:
    """Invented prices of coins and funds, and invented takeovers."""
    rng = random.Random(21)
    stocks = dict(s.query(Bar.start, Bar.close).filter(Bar.symbol == "SPY"))
    for (coin, _), price in zip(COINS.items(), (91200, 3120, 2.05, 148, .17, .44, 13.8, 15.2, 84, 512)):
        for back in range(1, 400):
            day = now.date() - timedelta(days=back)
            s.add(Observation(source="massive_crypto", series="crypto_close", entity=coin, period_start=day, period_end=day, value=round(price, 6), first_seen_at=now))
            price /= math.exp(rng.gauss(.0008, .032 if coin == "BTC" else .045))
    for (fund, _), price, follows in zip(FUNDS_HELD.items(), (402, 58, 31, 74, 27, 24, 91, 62, 71, 68, 14, 88, 109, 80), (.1, .3, .6, .3, .1, .3, .8, .7, .8, 1.3, .8, -.4, 0, .5)):
        starts = sorted(stocks)
        for start, before in zip(starts[::-1], [*starts[-2::-1], None]):
            if s.query(Bar.id).filter(Bar.symbol == fund, Bar.start == start).first() is None:
                s.add(Bar(symbol=fund, timeframe="1Day", feed="US", start=start, open=price, high=price * 1.004, low=price * .996, close=round(price, 2), volume=2e6,
                          first_seen_at=start + timedelta(hours=16)))
            if before:
                price /= 1 + follows * (stocks[start] / stocks[before] - 1) + rng.gauss(.0002, .006)
    for fund, name, price, follows in (("DIA", "Dow 30 fund", 486, .8), ("ONEQ", "Nasdaq Composite fund", 92, 1.2), ("VTI", "Whole market fund", 337, 1)):
        s.add(Asset(symbol=fund, name=name, kind="ETF", exchange="XNYS", first_seen_at=now))
        starts = sorted(stocks)
        for start, before in zip(starts[::-1], [*starts[-2::-1], None]):
            s.add(Bar(symbol=fund, timeframe="1Day", feed="US", start=start, open=price, high=price * 1.004, low=price * .996, close=round(price, 2), volume=5e6,
                      first_seen_at=start + timedelta(hours=16)))
            if before:
                price /= 1 + follows * (stocks[start] / stocks[before] - 1) + rng.gauss(0, .002)
    known = {t: name for t, name in s.query(Asset.symbol, Asset.name)}
    s.add_all(Asset(symbol=fund, name=f"{name} fund", kind="ETF", exchange="XNYS", first_seen_at=now) for fund, (name, _) in FUNDS_HELD.items() if fund not in known)

    def party(cik, name, ticker=None, about=False, shell=False):
        return {"cik": cik, "name": known.get(ticker, name), "ticker": ticker, "about": about, "shell": shell}

    for i, (form, ago, *parties) in enumerate((
            ("425", 24, party(1, "", "MDWL", True), party(2, "", "CELL")), ("S-4", 6, party(2, "", "CELL", True)),
            ("SC TO-T", 9, party(3, "", "SNKR", True), party(4, "Eastgate Sportswear AG")), ("SC 14D9", 3, party(3, "", "SNKR", True)),
            ("DEFM14A", 2, party(5, "", "LGHT", True)), ("425", 11, party(6, "Quarry Lane Acquisition Corp.", None, True, True), party(7, "Fernhill Batteries, Inc.")))):
        at = now - timedelta(days=ago, hours=i)
        s.add(DealFiling(accession=f"0000000000-26-{i:06}", form=form, filed_at=at, parties=parties, first_seen_at=at))


def _watchlist(s: Session, days: list[date], now: datetime) -> None:
    set_at = new_york(days[-15], 20)
    s.add_all(Watched(ticker=t, added_at=set_at + timedelta(minutes=i)) for i, t in enumerate(("NGTX", "MDWL", "CELL", "XLU")))
    s.add_all(Watched(ticker=t, added_at=set_at + timedelta(hours=1, minutes=i), flagged=t in ("SPY", "FX:USDCAD", "COIN:BTC")) for i, t in enumerate(
        ("SPY", "QQQ", "INDEX:VIX", "GLD", "USO", "FX:USDCAD", "FX:EURUSD", "FX:USDJPY", "RATE:US10Y", "COIN:BTC", "COIN:ETH")))
    for ticker, rises, times in (("NGTX", True, 1.04), ("CELL", False, .7), ("MDWL", True, 1.5)):
        close = s.query(Bar.close).filter(Bar.symbol == ticker, Bar.start == new_york(days[-15])).scalar()
        s.add(PriceAlert(ticker=ticker, rises=rises, price=round(close * times, 2), set_at=set_at, told_at=now if ticker == "NGTX" else None))


def _breaking(s: Session, days: list[date], now: datetime) -> None:
    for i, (ticker, outlets, headline, quote, ago, direction, kind, importance) in enumerate(BREAKING):
        at = now - timedelta(minutes=25 + 40 * i) if not ago else new_york(days[-ago - 1], 8, 20)
        run, ids = _run(s, "breaking", at), []
        for n, name in enumerate(outlets or (None,)):
            title = f"{COMPANIES[ticker][0]}: 8-K (Entry into a Material Definitive Agreement)" if name is None else f"{headline.rstrip('.')} ({name})"
            evidence, _ = add_evidence(s, source="sec_filings" if name is None else "headlines", kind="news" if name else "filing", author=name or COMPANIES[ticker][0],
                                       url=f"https://example.com/breaking/{i}-{n}", title=title, text=f"The company said {quote}.", tickers=[ticker],
                                       published_at=at - timedelta(minutes=4), first_seen_at=at)
            s.add(BreakingRead(evidence_id=evidence, run_id=run.id, read_at=at, companies=[{"ticker": ticker, "direction": direction}]))
            ids.append(evidence)
        by = "official" if outlets is None else "outlets" if len(outlets) > 1 else None
        s.add(BreakingEvent(ticker=ticker, direction=direction, event_type=kind, importance=importance, headline=headline, evidence_ids=ids, made_at=at,
                            claims=[{"statement": headline, "evidence_id": ids[0], "quote": quote}], confirmed_at=at if by else None, confirmed_by=by,
                            told_at=at if by and importance == 3 else None))
    at, ids = now - timedelta(hours=3), []
    for n, (outlet, title) in enumerate((("Harbor Notes", "Storm surge closes the port of Port Calder"), ("Coastal Wire", "Ships turn back as floods shut Port Calder"))):
        ids.append(add_evidence(s, source="world_events", kind="news", author=outlet, url=f"https://example.com/world/{n}", title=title, text="The port is closed until further notice.",
                                published_at=at - timedelta(minutes=20), first_seen_at=at)[0])
    s.add(WorldEvent(subject="Calder", sites=64, evidence_ids=ids, found_at=at, run_id=_run(s, "world_event", at).id, read_at=at, importance=3, confirmed_at=at, confirmed_by="outlets", told_at=at,
                     headline="A storm surge closed Port Calder, a large container port.", claims=[{"statement": "The port is closed", "evidence_id": ids[0], "quote": "The port is closed until further notice"}],
                     effects=[{"ticker": "LGHT", "company": "Lighterage", "direction": "bearish", "why": "Its barges load in Port Calder and can't work while it is closed.", "tie": "direct"},
                              {"ticker": "SNKR", "company": "Sunday Snacks", "direction": "unclear", "why": "It imports through the port but may have enough in stock.", "tie": "indirect"}]))
    s.add(TradingHalt(symbol="CELL", reason="LUDP", halted_at=now - timedelta(minutes=58), first_seen_at=now - timedelta(minutes=57)))
    for i, (account, market, about, direction, ago) in enumerate(X_POSTS):
        at = now - timedelta(minutes=12 + 35 * i) if not ago else new_york(days[-ago - 1], 11, 5)
        evidence, _ = add_evidence(s, source="x_breaking", kind="social", external_id=f"demo-{i}", url=f"https://example.com/post/{i}", title="",
                                   text="A made-up post.", published_at=at, first_seen_at=at)
        s.add(XPost(evidence_id=evidence, account=account, market=market, direction=direction, posted_at=at, seen_at=at, told_at=at if about else None,
                    links=[dict(zip(("market", "symbol", "name", "follows"), x)) for x in about]))
    s.add(CollectorState(collector="_monitor", state={"at": now.isoformat(), "problem": None}))


def _themes(s: Session, run: AgentRun, evidence: list[int], now: datetime) -> list[Theme]:
    found = []
    for rank, t in enumerate(THEMES, 1):
        first = now - timedelta(days=t["seen"])
        theme = Theme(run_id=run.id, name=t["name"], first_seen_at=first)
        s.add(theme)
        s.flush()
        fields = {k: v for k, v in t.items() if k not in ("seen", "news")} | {
            "claims": [_claim(evidence, i) for i in t["news"]]}
        if t["seen"] > 7:  # how it looked when it was first found
            old = _run(s, "macro_themes", first)
            s.add(ThemeUpdate(theme_id=theme.id, run_id=old.id, as_of=first, rank=rank, **fields | {
                "stage": "building" if t["stage"] == "fading" else "emerging",
                "confidence": round(t["confidence"] - .14, 2), "change": "New theme."}))
        s.add(ThemeUpdate(theme_id=theme.id, run_id=run.id, as_of=run.as_of, rank=rank, **fields))
        found.append(theme)
    return found


def _chains(s: Session, themes: list[Theme], evidence: list[int], now: datetime) -> dict[str, ChainLink]:
    links: dict[str, ChainLink] = {}
    for index, rows in CHAINS.items():
        run = _run(s, "chain_links", now - timedelta(hours=1, minutes=50 - 5 * index))
        s.add(ThemeChain(theme_id=themes[index].id, run_id=run.id, as_of=run.as_of, stage=THEMES[index]["stage"]))
        made: dict[str, ChainLink] = {}
        for key, parent, who, product, why, direction, share, sure, item in rows:
            name = COMPANIES[who][0] if who in COMPANIES else who
            link = ChainLink(
                run_id=run.id, theme_id=themes[index].id, parent_link_id=made[parent].id if parent else None,
                hop=made[parent].hop + 1 if parent else 1, need=product, product=product, company=name,
                ticker=who if who in COMPANIES else None, mechanism=why, direction=direction, revenue_exposure_pct=share,
                effect="results", confidence=sure, claims=[_claim(evidence, item)], created_at=run.as_of)
            s.add(link)
            s.flush()
            made[key] = links[who] = link
    for company, relation, other, item in (("NGTX", "supplier", "KSTL", 4), ("NGTX", "supplier", "ALDS", 2),
                                           ("SKYF", "customer", "RURL", 13)):
        s.add(CompanyRelation(
            run_id=run.id, evidence_id=evidence[item], company=COMPANIES[company][0], company_key=COMPANIES[company][0].lower(),
            ticker=company, relation=relation, other=COMPANIES[other][0], other_key=COMPANIES[other][0].lower(),
            other_ticker=other, quote=NEWS[item][3], source_date=now - timedelta(days=NEWS[item][4]), first_seen_at=now))
    return links


def _candidates(s: Session, settings: Settings, links: dict[str, ChainLink], now: datetime) -> None:
    listed = sorted((k for k in links.values() if k.ticker), key=lambda k: (-k.confidence, k.ticker))
    s.add_all(Candidate(as_of=now - timedelta(hours=1), ticker=k.ticker, theme_id=k.theme_id, link_id=k.id, direction=k.direction,
                        small_risky=k.ticker == "SKYF", score=round(k.confidence * .5, 3), rank=i, selected=i <= 4,
                        detail={"company": k.company, "hop": k.hop}) for i, k in enumerate(listed, 1))


def _collectors(s: Session, settings: Settings, now: datetime) -> None:
    for i, name in enumerate(sorted(COLLECTORS)):
        if settings.collectors[name].enabled:
            at = now - timedelta(minutes=1 + i % 5)
            s.add(CollectorRun(collector=name, since=at - timedelta(days=1), started_at=at, finished_at=at,
                               status="succeeded", received=40 + 7 * i, added=12 + 5 * i))


def _question(s: Session, theses: dict[str, Thesis], evidence: list[int], now: datetime) -> None:
    s.add(OwnerGoals(saved_at=now - timedelta(days=20), goals={
        "max_position_pct": 5, "min_cash_pct": 50, "max_drawdown_pct": 8, "never_buy": ["LGHT"], "risk": "balanced",
        "years": 5, "prefer": ["Industrials", "Utilities"], "avoid": ["Tobacco"]}))
    at = now - timedelta(hours=1)
    run = _run(s, "ask", at)
    points = [
        ("Your biggest risk is that everything you own depends on spending on pipes and power lines. If that spending slows, "
         "all of it can fall together.", ["account", "themes"], []),
        ("The shortage of transformers still looks real, which supports Northgrid.", [f"forecast: {theses['NGTX'].id}"], [_claim(evidence, 0)]),
        ("Copper is worth watching for Havelock, because its contracts pass on higher costs with a delay.",
         [f"forecast: {theses['HVLC'].id}"], []),
        ("I would worry more about how alike the companies are than about any one of them.", [], [])]
    s.add(Question(asked_at=at, text="What are my main risks?", status="answered", run_ids=[run.id], finished_at=at, answer={
        "left_out": 0, "points": [{"text": t, "records": r, "claims": c, "unknown_numbers": []} for t, r, c in points]}))


def _view(s: Session, theses: dict[str, Thesis], evidence: list[int], days: list[date], now: datetime) -> None:
    """Two answers with views on stocks: one from this morning, and one old enough to be compared with the market."""
    def at(points):
        return [{"text": t, "records": r, "claims": c, "unknown_numbers": []} for t, r, c in points]

    def view(ticker, call, owned, sure, months, why, against, changes_if, day, warnings=()):
        price = s.query(Bar.close).filter(Bar.symbol == ticker, Bar.start == new_york(day)).scalar()
        name = queries.names(s, [ticker])[ticker]
        return {"ticker": ticker, "company": name, "call": call, "owned": owned, "sure": sure, "months": months, "why": at(why), "against": at(against),
                "changes_if": changes_if, "price": price, "day": day.isoformat(), "left_out": 0, "warnings": list(warnings)}

    for back, text_, points, given in (
            (26, "Should I buy Northgrid or Lighterage?", [("One is worth buying, the other isn't.", [], [])], [
                view("NGTX", "buy", False, "medium", 6, [("Its waiting list keeps growing.", [f"forecast: {theses['NGTX'].id}"], [])],
                     [("Much of it is in the price.", ["company: NGTX"], [])], "Shorter waiting times.", days[-26]),
                view("LGHT", "sell", False, "low", 3, [("Freight rates are falling.", ["themes"], [])], [("They can turn quickly.", [], [])], "Rising freight rates.", days[-26])]),
            (1, "What should I buy, keep or sell now?", [
                ("I would keep Northgrid, wait with Havelock and sell Sunday Snacks. Nothing looks cheap enough to buy today.", ["themes", "forecasts"], [])], [
                view("NGTX", "hold", True, "medium", 6, [
                    ("The shortage of transformers still looks real, and it has orders for years.", [f"forecast: {theses['NGTX'].id}"], [_claim(evidence, 0)]),
                    ("It is already one of your largest holdings, so buying more would tie you closer to one idea.", ["what_you_own"], [])],
                    [("New factories could end the shortage sooner than the price expects.", [f"forecast: {theses['NGTX'].id}"], [])],
                    "Waiting times for transformers getting shorter, or large orders being cancelled.", days[-1], ["Results are expected within days, by our estimate. The price can jump then."]),
                view("SNKR", "sell", True, "low", 3, [("It isn't part of any theme your research follows, and it has lagged the market.", ["company: SNKR"], [])],
                     [("A takeover offer is open, which can lift the price.", ["company: SNKR"], [])], "A higher offer.", days[-1],
                     ["It is part of a takeover or merger, so its price follows the deal more than the business."])])):
        run = _run(s, "ask", asked := now - timedelta(minutes=90) if back == 1 else new_york(days[-back], 21))
        s.add(Question(asked_at=asked, text=text_, status="answered", run_ids=[run.id], finished_at=asked,
                       answer={"left_out": 0, "points": at(points), "views": given, "refused_views": []}))


def _canadian_view(s: Session, days: list[date], now: datetime) -> None:
    """Views on stocks in Toronto: one old enough to compare with the Canadian market, and three from this morning."""
    def point(text_, *records):
        return {"text": text_, "records": list(records), "claims": [], "unknown_numbers": []}

    def view(ticker, call, owned, sure, months, why, against, changes_if, day, *warnings):
        price = s.query(Bar.close).filter(Bar.symbol == ticker, Bar.start == new_york(day)).scalar()
        return {"ticker": ticker, "company": canada.find(ticker).name, "call": call, "owned": owned, "sure": sure, "months": months, "why": [point(why, f"company: {ticker}")],
                "against": [point(against)], "changes_if": changes_if, "price": price, "currency": "CAD", "day": day.isoformat(), "left_out": 0, "warnings": list(warnings)}

    estimate = "The price is worked out from the US price and the exchange rate. Check the price in Toronto with your broker before you trade."
    alone = "Not collected for it: accounts, results days, insiders and large owners, bets against it."
    for back, text_, answer_, given in (
            (31, "Is a Canadian gold miner worth buying?", "Takhini Gold looks worth buying, with care.", [
                view("TKNA.TO", "buy", False, "low", 6, "Gold and other commodities that Canada sells are rising.", "Its accounts aren't in the app.", "A falling gold price.", days[-31], alone)]),
            (1, "Which Canadian stocks should I buy, keep or sell now?", "I would buy Havelock Cable in Toronto, keep Maple Harbour Bank and stay away from Lakeman Oil.", [
                view("HVLC.TO", "buy", True, "medium", 9, "Utilities keep ordering cable, and the company raised its outlook and its dividend.", "Copper costs reach its prices with a delay.",
                     "A lower outlook, or copper rising sharply.", days[-1], estimate),
                view("MAPL.TO", "hold", True, "low", 12, "Lower interest rates help borrowers, but the price has already risen.", "Bank losses usually rise when jobs get scarcer.",
                     "More loan losses in its next report.", days[-1], alone),
                view("LKMN.TO", "sell", False, "low", 3, "It has fallen for months while other Canadian stocks rose.", "Oil can turn quickly.", "A higher oil price for several weeks.", days[-1], alone)])):
        asked = now - timedelta(minutes=70) if back == 1 else new_york(days[-back], 21)
        run = _run(s, "ask", asked)
        s.add(Question(asked_at=asked, text=text_, status="answered", run_ids=[run.id], finished_at=asked,
                       answer={"left_out": 0, "points": [point(answer_, "canadian_stocks")], "views": given, "refused_views": []}))


def _region_views(s: Session, days: list[date], now: datetime) -> None:
    """One question about each of the other markets, answered this morning."""
    def point(text_, *records):
        return {"text": text_, "records": list(records), "claims": [], "unknown_numbers": []}

    for i, (record, text_, answer_, given) in enumerate((
            ("asian_stocks", "Which Asian stocks should I buy, keep or sell now?", "I would keep Taoyuan Chip Works and stay away from Hanbit Memory.", [
                ("TWCS", "hold", True, "medium", 12, "Data center orders keep growing, but the price already expects much of it.", "Trade rules could cut off some customers.", "Fewer orders in its next report."),
                ("HANB", "sell", False, "low", 6, "It delays its new plant while its price falls against other chip makers.", "Memory prices are rising.", "The plant opens on time after all.")]),
            ("emerging_stocks", "Which emerging-market stocks should I buy, keep or sell now?", "Rio Verde Mining looks worth buying, with care.", [
                ("RIOV", "buy", False, "low", 12, "Its second copper mine was approved, and grid builders need more copper.", "Brazil's currency and mining taxes can change quickly.", "The mine is delayed by a court.")]),
            ("crypto_market", "Which crypto funds and companies should I buy, keep or sell now?", "I would wait with Bitcoin and stay away from Hashmere Mining.", [
                ("IBIT", "hold", True, "low", 6, "Bitcoin moved little this month, and no news gives it a direction.", "It can move far in a week without any news.", "Large funds start buying or selling."),
                ("HSHM", "sell", False, "low", 3, "It switched off a third of its machines, so it earns less.", "A higher Bitcoin price would help it at once.", "It turns the machines back on.")]))):
        asked = now - timedelta(minutes=130 + i * 5)
        run = _run(s, "ask", asked)
        s.add(Question(asked_at=asked, text=text_, status="answered", run_ids=[run.id], finished_at=asked, answer={"left_out": 0, "points": [point(answer_, record)], "refused_views": [], "views": [
            {"ticker": t, "company": regions.everything()[t].name, "call": call, "owned": owned, "sure": sure, "months": months, "why": [point(why, f"company: {t}")], "against": [point(against)],
             "changes_if": change, "price": s.query(Bar.close).filter(Bar.symbol == t, Bar.start == new_york(days[-1])).scalar(), "currency": "USD", "day": days[-1].isoformat(), "left_out": 0, "warnings": []}
            for t, call, owned, sure, months, why, against, change in given]}))


def _strategies(s: Session, settings: Settings, days: list[date], now: datetime) -> None:
    """Three strategies, tested by the real tester, and one of them on practice money."""
    for age, key, tickers in ((9, "calm", ["QQQ"]), (4, "dip", ["SPY", "XLK", "XLI"]), (1, "trend", ["NGTX", "HVLC", "SNKR", "LGHT"])):
        name, _, code = EXAMPLES[key]
        at = now - timedelta(days=age)
        s.add(strategy := Strategy(name=name, code=code, saved_at=at))
        s.flush()
        shared = dict(strategy_id=strategy.id, code=code, tickers=tickers, money=settings.account.paper_equity_usd, started_at=at,
                      finished_at=at, status="done")
        runs = [StrategyRun(**shared)]
        if key == "trend":
            s.add(practice := StrategyPractice(strategy_id=strategy.id, code=code, tickers=tickers, money=shared["money"],
                                               started_at=new_york(days[-30]), begins=days[-30]))
            s.flush()
            runs.append(StrategyRun(**shared, practice_id=practice.id))
        for run in runs:
            job, notes = task(s, settings, run, now)
            run.result = work(job)["result"] | {"notes": notes}
            s.add(run)


def _daily(s: Session, now: datetime) -> None:
    at = now - timedelta(minutes=138)
    run = DailyRun(day=now.astimezone(NEW_YORK).date(), trigger="schedule", status="succeeded", started_at=at)
    s.add(run)
    s.flush()
    for step, minutes in zip(STEPS, (2, 6, 1, 14, 31, 3, 4, 1, 5, 12, 38, 2), strict=True):
        s.add(DailyStep(daily_run_id=run.id, step=step.name, status="succeeded", started_at=at,
                        finished_at=at + timedelta(minutes=minutes)))
        at += timedelta(minutes=minutes)
    run.finished_at = at


def _forecasts(s: Session, days: list[date], themes: list[Theme], links: dict[str, ChainLink], evidence: list[int],
               now: datetime) -> dict[str, Thesis]:
    made = {}
    for ticker, theme, stance, kind, odds, benchmark, horizon, age, verdict, second, items, summary, against, wrong, reasons in FORECASTS:
        at = min(new_york(days[-age], 7), now - timedelta(minutes=30))
        run = _run(s, "thesis", at)
        thesis = Thesis(
            run_id=run.id, theme_id=themes[theme].id, ticker=ticker, stance=stance, trade_type=kind, probability=odds,
            benchmark=benchmark, horizon_days=horizon, link_id=links[ticker].id, summary=summary,
            catalysts=THEMES[theme]["expected_signs"], counterargument=against, invalidation=wrong, crowding_risk="medium",
            claims=[_claim(evidence, i) for i in items], created_at=at)
        s.add(thesis)
        s.flush()
        made[ticker] = thesis
        if verdict:
            s.add(Verdict(run_id=_run(s, "skeptic", at + timedelta(minutes=4)).id, thesis_id=thesis.id, verdict=verdict,
                          adjusted_probability=second, reasons=reasons, failed_claims=[], created_at=at + timedelta(minutes=5)))
    s.expunge_all()
    return made


def _trades(sessions: sessionmaker[Session], settings: Settings, days: list[date], theses: dict[str, Thesis],
            now: datetime) -> None:
    """Open the account, then live through each day with the real simulator."""
    for back in range(ACCOUNT_DAYS, 0, -1):
        day = days[-back]
        settle(sessions, settings, new_york(day, 21))
        for ticker, ago in BUYS.items():
            if back == ago + 1:
                _buy(sessions, settings, theses[ticker], day, next_trading_day(settings, day), new_york(day, 21))
    with sessions.begin() as s:
        day = order_day(settings, now)
        run = _run(s, "portfolio_manager", now - timedelta(minutes=20))
        for ticker, reasons in (("ALDS", []), ("SKYF", ["the skeptic rejected it"])):
            thesis = theses[ticker]
            p = Proposal(run_id=run.id, thesis_id=thesis.id, ticker=ticker, action="buy", priority=1, rationale=thesis.summary,
                         day=day, created_at=run.as_of)
            s.add(p)
            s.flush()
            order = None if reasons else _order(s, settings, thesis, days[-1], day, run.as_of)
            s.add(RiskDecision(proposal_id=p.id, approved=not reasons, reasons=reasons, order_id=order and order.id,
                               detail={"decided_by": "" if reasons else "position size"}, created_at=run.as_of))


def _buy(sessions, settings: Settings, thesis: Thesis, close_day: date, day: date, now: datetime) -> None:
    with sessions.begin() as s:
        run = _run(s, "portfolio_manager", now)
        p = Proposal(run_id=run.id, thesis_id=thesis.id, ticker=thesis.ticker, action="buy", priority=1,
                     rationale=thesis.summary, day=day, created_at=now)
        s.add(p)
        s.flush()
        order = _order(s, settings, thesis, close_day, day, now)
        s.add(RiskDecision(proposal_id=p.id, approved=True, reasons=[], order_id=order.id,
                           detail={"decided_by": "position size"}, created_at=now))


def _order(s: Session, settings: Settings, thesis: Thesis, close_day: date, day: date, now: datetime) -> Order:
    close = s.query(Bar.close).filter(Bar.symbol == thesis.ticker, Bar.start == new_york(close_day)).scalar()
    limit = price_tick(close * 1.02)
    order = Order(client_order_id=f"{day:%Y%m%d}-{thesis.ticker}-buy", mode="paper", thesis_id=thesis.id, ticker=thesis.ticker,
                  kind="entry", day=day, quantity=int(settings.account.paper_equity_usd * .05 / limit), limit_price=limit,
                  stop_price=price_tick(close * .88), max_days=thesis.horizon_days, small_risky=False,
                  reason=f"forecast #{thesis.id}", status="open", created_at=now)
    s.add(order)
    s.flush()
    return order
