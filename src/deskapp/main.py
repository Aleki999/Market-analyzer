"""The app's web server. It listens on this computer only: `uv run desk-app`, or with `--demo` for sample data."""

import logging
import threading
import webbrowser
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import typer
import uvicorn
from jinja2 import Environment, PackageLoader, StrictUndefined
from pydantic import ValidationError
from sqlalchemy import create_engine, delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from tradingdesk import canada, practice, regions, schedule
from tradingdesk.budget import NEW_YORK, spent_today_usd
from tradingdesk.calendar import order_day
from tradingdesk.config import Env, Settings, load_settings
from tradingdesk.daily import set_paused, trades_daily
from tradingdesk.goals import Goals, current_goals
from tradingdesk.health import check_health
from tradingdesk.paper import only_one, pull_kill_switch, reset_kill_switch
from tradingdesk.posts import MARKET_NAMES, SOURCE
from tradingdesk.tables import (
    Asset, HoldingsImport, Note, OwnerGoals, PriceAlert, Question, Strategy, StrategyPractice, StrategyRun, Thesis, Watched,
)
from tradingdesk.watching import watched

from . import brief, broker, deals, holdings, instruments, optionprices, options, screener
from . import queries as q
from .ask import CANADIAN, LONGEST_QUESTION, Asker, open_client
from .charts import line_chart, spark, spark_area, spark_end
from .predictions import TOPICS, Predictions
from .demo import open_demo
from .lab import EXAMPLES, LONGEST_CODE, LONGEST_GAP, MOST_TICKERS, Lab, prepare
from .outlook import FUTURES, LEAST_DAYS, chances, fan, outlook
from .outlook import PERIODS as AHEAD
from .runner import Runner
from .stockchart import EXTRAS, stock_chart
from .strategy import StrategyError, verdicts

HERE = Path(__file__).parent
log = logging.getLogger("deskapp")
STAGES = {"emerging": "Emerging", "building": "Building", "crowded": "Crowded", "fading": "Fading"}
SOURCES = {
    "massive_news": "Company news", "massive_prices": "Daily prices", "massive_splits": "Stock splits",
    "massive_tickers": "List of stocks", "massive_shares": "Share counts", "massive_short_interest": "Short interest",
    "sec_filings": "Company filings", "sec_annual": "Annual reports", "sec_facts": "Company accounts",
    "sec_deals": "Mergers and takeovers", "massive_crypto": "Crypto prices",
    "world_bank": "Other countries, from the World Bank", "geopolitical_risk": "Geopolitical risk", "shipping_lanes": "Shipping lanes, from the IMF",
    "bank_of_canada": "Exchange rates of the Bank of Canada", "sec_events": "Results, insiders and large owners", "massive_dividends": "Dividends",
    "fred": "Economic figures", "fred_calendar": "Economic calendar", "fomc_calendar": "Fed meeting dates",
    "government": "Government releases", "gdelt": "World news counts", "bluesky": "Bluesky posts", "x": "X posts",
    "canadian_prices": "Prices of Canadian stocks", "canadian_accounts": "Accounts of Canadian companies", "canadian_filings": "Press releases of Canadian companies",
    "canadian_economy": "Canada's economy", "world_news": "World headlines", "sec_market": "Accounts of all companies", "official_feeds": "Official announcements", "sec_breaking": "New company filings, every minute", "headlines": "Headlines about companies",
    "trading_halts": "Trading halts", "x_breaking": "Chosen X accounts", "hacker_news": "Technology stories"}

AGENTS = {"triage": "News sorter", "breaking": "Breaking-news reader", "world_event": "World-event reader", "macro_research": "Theme researcher", "macro_themes": "Theme writer",
          "chain_research": "Company chain researcher", "chain_links": "Company chain writer", "company_map": "Supplier and customer reader",
          "company_research": "Company researcher", "thesis": "Forecast writer", "skeptic": "Forecast reviewer",
          "portfolio_manager": "Portfolio manager", "ask": "Answers to your questions"}
QUICK = ["What should I buy, keep or sell now?", "What are my main risks?", "Does my portfolio fit my goals?", "What changed today that affects what I hold?",
         "Which forecast looks weakest, and why?"]
QUICK_CANADA = ["Which Canadian stocks should I buy, keep or sell now?", "Which Canadian banks look best now?", "Which Canadian energy and mining stocks look best now?",
                "How does Canada's economy look for its stocks?", "Which of my Canadian stocks looks weakest, and why?"]
QUICK_REGIONS = {
    "asia": ["Which Asian stocks should I buy, keep or sell now?", "Which Chinese stocks look best now, and what are their risks?", "Which Asian chip makers look best now?",
             "How would I invest in Japan, India or Taiwan with one fund?"],
    "emerging": ["Which emerging-market stocks should I buy, keep or sell now?", "Which Brazilian stocks look best now?", "Which emerging markets do best now, and why?",
                 "Is a broad emerging markets fund worth buying now?"],
    "crypto": ["Which crypto funds and companies should I buy, keep or sell now?", "What moves Bitcoin at the moment?", "Which crypto miners look best now?",
               "How much would crypto add to my risk?"]}
MARKETS = {"us": "US", "ca": "Canada", "asia": "Asia", "emerging": "Emerging", "crypto": "Crypto"}
KIND = {"us": "US", "ca": "Canadian", "asia": "Asian", "emerging": "emerging-market", "crypto": "crypto"}  # as in "Asian stocks"
ABOUT = {"ca": "About Canadian stocks", "asia": "About Asian stocks", "emerging": "About emerging markets", "crypto": "About crypto"}  # added to a question asked there
SPLIT = ("/", "/explore", "/markets", "/watchlist", "/screener", "/news", "/forecasts", "/ask")  # pages that show one market at a time
LOOKS = {"light": "Off", "dark": "On", "": "Same as this device"}  # the choices for dark mode
KEPT = dict(max_age=365 * 86400, httponly=True, samesite="lax")  # for the choices that a browser keeps
LARGEST_FORM, LARGEST_CODE_FORM, LARGEST_FILE_FORM = 20_000, 60_000, 3_000_000  # bytes
LONGEST_NOTE = 5000  # characters
PERIODS = {"all": "All stored prices", "365": "The past year", "182": "The past 6 months"}
LEAST_MONEY, MOST_MONEY = 100, 10_000_000
MOST_WATCHED = 200  # each needs its accounts and share count collected


# --- how values are written


def money(value: float | None, cents: bool = True, sign: str = "$") -> str:
    if value is None:
        return "–"
    return f"{'−' if value < 0 else ''}{sign}{abs(value):,.{2 if cents else 0}f}"


def price(value: float | None, ticker: str) -> str:
    """A price in the currency of its listing: C$ in Toronto, $ in the US."""
    return money(value, sign=canada.dollars(ticker))


def coin_price(value: float | None) -> str:
    """Coins that cost less than a dollar need more digits."""
    return f"${value:,.4f}" if value is not None and value < 1 else money(value)


def _digits(x) -> int:
    return 4 if x.group == "forex" and x.code != "INDEX:DOLLAR" and x.price < 20 or x.group == "crypto" and ":" in x.code and x.price < 1 else 2


def quoted(x) -> str:
    """The price of anything in a list: money for what is listed, and otherwise a plain number, as currencies and indexes are written."""
    if x.price is None:
        return "–"
    if ":" not in x.code:
        return price(x.price, x.code)
    return f"{x.price:,.{_digits(x)}f}" + ("%" if x.code.startswith("RATE:") else "")


def moved(x) -> str:
    """What it moved by in a day, in the unit of its price. A yield moves by percentage points, whose share of the yield says little."""
    if x.gain is None:
        return ""
    shown = f"{abs(x.gain):,.{_digits(x)}f}"
    signed = shown if not float(shown.replace(",", "")) else f"{'+' if x.gain > 0 else '−'}{shown}"
    return f"{signed} points" if x.code.startswith("RATE:") else signed


def money_words(value: float) -> str:
    return money(value, cents=False)


def signed_money(value: float) -> str:
    return f"{'+' if value >= 0 else '−'}${abs(value):,.2f}"


def percent(value: float | None, digits: int = 1) -> str:
    """A change, from a fraction. A value that rounds to zero carries no sign."""
    if value is None:
        return "–"
    shown = f"{abs(100 * value):,.{digits}f}%"
    return shown if not float(shown[:-1].replace(",", "")) else f"{'+' if value > 0 else '−'}{shown}"


def compact(value: float | None) -> str:
    if value is None:
        return "–"
    for size, letter in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= size:
            return f"{value / size:.1f}{letter}"
    return f"{value:,.0f}"


def day(value: date | datetime | None) -> str:
    if value is None:
        return "–"
    if isinstance(value, datetime):
        value = value.astimezone(NEW_YORK).date()
    near = abs((datetime.now(NEW_YORK).date() - value).days) < 300  # no doubt about the year
    return f"{value:%b} {value.day}" + ("" if near else f", {value.year}")


def iso_day(value: str) -> str:
    return day(date.fromisoformat(value))


def share(value: float) -> str:
    """How many of the simulated futures. The edges are left vague, since they rest on few of them."""
    return "Under 1%" if value < .01 else "Over 99%" if value > .99 else f"{100 * value:.0f}%"


def sort_mixed(values: list) -> list:
    """Numbers in order, then words."""
    return sorted(values, key=lambda v: (isinstance(v, str), v))


def ago(value: datetime | None) -> str:
    if value is None:
        return "never"
    minutes = int((datetime.now(UTC) - value).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    return "yesterday" if minutes < 48 * 60 else day(value)


def ahead(value: datetime) -> str:
    minutes = round((value - datetime.now(UTC)).total_seconds() / 60)
    return "in a few minutes" if minutes < 5 else f"in about {minutes} minutes" if minutes < 90 else f"in about {minutes / 60:.0f} hours"


def plain(reason: str) -> str:
    """A reason stored by the risk limits, in the app's words."""
    return reason.replace("the skeptic", "the second opinion").removeprefix("kill switch: ")


def tone(value: float | None) -> str:
    return "" if value is None or abs(value) < .0005 else "up" if value > 0 else "down"


def title(country: str) -> str:
    """The name of a market's stocks at the start of a line."""
    return {"us": "US stocks", "ca": "Canadian stocks", "asia": "Asian stocks", "emerging": "Emerging markets", "crypto": "Crypto"}[country]


def templates() -> Environment:
    env = Environment(loader=PackageLoader("deskapp"), autoescape=True, undefined=StrictUndefined,
                      trim_blocks=True, lstrip_blocks=True)
    env.filters.update(money=money, price=price, coin_price=coin_price, dollars=canada.dollars, is_canadian=canada.is_canadian, signed_money=signed_money, percent=percent, compact=compact, day=day, iso_day=iso_day, sort_mixed=sort_mixed, share=share, zip=zip, ago=ago, ahead=ahead,
                       tone=tone, plain=plain, spark=spark, spark_area=spark_area, spark_end=spark_end, quoted=quoted, moved=moved)
    env.globals.update(MARKETS=MARKETS, KIND=KIND, ABOUT=ABOUT, SPLIT=SPLIT, TITLE=title, STAGES=STAGES, SOURCES=SOURCES, AGENTS=AGENTS, chart=line_chart)
    return env


# --- the app


class Desk:
    """The screens and buttons, on one database."""

    def __init__(self, sessions: sessionmaker[Session], settings: Settings, env: Env, *, demo: bool = False,
                 runner: Runner | None = None, asker: Asker | None = None, lab: Lab | None = None):
        # Screens read in transactions that Postgres itself keeps from writing.
        self.write = sessions
        self.read = sessionmaker(sessions.kw["bind"].execution_options(postgresql_readonly=True))
        self.settings, self.env, self.demo = settings, env, demo
        self.runner = runner or Runner()
        self.predictions = Predictions()
        self.asker = asker or Asker(sessions, settings, lambda: open_client(env))
        self.lab = lab or Lab(sessions, settings)
        self.templates = templates()
        self.stocks, self.canadian = screener.Kept(), screener.Kept()

    def page(self, name: str, request: Request, status: int = 200, **values) -> Response:
        path, ticker = request.url.path, request.path_params.get("ticker", "").upper()
        chosen = "crypto" if "coin" in request.path_params else market_of(request)
        shown = chosen if not ticker or region_of(chosen) and regions.belongs(ticker, chosen) else "ca" if canada.is_canadian(ticker) else "us"
        # A company page leads to the same company's other listing, and a page without two sides leads home.
        there = {m: f"/company/{quote(code)}" if ticker and (code := listing_in(ticker, m)) else path if path in SPLIT else "/" for m in MARKETS}
        kept_look = request.cookies.get("look")
        bar_on = request.cookies.get("bar") != "off"
        # The bar shows what was last looked at. Its own page doesn't need it.
        looked_at = self._looked_at(request, ticker)
        bar = self._bar(request) if bar_on and status == 200 and not looked_at else None
        shared = dict(dark_mode=kept_look if kept_look in LOOKS else "", bar=bar, bar_on=bar_on, path=path, demo=self.demo, mode=self.env.trading_mode, now=datetime.now(UTC), country=shown, there=there)
        response = HTMLResponse(self.templates.get_template(name).render(**shared, **values), status)
        if looked_at and status == 200:
            response.set_cookie("last", looked_at, **KEPT)
        return response

    @staticmethod
    def _looked_at(request: Request, ticker: str) -> str | None:
        if "coin" in request.path_params:
            return f"COIN:{request.path_params['coin'].upper()}"
        if "symbol" in request.path_params:
            return (x := instruments.find(request.path_params["symbol"])) and x.code
        return ticker or None

    def _bar(self, request: Request) -> SimpleNamespace | None:
        now = datetime.now(UTC)
        with self.read() as s:
            for code in (request.cookies.get("last", "")[:20], "SPY"):
                if code and (shown := q.quotes(s, [code], now)[code]).price is not None:
                    return shown
        return None

    def canadian_stocks(self, s: Session, now: datetime) -> list[SimpleNamespace]:
        return self.canadian.get(q.canadian_stamp(s, now), lambda: q.canadian_stocks(s, now))

    # Screens. Each runs in a worker thread with its own read-only session.

    def home(self, request: Request, s: Session, now: datetime) -> Response:
        if market_of(request) == "ca":
            return self._home_canada(request, s, now)
        if region := region_of(market_of(request)):
            return self._home_region(request, s, now, region)
        picked = tone_of(request)
        items = brief.stories(s, now, now - 2 * brief.WEEK)
        recent, days = brief.recent(items, now)
        account, forecasts, watching, industries = q.account(s, now), q.forecasts(s, now), q.watchlist(s, now, canadian=False), brief.industries(items, now)
        funds = q.history(s, {i.fund for i in industries}, now.date() - timedelta(days=20), now)
        for i in industries:
            i.week = q.change(funds.get(i.fund), 5)
        up, down = q.movers(s, now, count=100)
        held = {p.ticker for p in account.positions} if account else set()
        stocks = brief.to_watch(s, recent, now, forecasts=forecasts, watching=watching, movers=[*up, *down], held=held)
        owned = [r for r in q.holdings(s, "USD", now).rows if r.listed and not canada.is_canadian(r.listed)]
        return self.page("home.html", request, account=account, owned=owned, halts=q.halts(s), today=now.astimezone(NEW_YORK).date(),
                         opens_with=self.settings.account.paper_equity_usd, overview=q.overview(s, now), mood=brief.mood(recent), days=days,
                         fresh=q.breaking_events(s, now, since=now - timedelta(hours=24), confirmed=True, limit=3), news=brief.top_news(recent, picked or None), picked=picked, stocks=stocks, industries=industries,
                         topics=brief.rising_topics(s, now), fear=q.market_fear(s, now), indexes=q.funds(s, q.INDEXES, now), day_shown=q.latest_day(s, now),
                         themes=q.themes(s, now), calendar=sorted([*q.calendar(s, self.settings, now), *q.coming_events(s, {w.ticker for w in watching} | held | {r.listed for r in owned}, now)], key=lambda e: e.day),
                         figures=q.figures(s, self.settings, now), forecasts=forecasts[:4],
                         daily=q.daily(s, now, starting=self.runner.working()), watching=watching, groups=self._groups(s, now, watching, "us"), trades_on=trades_daily(s, self.settings))

    def _home_canada(self, request: Request, s: Session, now: datetime) -> Response:
        """What the owner needs to choose Canadian stocks. They place those trades themselves."""
        stocks, watching = self.canadian_stocks(s, now), q.watchlist(s, now, canadian=True)
        up, down = q.canadian_movers(stocks, 5)
        held = [r for r in q.holdings(s, "CAD", now).rows if canada.is_canadian(r.listed or "")]
        picked, forecasts = tone_of(request), [f for f in q.forecasts(s, now) if canada.of_us(f.ticker)]
        items = brief.in_toronto(brief.stories(s, now, now - 2 * brief.WEEK, q.in_country(True)))
        recent, days = brief.recent(items, now, week_if_few=True)
        industries, moved = brief.industries(items, now), {i.key: i.week for i in q.canadian_industries(stocks)}
        for i in industries:
            i.week = moved.get(i.key)
        watch = brief.to_watch(s, recent, now, forecasts=forecasts, watching=watching, movers=[m for some in q.canadian_movers(stocks, 100) for m in some],
                               held={r.listed for r in held}, symbol=lambda t: canada.in_market(t, "ca"))
        fresh = [e for e in q.breaking_events(s, now, since=now - timedelta(hours=24), confirmed=True) if canada.of_us(e.ticker)]
        news = brief.top_news(recent, picked or None)
        return self.page("home_ca.html", request, mood=brief.mood(recent), days=days, picked=picked, marked=bool(news) or bool(picked), stocks=watch,
                         industries=industries, topics=brief.topics(items, now), fear=q.canadian_fear(s, now), fresh=fresh[:3], daily=q.daily(s, now, starting=self.runner.working()), today=now.astimezone(NEW_YORK).date(), index=q.canadian_index_now(s, now), economy=q.canadian_economy(s, now),
                         views=q.canadian_views(s, now), news=news or ([] if picked else q.news(s, now, canadian=True, limit=10)), up=up, down=down, day_shown=q.canadian_day(stocks),
                         estimated=any(x.estimated for x in stocks), held=held, watching=watching, groups=self._groups(s, now, watching, "ca"), links=q.canadian_links(s, now),
                         forecasts=forecasts[:6],
                         calendar=q.coming_events(s, {w.ticker for w in watching} | {r.listed for r in held}, now), question=QUICK_CANADA[0])

    def _home_region(self, request: Request, s: Session, now: datetime, region: str) -> Response:
        """Asia, emerging markets or crypto: the parts of the US home page that can be told for some of its listings, and what is special about the market."""
        picked, account = tone_of(request), q.account(s, now)
        items = brief.stories(s, now, now - 2 * brief.WEEK, q.in_region(region))
        recent, days = brief.recent(items, now, week_if_few=True)
        listed, watching = q.region_stocks(s, region, now), q.watchlist(s, now, region=region)
        forecasts, industries = [f for f in q.forecasts(s, now) if regions.belongs(f.ticker, region)], brief.industries(items, now)
        moved = {i.key: i.week for i in q.canadian_industries(listed)}
        for i in industries:
            i.week = moved.get(i.key)
        up, down = q.canadian_movers(listed, 100)
        owned = q.region_owned(s, region, now)
        own, held = {r.listed for r in owned if r.listed}, {p.ticker for p in account.positions if regions.belongs(p.ticker, region)} if account else set()
        news = brief.top_news(recent, picked or None)
        fresh = [e for e in q.breaking_events(s, now, since=now - timedelta(hours=24), confirmed=True) if regions.belongs(e.ticker, region)]
        return self.page("home_region.html", request, today=now.astimezone(NEW_YORK).date(), headline=[x for t in regions.HEADLINE[region] for x in listed if x.ticker == t],
                         mood=brief.mood(recent), days=days, picked=picked, marked=bool(news) or bool(picked), news=news or ([] if picked else q.news(s, now, region=region, limit=10)),
                         industries=industries, topics=brief.topics(items, now), fear=q.region_fear(s, region, now), fresh=fresh[:3], daily=q.daily(s, now, starting=self.runner.working()),
                         places=q.region_places(region, listed), coins=q.coins(s, now) if region == "crypto" else [], funds=[x for x in listed if x.fund], companies=[x for x in listed if not x.fund],
                         views=q.latest_views(s, now, lambda t: regions.belongs(t, region)), question=QUICK_REGIONS[region][0],
                         stocks=brief.to_watch(s, recent, now, forecasts=forecasts, watching=watching, movers=[*up, *down], held=own, symbol=lambda t: t if regions.belongs(t, region) else None),
                         owned=owned, watching=watching, groups=self._groups(s, now, watching, region), up=up[:5], down=down[:5], day_shown=q.canadian_day(listed), links=q.region_links(s, region, now), forecasts=forecasts[:6],
                         calendar=q.coming_events(s, {w.ticker for w in watching} | held | own, now), economies=q.region_economies(s, region, now))

    @staticmethod
    def _groups(s: Session, now: datetime, watching: list, market: str) -> list:
        """The watchlist of one market, by kind of asset."""
        return instruments.grouped([*watching, *q.watched_others(s, now, market)])

    def explore(self, request: Request, s: Session, now: datetime) -> Response:
        """Where to start looking: shortcuts, one kind of asset at a time, and the stories that matter."""
        market = market_of(request)
        kinds = {k: v for k, v in instruments.GROUPS.items()} if market != "crypto" else {"crypto": "Crypto"} | instruments.GROUPS
        kind = request.query_params.get("type")
        kind = kind if kind in kinds else next(iter(kinds))
        up, down, cards = [], [], []
        if kind == "stocks":
            region = region_of(market)
            up, down = q.canadian_movers(self.canadian_stocks(s, now)) if market == "ca" else q.canadian_movers(q.region_stocks(s, region, now)) if region else q.movers(s, now)
            shown = q.quotes(s, [m.ticker for m in (*up, *down)], now)
            up, down = ([shown[m.ticker] for m in some] for some in (up, down))
        else:
            cards = q.explore(s, kind, market, now)
        which = q.in_country(True) if market == "ca" else q.in_region(market) if region_of(market) else None
        items = brief.stories(s, now, now - brief.WEEK, which)
        recent, _ = brief.recent(brief.in_toronto(items) if market == "ca" else items, now, week_if_few=True)
        stories = brief.top_news(recent, count=8) or q.news(s, now, canadian=None if region_of(market) else market == "ca", region=region_of(market), limit=8)
        about = q.quotes(s, {t for n in stories for t in n.tickers[:2]}, now)
        days = [x.on for x in (*cards, *up, *down)]
        return self.page("explore.html", request, kinds=kinds, kind=kind, cards=cards, up=up, down=down, stories=stories, about=about,
                         day_shown=max(set(days), key=lambda d: (days.count(d), d)) if days else None)

    def quote(self, request: Request, s: Session, now: datetime) -> Response:
        period = request.query_params.get("range", "3m")
        period = period if period in q.RANGES else "3m"
        return self.page("quote.html", request, x=found(q.instrument(s, request.path_params["symbol"], period, now)), period=period, ranges=q.RANGES)

    def settings_page(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("settings.html", request, looks=LOOKS)

    def coin(self, request: Request, s: Session, now: datetime) -> Response:
        period = request.query_params.get("range", "3m")
        period = period if period in q.RANGES else "3m"
        return self.page("coin.html", request, c=found(q.coin(s, request.path_params["coin"].upper(), period, now)), watched=q.watches(s, f"COIN:{request.path_params['coin'].upper()}"), period=period, ranges=q.RANGES)

    def themes(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("themes.html", request, themes=q.themes(s, now))

    def theme(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("theme.html", request, theme=found(q.theme(s, request.path_params["id"], now)))

    def forecasts(self, request: Request, s: Session, now: datetime) -> Response:
        found, market = q.forecasts(s, now), market_of(request)
        if region := region_of(market):
            found = [f for f in found if regions.belongs(f.ticker, region)]
        return self.page("forecasts.html", request, forecasts=[f for f in found if canada.of_us(f.ticker)] if market == "ca" else found,
                         toronto={f.ticker: x.symbol for f in found if (x := canada.of_us(f.ticker))})

    def forecast(self, request: Request, s: Session, now: datetime) -> Response:
        f = found(q.forecast(s, request.path_params["id"], self.settings, now))
        size = None if f.newer or f.ends < now.date() else q.size(s, self.settings, s.get_one(Thesis, f.id), f.review, now)
        return self.page("forecast.html", request, f=f, size=size)

    def portfolio(self, request: Request, s: Session, now: datetime) -> Response:
        account = q.account(s, now)
        return self.page("portfolio.html", request, account=account, halts=q.halts(s), loss=q.pause_after_loss(s, self.settings),
                         limits=q.limits(s, self.settings, account) if account else [], waiting=q.orders(s, waiting=True),
                         done=q.orders(s, waiting=False), decisions=q.decisions(s), brokers=q.broker(s), link=q.practice_link(s),
                         risk=q.risk(s, account, now) if account else None, goals=current_goals(s),
                         checks=q.goal_checks(s, current_goals(s), account))

    def markets(self, request: Request, s: Session, now: datetime) -> Response:
        if market_of(request) == "ca":
            stocks = self.canadian_stocks(s, now)
            up, down = q.canadian_movers(stocks)
            return self.page("markets_ca.html", request, stocks=stocks, up=up, down=down, day_shown=q.canadian_day(stocks), index=q.canadian_index_now(s, now),
                             industries=q.canadian_industries(stocks), economy=q.canadian_economy(s, now), estimated=any(x.estimated for x in stocks))
        if region := region_of(market_of(request)):
            listed = q.region_stocks(s, region, now)
            up, down = q.canadian_movers(listed)
            return self.page("markets_region.html", request, listed=listed, up=up, down=down, day_shown=q.canadian_day(listed), places=q.region_places(region, listed),
                             industries=q.canadian_industries(listed) if region != "crypto" else [], coins=q.coins(s, now) if region == "crypto" else [], funds=[x for x in listed if x.fund],
                             headline=[x for t in regions.HEADLINE[region] for x in listed if x.ticker == t], economies=q.region_economies(s, region, now))
        up, down = q.movers(s, now)
        sectors = sorted(q.funds(s, q.SECTORS, now), key=lambda f: -(f.day or 0))
        return self.page("markets.html", request, day_shown=q.latest_day(s, now), indexes=q.funds(s, q.INDEXES, now),
                         sectors=sectors, up=up, down=down, figures=q.figures(s, self.settings, now))

    def company(self, request: Request, s: Session, now: datetime) -> Response:
        period = request.query_params.get("range", "3m")
        period = period if period in q.RANGES else "3m"
        shown = found(q.company(s, request.path_params["ticker"].upper(), period, now))
        candles, extras = request.query_params.get("style") == "candles", request.query_params.get("show", "").split(",")
        extras = [k for k in EXTRAS if k in extras]

        def look(**change) -> str:
            """This page's address with one choice changed."""
            now_shown = {"range": period, "style": "candles" if candles else "", "show": ",".join(extras)} | change
            return "?" + urlencode({k: v for k, v in now_shown.items() if v}, safe=",")

        return self.page("company.html", request, c=shown, period=period, ranges=q.RANGES, candles=candles, extras=extras,
                         EXTRAS=EXTRAS, look=look, stock=stock_chart(shown.days, shown.since, candles, extras, canada.dollars(shown.ticker)))

    def financials(self, request: Request, s: Session, now: datetime) -> Response:
        yearly = request.query_params.get("by") == "year"
        return self.page("financials.html", request, yearly=yearly,
                         c=found(q.accounts(s, request.path_params["ticker"].upper(), now, yearly=yearly)))

    def events(self, request: Request, s: Session, now: datetime) -> Response:
        ticker = request.path_params["ticker"].upper()
        asset, listing = s.query(Asset).filter(Asset.symbol == ticker).first(), canada.find(ticker)
        found(asset or listing)
        return self.page("events.html", request, ticker=ticker, company=q.names(s, [ticker])[ticker], fund=q.is_fund(asset, listing), in_us=listing is None or listing.us is not None,
                         watched=ticker in q.watched(s), e=q.company_events(s, ticker, now), today=now.astimezone(NEW_YORK).date())

    def outlook(self, request: Request, s: Session, now: datetime) -> Response:
        ticker, asked = request.path_params["ticker"].upper(), request.query_params
        found(q.known(s, ticker) or None)
        period, trend = asked.get("ahead", "3m"), asked.get("trend") == "past"
        period, typed = period if period in AHEAD else "3m", asked.get("price", "").strip()[:14]
        shared = dict(ticker=ticker, company=q.names(s, [ticker])[ticker])
        try:
            series, notes = prepare({ticker: q.price_days(s, ticker, now)}, None)
        except StrategyError as e:
            return self.page("outlook.html", request, **shared, problem=str(e))
        days = series[ticker]
        last, problem = days[-1], None
        if (now.astimezone(NEW_YORK).date() - last.day).days > LONGEST_GAP:
            problem = f"The latest price is from {q.day_text(last.day)}, which is too old to look ahead from."
        elif len(days) <= LEAST_DAYS:
            problem = f"This needs more than {LEAST_DAYS} days of prices without a gap, and {len(days)} are stored."
        if problem:
            return self.page("outlook.html", request, **shared, problem=problem)
        target = price_typed(typed)
        o = outlook([d.close for d in days], AHEAD[period][1], trend=trend, seed=f"{ticker} {last.day}")

        def look(**change) -> str:
            shown = {"ahead": period, "trend": "past" if trend else "", "price": typed if target else ""} | change
            return "?" + urlencode({k: v for k, v in shown.items() if v})

        return self.page("outlook.html", request, **shared, problem=None, o=o, chart=fan(days, o, canada.dollars(ticker)), last=last.close, day=last.day, notes=notes,
                         period=period, periods=AHEAD, trend=trend, look=look, typed=typed, target=target, wrong=bool(typed and not target),
                         chance=chances(o, last.close, target) if target else None, futures=FUTURES,
                         marks=[(title, n) for title, n in AHEAD.values() if n <= o.days])

    def options(self, request: Request, s: Session, now: datetime) -> Response:
        return self._options(request, s, now, dict(request.query_params))

    def _options(self, request: Request, s: Session, now: datetime, asked: dict[str, str], problem: str | None = None) -> Response:
        """What was typed counts where it makes sense, and the usual value stands in for the rest."""
        ticker = request.path_params["ticker"].upper()
        found(s.query(Asset.id).filter(Asset.symbol == ticker).first())
        shared, today = dict(ticker=ticker, company=q.names(s, [ticker])[ticker], problem=problem), now.astimezone(NEW_YORK).date()
        market = q.option_market(s, ticker, now)
        if market.missing:
            return self.page("options.html", request, **shared, missing=market.missing)
        plan = asked.get("plan") if asked.get("plan") in options.PLANS else "call"
        until = self._until(asked, today)
        typed_swings = price_typed(asked.get("swings", ""))
        assumed = options.Market(market.price, typed_swings / 100 if typed_swings and 1 <= typed_swings <= 500 else market.swings, market.rate, market.dividend)
        days, legs, shown = (until - today).days, [], []
        usual = options.usual_strikes(plan, market.price)
        for i, (kind, side, _) in enumerate(options.PLANS[plan][2]):
            strike = market.price if kind == "stock" else price_typed(asked.get(f"k{i}", "")) or usual[i]
            formula = options.worth(kind, strike, market.price, days / 365, assumed)
            typed = None if kind == "stock" else price_typed(asked.get(f"p{i}", ""))
            legs.append(options.Leg(kind, side, strike, typed or formula))
            shown.append(SimpleNamespace(i=i, kind=kind, bought=side > 0, strike=strike, typed=typed, formula=formula, implied=options.implied(legs[-1], days / 365, assumed) if typed else None))
        a = options.analyse(legs, days, assumed)
        return self.page("options.html", request, 400 if problem else 200, **shared, missing=None, plan=plan, plans=options.PLANS, until=until, days=days, m=market, assumed=assumed,
                         legs=shown, a=a, picture=options.picture(a, legs, days, assumed), today=today, can_look=bool(self.env.massive_api_key) and not self.demo,
                         closes=day_typed(asked.get("closes", "")), untraded=asked.get("untraded") == "1")

    @staticmethod
    def _until(asked: dict[str, str], today: date) -> date:
        until = day_typed(asked.get("until", ""))
        return until if until and 0 < (until - today).days <= 3 * 366 else options.usual_day(today)

    def look_up_options(self, request: Request) -> Response:
        """Replaces the prices, and if need be the day and strikes, with those of listed contracts."""
        if self.demo or not self.env.massive_api_key:
            raise HTTPException(409, "Real option prices need your Massive key, and are off with sample data.")
        form, now, ticker = request.state.form, datetime.now(UTC), request.path_params["ticker"].upper()
        plan = form.get("plan") if form.get("plan") in options.PLANS else "call"
        with self.read() as s:
            found(s.query(Asset.id).filter(Asset.symbol == ticker).first())
            market = q.option_market(s, ticker, now)
            if market.missing:
                return self._options(request, s, now, form)
            usual = options.usual_strikes(plan, market.price)
            parts = [(i, kind, price_typed(form.get(f"k{i}", "")) or usual[i]) for i, (kind, _, _) in enumerate(options.PLANS[plan][2]) if kind != "stock"]
            try:
                real = optionprices.find(self.env.massive_api_key.get_secret_value(), ticker, self._until(form, now.astimezone(NEW_YORK).date()),
                                         [(kind, strike) for _, kind, strike in parts])
            except optionprices.NoPrices as e:
                return self._options(request, s, now, form, str(e))
        asked = {"plan": plan, "until": real.until.isoformat()} | ({"swings": form["swings"]} if form.get("swings") else {})
        for (i, _, _), leg in zip(parts, real.legs):
            asked |= {f"k{i}": f"{leg.strike:g}"} | ({f"p{i}": f"{leg.price:g}"} if leg.price else {})
        days = [leg.day for leg in real.legs if leg.day]
        asked |= ({"closes": min(days).isoformat()} if days else {}) | ({"untraded": "1"} if len(days) < len(parts) else {})
        return RedirectResponse(f"/company/{quote(ticker)}/options?{urlencode(asked)}", 303)

    def watchlist(self, request: Request, s: Session, now: datetime) -> Response:
        market, asked = market_of(request), request.query_params
        region, canadian, which = region_of(market), market == "ca", asked.get("list") if asked.get("list") in ("all", "flagged") else ""
        # What is flagged is shown from every market, since the owner picked it out by hand.
        watching = [*q.watchlist(s, now), *q.watched_others(s, now)] if which else [*q.watchlist(s, now, canadian=canadian, region=region), *q.watched_others(s, now, market)]
        rows = [w for w in watching if w.flagged or which != "flagged"]
        followed, days = q.watched_codes(s), [w.on for w in rows if w.on]
        return self.page("watchlist.html", request, watching=rows, groups=instruments.grouped(rows), which=which, editing=asked.get("edit") == "1", empty=not followed,
                         offers=[(title, [x for x in some if x.code not in followed]) for _, title, some in self._offers(s)],
                         alerts=[a for a in q.alerts(s, now) if which or (regions.belongs(a.ticker, region) if region else canada.is_canadian(a.ticker) == canadian)],
                         day_shown=max(set(days), key=lambda d: (days.count(d), d)) if days else None)

    @staticmethod
    def _offers(s: Session) -> list:
        """What can be added with one press. Funds only if they are known, so that the button works."""
        known = {symbol for symbol, in s.query(Asset.symbol).filter(Asset.symbol.in_(instruments.STANDS_FOR))}
        codes = [c for c in instruments.STANDS_FOR if c in known or canada.find(c)]
        rows = [SimpleNamespace(code=c, name=instruments.STANDS_FOR[c], group=instruments.group_of(c, True)) for c in codes]
        return instruments.grouped([*rows, *instruments.OTHERS.values()])

    def world(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("world.html", request, w=q.world(s, now))

    def takeovers(self, request: Request, s: Session, now: datetime) -> Response:
        form, offer = request.query_params, None
        numbers = [price_typed(form.get(k, "")) for k in ("price", "offer", "before")]
        until, today = day_typed(form.get("until", "")), now.astimezone(NEW_YORK).date()
        asked = any(form.get(k) for k in ("price", "offer", "before", "until"))
        if all(numbers) and until and 0 < (until - today).days <= 3 * 366:
            offer = deals.reading(*numbers, (until - today).days)
        found = q.takeovers(s, now)
        return self.page("takeovers.html", request, deals=[d for d in found if not d.shell], shells=[d for d in found if d.shell],
                         offer=offer, asked=asked, form=form, today=today)

    def other_investments(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("other.html", request, o=q.other_investments(s, now))

    def predictions_page(self, request: Request, s: Session, now: datetime) -> Response:
        topic = request.query_params.get("topic", "")
        topic = topic if topic in TOPICS else next(iter(TOPICS))
        return self.page("predictions.html", request, topic=topic, topics=TOPICS, events=[] if self.demo else self.predictions.get(topic))

    def company_map(self, request: Request, s: Session, now: datetime) -> Response:
        theme, ticker = request.query_params.get("theme", ""), request.query_params.get("company", "").upper()[:20]
        theme_id = int(theme) if theme.isdecimal() and len(theme) < 18 else None
        name = q.names(s, [ticker])[ticker] if ticker and s.query(Asset.id).filter(Asset.symbol == ticker).first() else None
        return self.page("map.html", request, m=q.company_map(s, now, theme_id, ticker if name else None), theme_id=theme_id, ticker=ticker if name else None, company=name)

    def screener(self, request: Request, s: Session, now: datetime) -> Response:
        form, canadian, region = dict(request.query_params), market_of(request) == "ca", region_of(market_of(request))
        numbers, wrong = screener.read(form)
        sort = form.get("sort", "value")
        sort = sort if sort in dict(screener.COLUMNS) else "value"
        rising, at = form.get("way") == "up", form.get("page", "1")
        at = max(1, int(at)) if at.isdecimal() and len(at) < 5 else 1
        stocks = [x for x in self.canadian_stocks(s, now) if not x.fund] if canadian else self.stocks.get(q.market_stamp(s, now), lambda: q.all_stocks(s, now))
        if region:
            stocks = [x for x in stocks if regions.belongs(x.ticker, region)]
        results, unknown = screener.screen(stocks, numbers, sort, rising) if numbers and not wrong else ([], 0)
        typed = {f.key: form[f.key].strip()[:20] for f in screener.FILTERS if form.get(f.key, "").strip()}

        def link(**change) -> str:
            return "?" + urlencode({k: v for k, v in (typed | {"sort": sort, "way": "up" if rising else ""} | change).items() if v})

        presets = [(name, "?" + urlencode(values), all(form.get(k) == v for k, v in values.items())) for name, values in (screener.PRESETS_CANADA if canadian or region else screener.PRESETS)]
        return self.page("screener.html", request, filters=screener.FILTERS, typed=typed, wrong=wrong, presets=presets, link=link,
                         results=results[screener.PAGE * (at - 1):screener.PAGE * at], count=len(results), unknown=unknown, total=len(stocks),
                         reporting=sum(x.sales is not None or x.profit is not None for x in stocks), columns=screener.COLUMNS, sort=sort,
                         rising=rising, at=at, pages=-(-len(results) // screener.PAGE), day_shown=q.canadian_day(stocks) if canadian else q.latest_day(s, now))

    def news(self, request: Request, s: Session, now: datetime) -> Response:
        asked = request.query_params
        kind, important, before = asked.get("kind"), asked.get("only") == "important", asked.get("before", "")
        tone = asked.get("tone") if asked.get("tone") in ("bullish", "bearish") else None
        industry, topic = asked.get("industry") if asked.get("industry") in q.INDUSTRIES else None, asked.get("topic", "")[:40] or None
        region = region_of(market_of(request))
        items = q.news(s, now, kind=kind, important=important, before=int(before) if before.isdecimal() and len(before) < 18 else None,
                       sentiment=tone, industry=industry, topic=topic, canadian=None if region else market_of(request) == "ca", region=region)
        more = {"only": "important" if important else None, "tone": tone, "industry": industry, "topic": topic}
        about = q.SECTORS[q.INDUSTRIES[industry]].lower() if industry else topic and topic.replace("_", " ")
        return self.page("news.html", request, items=items, kind=kind, important=important, kinds=q.KINDS, tone=tone, about=about,
                         more=urlencode({k: v for k, v in more.items() if v}))

    def breaking(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("breaking.html", request, b=q.breaking(s, self.settings, now), limit=self.settings.monitor.alerts_per_day,
                         phone=bool(self.env.telegram_bot_token and self.env.telegram_chat_id))

    def x_feed(self, request: Request, s: Session, now: datetime) -> Response:
        market = request.query_params.get("market")
        market = market if market in MARKET_NAMES else None
        monitor = self.settings.monitor
        missing = [name for name, there in (("key", self.env.x_bearer_token), ("accounts", any(monitor.x_accounts.values())),
                                            ("switch", monitor.enabled and self.settings.collectors[SOURCE].enabled)) if not there]
        return self.page("xfeed.html", request, f=q.x_feed(s, self.settings, now, market=market), market=market, MARKET_NAMES=MARKET_NAMES, missing=missing,
                         limit=monitor.x_alerts_per_day, alerts=[MARKET_NAMES[m] for m in monitor.x_alert_markets])

    def research(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("research.html", request, health=check_health(self.read, self.settings, self.env), runs=q.runs(s),
                         daily=q.daily(s, now, starting=self.runner.working()), mine=self.runner.working(),
                         problem=self.runner.problem(), scheduled=schedule.is_on() if schedule.on_mac() else None,
                         start=self.settings.daily.start, spent=spent_today_usd(s), cap=self.settings.budget.daily_cap_usd,
                         billing=self.env.claude_billing)

    def search(self, request: Request, s: Session, now: datetime) -> Response:
        words, market = request.query_params.get("q", "")[:60], market_of(request)
        results = q.search(s, words, first=market)
        typed = words.strip().upper()
        exact = results and results[0].ticker in (typed, *([typed + canada.SUFFIX] if market == "ca" else []))
        others = instruments.search(words)
        if request.url.path.endswith(".json"):
            return JSONResponse([*({"ticker": r.ticker, "name": r.name} for r in results), *({"ticker": x.symbol, "name": x.name, "href": x.href} for x in others)])
        if not exact and (x := instruments.find(words)):
            return RedirectResponse(x.href, 303)
        if exact or len(results) == 1 and not others:
            return RedirectResponse(request.url_for("company", ticker=results[0].ticker), 303)
        return self.page("search.html", request, words=words, results=results, others=others)

    def ask(self, request: Request, s: Session, now: datetime) -> Response:
        canadian, region = market_of(request) == "ca", region_of(market_of(request))
        return self.page("ask.html", request, chats=q.chats(s), past=q.past_views(s, now, canadian=canadian, region=region), quick=QUICK_CANADA if canadian else QUICK_REGIONS.get(region, QUICK), chat=None, longest=LONGEST_QUESTION, busy=False,
                         started=request.query_params.get("q", "")[:LONGEST_QUESTION], billing=self.env.claude_billing)

    def chat(self, request: Request, s: Session, now: datetime) -> Response:
        active = self.asker.current
        questions = found(q.chat(s, request.path_params["id"], active))
        return self.page("ask.html", request, chats=[], past=[], quick=[], chat=questions, longest=LONGEST_QUESTION, started="",
                         busy=request.query_params.get("busy") == "1", billing=self.env.claude_billing)

    def goals(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("goals.html", request, g=current_goals(s) or Goals(), problems={}, typed={}, limits=self.settings.limits,
                         saved=request.query_params.get("saved") == "1")

    def broker(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("broker.html", request, readings=q.broker(s), problem=None, ports=self.settings.broker.ports, link=q.practice_link(s))

    def holdings(self, request: Request, s: Session, now: datetime) -> Response:
        shown_in = "USD" if request.query_params.get("in") == "USD" else "CAD"
        report = request.url.path.endswith("/report")
        return self.page("holdings_report.html" if report else "holdings.html", request, h=q.holdings(s, shown_in, now), shown_in=shown_in,
                         notes=q.notes(s), problem=None, skipped=q.skipped_words(request.query_params.get("skipped", "")),
                         saved=request.query_params.get("saved") == "1", today=now.astimezone(NEW_YORK).date())

    def notes(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("notes.html", request, notes=q.notes(s))

    def strategies(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("strategies.html", request, strategies=q.strategies(s, self.lab.current), practices=q.practices(s, self.lab.current),
                         examples=EXAMPLES)

    def new_strategy(self, request: Request, s: Session, now: datetime) -> Response:
        example = EXAMPLES.get(request.query_params.get("example", "trend"), EXAMPLES["trend"])
        return self._editor(request, {"name": example[0], "code": example[2], "tickers": request.query_params.get("ticker", "SPY")[:60]})

    def strategy(self, request: Request, s: Session, now: datetime) -> Response:
        shown = found(q.strategy(s, request.path_params["id"], self.lab.current))
        last = shown.runs[0] if shown.runs else None
        period = "all"
        if last:
            period = min((p for p in PERIODS if p != "all"), key=lambda p: abs(int(p) - (last.at.date() - last.since).days)) if last.since else "all"
        return self._editor(request, {"name": shown.name, "code": shown.code, "tickers": ", ".join(last.tickers) if last else "SPY",
                                      "money": f"{last.money:.0f}" if last else "", "period": period},
                            shown=shown, saved=request.query_params.get("saved") == "1", busy=request.query_params.get("busy") == "1")

    def _editor(self, request: Request, typed: dict[str, str], *, shown=None, problem: str | None = None, status: int = 200,
                saved: bool = False, busy: bool = False) -> Response:
        typed = {"name": "", "code": "", "tickers": "", "money": "", "period": "all"} | typed
        return self.page("strategy.html", request, status, typed=typed, shown=shown, problem=problem, saved=saved, busy=busy, periods=PERIODS,
                         usual=self.settings.account.paper_equity_usd, longest=LONGEST_CODE, most=MOST_TICKERS)

    def strategy_run(self, request: Request, s: Session, now: datetime) -> Response:
        run = found(q.strategy_run(s, request.path_params["id"], self.lab.current))
        return self.page("strategy_run.html", request, run=run, checks=verdicts(run.result, run.versions) if run.result else [],
                         rules=self.settings.trading)

    def practice(self, request: Request, s: Session, now: datetime) -> Response:
        return self.page("practice.html", request, p=found(q.practice(s, request.path_params["id"], self.lab.current, now)),
                         busy=request.query_params.get("busy") == "1")

    # Buttons

    def save_strategy(self, request: Request) -> Response:
        """Saves, and with the other button also tests. Whatever is wrong, the page comes back with everything that was typed."""
        form, now = request.state.form, datetime.now(UTC)
        typed = {k: form.get(k, "") for k in ("name", "code", "tickers", "money", "period")}
        typed["code"] = typed["code"].replace("\r\n", "\n")
        number, testing = form.get("id", ""), form.get("do") == "test"
        with self.write.begin() as s:
            row = found(s.get(Strategy, int(number))) if number.isdecimal() and len(number) < 18 else None
            try:
                if not typed["code"].strip():
                    raise ValueError("The strategy has no code yet.")
                if len(typed["code"]) > LONGEST_CODE:
                    raise ValueError(f"The code is too long. It can have {LONGEST_CODE:,} characters.")
                run = self._asked(s, typed, now) if testing else None
            except (ValueError, HTTPException) as e:
                return self._editor(request, typed, shown=row and q.strategy(s, row.id, self.lab.current), status=400,
                                    problem=e.detail if isinstance(e, HTTPException) else str(e))
            if row is None:
                s.add(row := Strategy())
            row.name, row.code, row.saved_at = typed["name"].strip()[:80] or "My strategy", typed["code"], now
            s.flush()
            strategy_id = row.id
        if run is None:
            return RedirectResponse(f"/strategies/{strategy_id}?saved=1", 303)
        run.strategy_id = strategy_id
        started = self.lab.start(run)
        return RedirectResponse(f"/strategies/runs/{started}" if started else f"/strategies/{strategy_id}?busy=1", 303)

    def _asked(self, s: Session, typed: dict[str, str], now: datetime) -> StrategyRun:
        """The test that was asked for. Raises ValueError with words for the owner."""
        tickers = list(dict.fromkeys(self._listed(s, t.strip()[:60]) for t in typed["tickers"].split(",") if t.strip()))
        if not 1 <= len(tickers) <= MOST_TICKERS:
            raise ValueError(f"Choose 1 to {MOST_TICKERS} stocks or funds, with commas between them.")
        if len({canada.currency(t) for t in tickers}) > 1:
            raise ValueError("Test Canadian and US stocks separately, because their prices are in different dollars.")
        try:
            money = float(typed["money"].strip().removeprefix("$").replace(",", "") or self.settings.account.paper_equity_usd)
        except ValueError:
            money = 0
        if not LEAST_MONEY * len(tickers) <= money <= MOST_MONEY:  # also refuses "nan"
            raise ValueError(f"Write an amount from {money_words(LEAST_MONEY * len(tickers))} to {money_words(MOST_MONEY)}.")
        since = None if typed["period"] not in PERIODS or typed["period"] == "all" else now.astimezone(NEW_YORK).date() - timedelta(int(typed["period"]))
        return StrategyRun(code=typed["code"], tickers=tickers, money=money, since=since, started_at=now, status="working")

    def remove_strategy(self, request: Request) -> Response:
        with self.write.begin() as s:
            s.delete(found(self._numbered(s, Strategy, request.state.form)))
        return RedirectResponse("/strategies", 303)

    def start_practice(self, request: Request) -> Response:
        now = datetime.now(UTC)
        with self.write.begin() as s:
            run = found(self._numbered(s, StrategyRun, request.state.form))
            if run.status != "done" or run.practice_id:
                raise HTTPException(409, "Test the strategy first.")
            row = StrategyPractice(strategy_id=run.strategy_id, code=run.code, tickers=run.tickers, money=run.money, started_at=now,
                                   begins=order_day(self.settings, now))
            s.add(row)
            s.flush()
            practice_id = row.id
        return self._look(practice_id, now)

    def update_practice(self, request: Request) -> Response:
        with self.read() as s:
            practice_id = found(self._numbered(s, StrategyPractice, request.state.form)).id
        return self._look(practice_id, datetime.now(UTC))

    def stop_practice(self, request: Request) -> Response:
        now = datetime.now(UTC)
        with self.write.begin() as s:
            row = found(self._numbered(s, StrategyPractice, request.state.form))
            row.ended_on, practice_id = row.ended_on or now.astimezone(NEW_YORK).date(), row.id
        return self._look(practice_id, now)

    def _look(self, practice_id: int, now: datetime) -> Response:
        """Work out how a practice is going."""
        with self.read() as s:
            p = s.get_one(StrategyPractice, practice_id)
            run = StrategyRun(strategy_id=p.strategy_id, practice_id=p.id, code=p.code, tickers=p.tickers, money=p.money, started_at=now,
                              status="working")
        return RedirectResponse(f"/strategies/practice/{practice_id}" + ("" if self.lab.start(run) else "?busy=1"), 303)

    @staticmethod
    def _numbered(s: Session, table: type, form: dict[str, str]):
        number = form.get("id", "")
        return s.get(table, int(number)) if number.isdecimal() and len(number) < 18 else None

    def ask_question(self, request: Request) -> Response:
        if self.demo:
            raise HTTPException(409, "Questions are off with sample data. Start the app without --demo to ask about your own.")
        form = request.state.form
        text, chat = form.get("text", "").strip(), form.get("chat", "")
        market = form.get("about", "")
        if market in ABOUT and text and not (CANADIAN if market == "ca" else regions.ASKED[market]).search(text):
            text += f" ({ABOUT[market]})"  # Claude and the owner both see it
        if not text or len(text) > LONGEST_QUESTION:
            raise HTTPException(400, f"Write a question of at most {LONGEST_QUESTION} characters.")
        chat_id = int(chat) if chat.isdecimal() and len(chat) < 18 else None
        with self.read() as s:
            first = s.get(Question, chat_id) if chat_id else None
            if chat_id and (first is None or first.chat_id is not None):
                raise HTTPException(404)
        started = self.asker.ask(text, chat_id)
        if started is None:  # one question at a time
            if chat_id is None:
                raise HTTPException(409, "Another question is still being answered. Try again when it is done.")
            return RedirectResponse(f"/ask/{chat_id}?busy=1", 303)
        return RedirectResponse(f"/ask/{started}#latest", 303)

    def save_goals(self, request: Request) -> Response:
        form = {k: v.strip() for k, v in request.state.form.items() if k in Goals.model_fields}
        lists = ("prefer", "avoid", "never_buy")
        values = {k: [w.strip() for w in v.split(",") if w.strip()] if k in lists else v for k, v in form.items() if v}
        try:
            goals = Goals.model_validate(values)
        except ValidationError as e:
            problems = {str(p["loc"][0]): "This is too long." if "long" in p["type"] else "This number isn't possible here."
                        for p in e.errors()}
            return self.page("goals.html", request, 400, g=Goals(), problems=problems, typed=form, limits=self.settings.limits, saved=False)
        with self.write.begin() as s:
            if goals != current_goals(s):
                s.add(OwnerGoals(saved_at=datetime.now(UTC), goals=goals.model_dump(mode="json")))
        return RedirectResponse("/goals?saved=1", 303)

    def import_holdings(self, request: Request) -> Response:
        """Keeps the list that a file holds, in place of the last one of the same name."""
        form, now = request.state.form, datetime.now(UTC)
        name, today = form.get("name", "").strip()[:60] or "My account", now.astimezone(NEW_YORK).date()
        try:
            if not form.get("text", "").strip():
                raise holdings.FileError("Choose a file first.")
            rows, skipped, day = holdings.read(form["text"], "USD" if form.get("currency") == "USD" else "CAD")
        except holdings.FileError as e:
            with self.read() as s:
                return self.page("holdings.html", request, 400, h=q.holdings(s, "CAD", now), shown_in="CAD", notes=q.notes(s), problem=str(e),
                                 skipped=[], saved=False, today=today)
        with self.write.begin() as s:
            q.find_listings(s, rows)
            s.add(HoldingsImport(name=name, imported_at=now, day=day if day and day <= today else today, rows=rows))
        return RedirectResponse("/holdings?saved=1" + (f"&skipped={quote('|'.join(skipped[:8]))}" if skipped else ""), 303)

    def remove_holdings(self, request: Request) -> Response:
        with self.write.begin() as s:
            s.execute(delete(HoldingsImport).where(HoldingsImport.name == request.state.form.get("name", "")))
        return RedirectResponse("/holdings", 303)

    def add_note(self, request: Request) -> Response:
        form = request.state.form
        text, typed = form.get("text", "").replace("\r\n", "\n").strip(), form.get("ticker", "").strip()[:60]
        if not text or len(text) > LONGEST_NOTE:
            raise HTTPException(400, f"Write a note of at most {LONGEST_NOTE:,} characters.")
        with self.write.begin() as s:
            ticker = self._listed(s, typed) if typed else None
            s.add(Note(ticker=ticker, text=text, written_at=datetime.now(UTC)))
        return RedirectResponse(f"/company/{quote(ticker)}#notes" if ticker and form.get("to") == "company" else "/notes", 303)

    def remove_note(self, request: Request) -> Response:
        with self.write.begin() as s:
            note = found(self._numbered(s, Note, request.state.form))
            ticker = note.ticker
            s.delete(note)
        return RedirectResponse(f"/company/{quote(ticker)}#notes" if ticker and request.state.form.get("to") == "company" else "/notes", 303)

    def read_broker(self, request: Request) -> Response:
        if self.demo:
            raise HTTPException(409, "Your account isn't read with sample data. Start the app without --demo.")
        try:
            readings = broker.read(self.settings.broker)
        except broker.BrokerError as e:
            with self.read() as s:
                return self.page("broker.html", request, 502, readings=q.broker(s), problem=str(e), ports=self.settings.broker.ports, link=q.practice_link(s))
        with self.write.begin() as s:
            s.add_all(readings)
        return RedirectResponse("/broker", 303)

    def link_practice(self, request: Request) -> Response:
        """Only a switch. The pipeline places the orders, and this checks that it will find a practice account."""
        if self.demo:
            raise HTTPException(409, "Interactive Brokers can't be used with sample data. Start the app without --demo.")
        try:
            practice.turn_on(self.write, self.settings.broker)
        except practice.PracticeError as e:
            with self.read() as s:
                return self.page("broker.html", request, 502, readings=q.broker(s), problem=str(e), ports=self.settings.broker.ports, link=q.practice_link(s))
        return RedirectResponse("/broker", 303)

    def unlink_practice(self, request: Request) -> Response:
        practice.turn_off(self.write)
        return RedirectResponse("/broker", 303)

    def watch(self, request: Request) -> Response:
        form, now = request.state.form, datetime.now(UTC)
        typed = form.get("ticker", "").strip()[:60]
        with self.write.begin() as s:
            if form.get("start"):  # the main markets, for an empty list
                codes = [c for c in instruments.START if ":" in c or s.query(Asset.id).filter(Asset.symbol == c).first()]
            else:
                codes = [self._followable(s, typed, market_of(request))]
            if form.get("remove"):
                s.execute(delete(Watched).where(Watched.ticker.in_(codes)))
            else:
                full = len(watched(s)) >= MOST_WATCHED
                for i, code in enumerate(codes):
                    if full and ":" not in code and code not in watched(s):
                        raise HTTPException(409, f"The watchlist is full. It holds {MOST_WATCHED} companies.")
                    s.execute(insert(Watched).values(ticker=code, added_at=now + timedelta(microseconds=i)).on_conflict_do_nothing())
        return self._back(form, codes[0])

    def _followable(self, s: Session, typed: str, market: str) -> str:
        """The ticker or code of what was typed. A listing's own ticker goes before the name of a coin or an index."""
        if x := instruments.find(typed):
            return x.code
        if (x := instruments.named(typed)) and s.query(Asset.id).filter(Asset.symbol == typed.upper()).first() is None:
            return x.code
        return self._listed(s, typed, market)

    def flag(self, request: Request) -> Response:
        form = request.state.form
        code = form.get("ticker", "")[:60]
        with self.write.begin() as s:
            row = found(s.query(Watched).filter(Watched.ticker == code).first())
            row.flagged = form.get("flagged") == "1"
        return self._back(form, code)

    def save_settings(self, request: Request) -> Response:
        """These belong to this browser, so they are kept in it and not in the database."""
        form, response = request.state.form, RedirectResponse("/settings", 303)
        if form.get("look", "") in LOOKS and form.get("do") == "look":
            response.set_cookie("look", form.get("look", ""), **KEPT)
        if form.get("do") == "bar":
            response.set_cookie("bar", "off" if form.get("bar") == "off" else "on", **KEPT)
        return response

    def add_alert(self, request: Request) -> Response:
        form, now = request.state.form, datetime.now(UTC)
        price = price_typed(form.get("price", ""))
        if price is None:
            raise HTTPException(400, "Write the price as a number, such as 45.50.")
        with self.write.begin() as s:
            ticker = self._listed(s, form.get("ticker", "").strip()[:60])
            last = q.last_close(s, ticker, now)
            if last is None:
                raise HTTPException(409, f"There is no recent price of {ticker} to compare with.")
            if round(price, 4) == round(last, 4):
                raise HTTPException(400, f"{ticker} already costs that much.")
            s.add(PriceAlert(ticker=ticker, rises=price > last, price=price, set_at=now))
        return self._back(form, ticker)

    def remove_alert(self, request: Request) -> Response:
        form = request.state.form
        number = form.get("id", "")
        with self.write.begin() as s:
            alert = found(s.get(PriceAlert, int(number)) if number.isdecimal() and len(number) < 18 else None)
            ticker = alert.ticker
            s.delete(alert)
        return self._back(form, ticker)

    @staticmethod
    def _listed(s: Session, typed: str, market: str = "us") -> str:
        """The ticker of what the owner typed, which can also be a name that only one company has. Both count in the chosen market first."""
        code, toronto = typed.upper(), canada.find(typed.upper().removesuffix(canada.SUFFIX) + canada.SUFFIX)
        if toronto and (market == "ca" or canada.is_canadian(code)):
            return toronto.symbol
        if s.query(Asset.id).filter(Asset.symbol == code).first():
            return code
        for canadian in (market == "ca", market != "ca"):
            if match := q.search(s, typed, limit=2, canadian=canadian):
                if len(match) == 1:
                    return match[0].ticker
                break
        raise HTTPException(400, f"“{typed}” isn't one stock or fund that the app knows. Try its ticker, such as AAPL, or RY.TO for one in Toronto.")

    @staticmethod
    def _back(form: dict[str, str], ticker: str) -> Response:
        if form.get("to") != "watchlist":
            return RedirectResponse(quote(instruments.href(ticker)), 303)
        kept = {"list": form.get("list") if form.get("list") in ("all", "flagged") else "", "edit": "1" if form.get("edit") == "1" else ""}
        query = urlencode({k: v for k, v in kept.items() if v})
        return RedirectResponse("/watchlist" + (f"?{query}" if query else ""), 303)

    def run_research(self, request: Request) -> Response:
        if self.demo:
            raise HTTPException(409, "Sample data can't be researched. Start the app without --demo to run the real research.")
        with self.read() as s:
            daily = q.daily(s, datetime.now(UTC), starting=self.runner.working())
        # A second run on one day uses the plan again, so the page asks first. This catches a page left open.
        if daily.state != "working" and (not daily.finished or request.query_params.get("again") == "yes"):
            self.runner.start()
        return RedirectResponse("/research", 303)

    def pause_research(self, request: Request) -> Response:
        set_paused(self.write, True)  # first, so that the background job doesn't carry on with a run stopped here
        self.runner.stop()
        return RedirectResponse("/research", 303)

    def resume_research(self, request: Request) -> Response:
        set_paused(self.write, False)
        return RedirectResponse("/research", 303)

    def pause_trading(self, request: Request) -> Response:
        with self.write.begin() as s:
            if not q.halts(s):
                pull_kill_switch(s, "paused by the owner in the app", datetime.now(UTC))
        return RedirectResponse("/portfolio", 303)

    def resume_trading(self, request: Request) -> Response:
        with only_one(self.write), self.write.begin() as s:
            reset_kill_switch(s, datetime.now(UTC))
        return RedirectResponse("/portfolio", 303)

    def app(self) -> Starlette:
        def screen(path: str, show: Callable) -> Route:
            def handle(request: Request) -> Response:
                with self.read() as s:
                    shown = show(request, s, datetime.now(UTC))
                if request.query_params.get("market") in MARKETS:  # the switch was used, so keep the choice
                    shown.set_cookie("market", request.query_params["market"], **KEPT)
                return shown
            return Route(path, handle, name=show.__name__ if not path.endswith(".json") else None)

        def button(path: str, press: Callable, largest: int = LARGEST_FORM) -> Route:
            async def handle(request: Request) -> Response:
                if not same_site(request):
                    raise HTTPException(403, "This button only works from the app itself.")
                body = b""
                async for part in request.stream():
                    if len(body := body + part) > largest:
                        raise HTTPException(413, "That is too much text.")
                request.state.form = dict(parse_qsl(body.decode(errors="replace")))
                return await run_in_threadpool(press, request)
            return Route(path, handle, methods=["POST"])

        return Starlette(
            routes=[
                screen("/", self.home), screen("/themes", self.themes), screen("/themes/{id:int}", self.theme),
                screen("/forecasts", self.forecasts), screen("/forecasts/{id:int}", self.forecast),
                screen("/portfolio", self.portfolio), screen("/explore", self.explore), screen("/markets", self.markets),
                screen("/quote/{symbol}", self.quote), screen("/settings", self.settings_page), button("/settings", self.save_settings),
                screen("/world", self.world), screen("/takeovers", self.takeovers), screen("/other", self.other_investments),
                screen("/predictions", self.predictions_page), screen("/map", self.company_map),
                screen("/company/{ticker}", self.company), screen("/company/{ticker}/financials", self.financials),
                screen("/company/{ticker}/events", self.events), screen("/company/{ticker}/outlook", self.outlook),
                screen("/company/{ticker}/options", self.options), button("/company/{ticker}/options", self.look_up_options),
                screen("/crypto/{coin}", self.coin), screen("/watchlist", self.watchlist), button("/watchlist", self.watch), button("/watchlist/flag", self.flag), button("/alerts", self.add_alert),
                button("/alerts/remove", self.remove_alert), screen("/screener", self.screener),
                screen("/news", self.news), screen("/news/breaking", self.breaking), screen("/news/x", self.x_feed), screen("/research", self.research),
                screen("/search", self.search), screen("/search.json", self.search),
                screen("/ask", self.ask), screen("/ask/{id:int}", self.chat), button("/ask", self.ask_question),
                screen("/goals", self.goals), button("/goals", self.save_goals),
                screen("/holdings", self.holdings), screen("/holdings/report", self.holdings),
                button("/holdings", self.import_holdings, LARGEST_FILE_FORM), button("/holdings/remove", self.remove_holdings),
                screen("/notes", self.notes), button("/notes", self.add_note), button("/notes/remove", self.remove_note),
                screen("/broker", self.broker), button("/broker", self.read_broker),
                button("/broker/practice/on", self.link_practice), button("/broker/practice/off", self.unlink_practice),
                screen("/strategies", self.strategies), screen("/strategies/new", self.new_strategy),
                button("/strategies", self.save_strategy, LARGEST_CODE_FORM), button("/strategies/remove", self.remove_strategy),
                screen("/strategies/{id:int}", self.strategy), screen("/strategies/runs/{id:int}", self.strategy_run),
                button("/strategies/practice", self.start_practice), button("/strategies/practice/update", self.update_practice),
                button("/strategies/practice/stop", self.stop_practice), screen("/strategies/practice/{id:int}", self.practice),
                button("/research/run", self.run_research), button("/research/pause", self.pause_research),
                button("/research/resume", self.resume_research),
                button("/trading/pause", self.pause_trading), button("/trading/resume", self.resume_trading),
                Mount("/static", StaticFiles(directory=HERE / "static"), name="static")],
            # Other websites open in the same browser must not reach the app under a name of their own.
            middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]), Middleware(Headers)],
            exception_handlers={HTTPException: self.refused, OperationalError: self.no_database, ProgrammingError: self.no_tables})

    def refused(self, request: Request, e: HTTPException) -> Response:
        missing = e.status_code == 404
        return self.page("message.html", request, e.status_code, title="Nothing here" if missing else "That didn't work",
                         text="This page doesn't exist, or its data isn't in the database." if missing else e.detail, command=None)

    def no_database(self, request: Request, e: Exception) -> Response:
        log.error("database: %s", e)
        return self.page("message.html", request, 503, title="The database isn't running",
                         text="Open Docker, then start the database with this command and reload the page.",
                         command="docker compose up -d --wait")

    def no_tables(self, request: Request, e: Exception) -> Response:
        log.error("tables: %s", e)
        return self.page("message.html", request, 503, title="The database needs an update",
                         text="Run this command, then reload the page.", command="uv run desk init-db")


def tone_of(request: Request) -> str:
    """The marks that Home's news is filtered by, or none."""
    picked = request.query_params.get("news", "")
    return picked if picked in ("bullish", "bearish") else ""


def market_of(request: Request) -> str:
    """The market whose stocks the owner looks at, one of `MARKETS`."""
    chosen = request.query_params.get("market")
    chosen = chosen if chosen in MARKETS else request.cookies.get("market")
    return chosen if chosen in MARKETS else "us"


def region_of(market: str) -> str | None:
    """Asia, emerging markets or crypto. They pick from the US listings, while the US and Canada are each a whole."""
    return market if market in regions.PLACES else None


def listing_in(ticker: str, market: str) -> str | None:
    """The symbol of the same company in a market of the switch."""
    if region := region_of(market):
        us = canada.in_market(ticker, "us")
        return us if us and regions.belongs(us, region) else None
    return canada.in_market(ticker, market)


def day_typed(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def price_typed(text: str) -> float | None:
    try:
        price = float(text.strip().upper().removeprefix("C").removeprefix("$").replace(",", ""))
    except ValueError:
        return None
    return price if 0 < price < 1e7 else None  # also refuses "nan"


def found(value):
    if value is None:
        raise HTTPException(404)
    return value


def same_site(request: Request) -> bool:
    """Browsers send the page's own address with every form. Another website's form is refused."""
    origin = request.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc == request.headers.get("host")


class Headers:
    """Adds headers that keep other sites from framing the app, and the app from loading anything from outside."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def add(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"content-security-policy", (
                    b"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                    b"frame-ancestors 'none'; base-uri 'none'; form-action 'self'")),
                    (b"referrer-policy", b"same-origin"), (b"x-content-type-options", b"nosniff")]
            await send(message)
        await self.app(scope, receive, add if scope["type"] == "http" else send)


def run(demo: Annotated[bool, typer.Option(help="Show invented sample data, in a separate database.")] = False,
        port: int = 8321, browser: Annotated[bool, typer.Option(help="Open the app in your browser.")] = True) -> None:
    """Open your trading app in the browser. Stop it with Ctrl+C."""
    env, settings = Env(), load_settings()
    url = make_url(env.database_url.get_secret_value())
    sessions = open_demo(url, settings) if demo else sessionmaker(create_engine(url, pool_pre_ping=True))
    address = f"http://127.0.0.1:{port}"
    typer.echo(f"Your app is at {address}. Press Ctrl+C to stop it.")
    if browser:
        threading.Timer(1, webbrowser.open, [address]).start()
    uvicorn.run(Desk(sessions, settings, env, demo=demo).app(), host="127.0.0.1", port=port, log_level="warning")


def main() -> None:
    typer.run(run)
