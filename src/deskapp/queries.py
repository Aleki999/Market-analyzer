"""What each screen shows, read from the research system's tables. Nothing here writes.

Every function takes an open session and returns plain values for the templates.
"""

import math
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace as Item
from urllib.parse import quote, urlsplit

from sqlalchemy import ColumnElement, func, or_, select, text, true
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased

from tradingdesk import canada, regions
from tradingdesk import practice as executor
from tradingdesk import posts as x_posts
from tradingdesk.aftermath import AFTER, known_at, moves, post_moves, score_posts, scores
from tradingdesk.breaking import TYPES, halts as trading_halts, new_york_day, today as read_today
from tradingdesk.budget import NEW_YORK
from tradingdesk.calendar import horizon_end, order_day
from tradingdesk.chains import last_chain, live_themes
from tradingdesk.collectors.base import new_york
from tradingdesk.collectors.canada import ESTIMATED
from tradingdesk.collectors.crypto import COINS
from tradingdesk.collectors.world import ECONOMIES, INDICATORS, LANES
from tradingdesk.config import Settings
from tradingdesk.daily import STEPS, is_paused
from tradingdesk.goals import Goals, current_goals, with_goals
from tradingdesk.macro import coming_up, official_figures
from tradingdesk.monitor import SILENT_AFTER, last_sign
from tradingdesk.paper import day_loss, open_halts, positions
from tradingdesk.risk import Account, Decision, Idea, decide_buy
from tradingdesk.signals import MARKET, crowding, share_counts
from tradingdesk.tables import (
    AccountDay, AgentRun, Asset, Bar, BreakingEvent, BrokerReading, ChainLink, CollectorRun, CompanyCode, CompanyEvent, CompanyRelation, DailyRun, DailyStep, DealFiling, Dividend, Evidence, Fill, Note, Observation,
    Order, PriceAlert, Proposal, Question, RiskDecision, Strategy, StrategyPractice, StrategyRun, Theme, ThemeChain, ThemeUpdate, Thesis, Triage, Verdict, Watched, WorldEvent, XPost,
)
from tradingdesk.trading import account_now, market_now
from tradingdesk.watching import held_rows, reached, restated, watched

from . import alternatives, companymap, deals, events, fear, financials, instruments, views
from . import holdings as own
from . import options as own_options
from .result_chart import result_chart
from .stockchart import Day

AREAS = {"industry_trends": "Industries", "technology_and_events": "Technology and events",
         "regulation_spending_courts": "Rules, spending and courts", "trade_and_foreign_affairs": "Trade and foreign affairs",
         "central_banks": "Central banks", "growth_inflation_jobs_credit": "Growth, prices and jobs"}
SECTORS = {"XLB": "Materials", "XLC": "Communication", "XLE": "Energy", "XLF": "Financials", "XLI": "Industrials",
           "XLK": "Technology", "XLP": "Everyday goods", "XLRE": "Real estate", "XLU": "Utilities", "XLV": "Health care",
           "XLY": "Shopping and leisure"}
# Triage's industries, with the fund that follows each.
INDUSTRIES = {"materials": "XLB", "communication": "XLC", "energy": "XLE", "financials": "XLF", "industrials": "XLI", "technology": "XLK",
              "consumer_staples": "XLP", "real_estate": "XLRE", "utilities": "XLU", "health_care": "XLV", "consumer_discretionary": "XLY"}
INDEXES = {"SPY": "S&P 500", "QQQ": "Nasdaq 100", "IWM": "Small companies"}
# How a forecast names what the stock is compared with.
VERSUS = {"SPY": "the S&P 500", "QQQ": "the Nasdaq 100", "IWM": "small companies", "XLB": "materials stocks",
          "XLC": "communication stocks", "XLE": "energy stocks", "XLF": "financial stocks", "XLI": "industrial stocks",
          "XLK": "technology stocks", "XLP": "makers of everyday goods", "XLRE": "real estate stocks", "XLU": "utilities",
          "XLV": "health care stocks", "XLY": "consumer stocks"}
STOCKS = ("CS", "ADRC")  # common stock, and foreign companies listed in the US
TRACKED_DAYS = 180  # of breaking news and posts on X
FEED_DAYS, FEED_LENGTH = 3, 60  # of the X feed
MOVER_PRICE, MOVER_VALUE = 5, 20_000_000  # leave out penny stocks and thin trading, which jump every day


# --- shared pieces


def web_link(url: str | None) -> str | None:
    """Only ordinary web addresses become links, since the address comes from outside."""
    return url if url and urlsplit(url).scheme in ("http", "https") else None


def sourced(session: Session, claims: Iterable[dict]) -> list[Item]:
    claims = list(claims)
    found = {e.id: e for e in session.scalars(select(Evidence).where(
        Evidence.id.in_({c["evidence_id"] for c in claims})))}
    shown = []
    for c in claims:
        e = found.get(c["evidence_id"])
        shown.append(Item(evidence_id=c["evidence_id"], statement=c["statement"], quote=c["quote"], url=web_link(e and e.url), outlet=outlet(e) if e else "",
                          title=e.title if e else "", at=e and (e.published_at or e.first_seen_at)))
    return shown


def outlet(e: Evidence) -> str:
    host = (urlsplit(e.url or "").hostname or e.source).removeprefix("www.")
    return e.author if e.author and e.kind != "social" else host


def names(session: Session, tickers: Iterable[str]) -> dict[str, str]:
    found = dict(session.execute(select(Asset.symbol, Asset.name).where(Asset.symbol.in_(set(tickers)))).all())
    return {t: x.name if (x := canada.find(t)) else short_name(found.get(t) or t) for t in tickers}


def short_name(name: str) -> str:
    """Registered names carry the type of share, which says nothing to a reader."""
    for tail in (" Common Stock", " Class A", " Ordinary Shares", " American Depositary Shares", " Common Shares"):
        name = name.split(tail)[0]
    return name.rstrip(" ,-")


def history(session: Session, symbols: Iterable[str], since: date, now: datetime) -> dict[str, list[tuple[date, float]]]:
    """Daily closes, restated for splits that have happened."""
    symbols, found = set(symbols), defaultdict(list)
    for symbol, start, close in session.execute(select(Bar.symbol, Bar.start, Bar.close).where(
            Bar.symbol.in_(symbols), Bar.timeframe == "1Day", Bar.start >= new_york(since), Bar.first_seen_at <= now)
            .order_by(Bar.start)):
        found[symbol].append((start.astimezone(NEW_YORK).date(), close))
    today = now.astimezone(NEW_YORK).date()
    for symbol, day, ratio in session.execute(select(
            Observation.entity, Observation.period_end, Observation.value).where(
            Observation.series == "split", Observation.entity.in_(symbols), Observation.period_end <= today)):
        rows = found.get(symbol)
        if rows and rows[-1][0] >= day:
            found[symbol] = [(d, c / float(ratio)) if d < day else (d, c) for d, c in rows]
    return dict(found)


def day_text(value: date) -> str:
    return f"{value:%B} {value.day}, {value.year}"


def change(rows: Sequence[tuple[date, float]] | None, days: int) -> float | None:
    if not rows or len(rows) <= days or not rows[-1 - days][1]:
        return None
    return rows[-1][1] / rows[-1 - days][1] - 1


# --- account


def account(session: Session, now: datetime) -> Item | None:
    """The practice account after its latest settled day, or none if it was never opened."""
    days = session.scalars(select(AccountDay).order_by(AccountDay.day)).all()
    if not days:
        return None
    first, last = days[0], days[-1]
    held = [p for p in positions(session, last.day, now)]
    named = names(session, [p.entry.ticker for p in held])
    return Item(
        day=last.day, equity=last.equity, cash=last.cash, start=first.equity, opened=first.day,
        gain=last.equity - first.equity, gain_pct=last.equity / first.equity - 1,
        day_gain=last.equity - days[-2].equity if len(days) > 1 else None,
        day_pct=last.equity / days[-2].equity - 1 if len(days) > 1 else None,
        points=[(d.day, d.equity) for d in days], invested=sum(p.value for p in held),
        positions=[Item(ticker=p.entry.ticker, name=named[p.entry.ticker], quantity=p.quantity, paid=p.paid, price=p.price,
                        value=p.value, gain=(p.price - p.paid) * p.quantity, gain_pct=p.price / p.paid - 1, stop=p.stop,
                        bought_on=p.bought_on, max_days=p.entry.max_days, theme_id=p.theme_id, thesis_id=p.entry.thesis_id,
                        stale=p.priced_on != last.day) for p in sorted(held, key=lambda p: -p.value)])


def halts(session: Session) -> list[str]:
    return open_halts(session)


def limits(session: Session, settings: Settings, shown: Item) -> list[Item]:
    """How much of each limit the positions use."""
    rules, by_theme = with_goals(settings, current_goals(session)).limits, defaultdict(float)
    for p in shown.positions:
        by_theme[p.theme_id] += p.value
    used = [Item(name="Invested in total", used=100 * shown.invested / shown.equity, most=rules.max_invested_pct, stops=False)]
    if by_theme:
        theme_id, value = max(by_theme.items(), key=lambda kv: kv[1])
        used.append(Item(name=f"Largest theme: {session.get_one(Theme, theme_id).name}", used=100 * value / shown.equity,
                         most=rules.max_theme_exposure_pct, stops=False))
        top = shown.positions[0]
        used.append(Item(name=f"Largest position: {top.name}", used=100 * top.value / shown.equity, most=rules.max_position_pct, stops=False))
    peak = max(v for _, v in shown.points)
    used.append(Item(name="Below its highest value", used=100 * (1 - shown.equity / peak), most=rules.kill_switch_drawdown_pct, stops=True))
    return used


def risk(session: Session, shown: Item, now: datetime) -> Item:
    """How the positions held now would have moved over the past year, and the account's own record.

    A measure is left out, with the reason, if a position has too few prices for it.
    """
    measures, missing = [], []
    peak, deepest = 0.0, 0.0
    for _, value in shown.points:
        peak = max(peak, value)
        deepest = max(deepest, 1 - value / peak)
    prices = history(session, [MARKET, *(p.ticker for p in shown.positions)], now.date() - timedelta(days=366), now)
    market = dict(prices.get(MARKET, []))
    if shown.opened in market and shown.day in market and shown.day > shown.opened:
        ahead = shown.gain_pct - (market[shown.day] / market[shown.opened] - 1)
        measures.append(Item(name="Against the S&P 500", shown=f"{100 * ahead:+.1f}%".replace("-", "−"),
                             note="ahead" if ahead >= 0 else "behind", about="Your gain minus the index's since the start"))
    measures.append(Item(name="Deepest fall", shown=f"{100 * deepest:.1f}%", note="so far", about="From the highest value to the lowest after it"))
    if shown.positions:
        days = sorted(market)
        series = {p.ticker: dict(prices.get(p.ticker, [])) for p in shown.positions}
        full = [(a, b) for a, b in zip(days, days[1:]) if all(a in c and b in c for c in series.values())]
        if len(full) < 60:
            short = min(series, key=lambda t: len(series[t]))
            missing.append(f"The positions share only {len(full)} days of prices, and 60 are needed. {short} has the fewest.")
        else:
            weights = {p.ticker: p.value / shown.equity for p in shown.positions}  # cash doesn't move
            own = [sum(w * (series[t][b] / series[t][a] - 1) for t, w in weights.items()) for a, b in full]
            index = [market[b] / market[a] - 1 for a, b in full]
            spread = statistics.pvariance(index)
            bad = -sorted(own)[int(.05 * len(own))]
            measures += [
                Item(name="A bad day", shown=f"{100 * max(bad, 0):.1f}%", note=f"about ${max(bad, 0) * shown.equity:,.0f}",
                     about="Today's positions lost at least this much on 1 day in 20"),
                Item(name="Yearly swings", shown=f"{100 * statistics.pstdev(own) * math.sqrt(252):.0f}%", note=(
                    f"the S&P 500 has {100 * math.sqrt(spread * 252):.0f}%"), about="How far the value typically moves in a year")]
            if spread:
                beta = statistics.covariance(own, index) * (len(own) - 1) / len(own) / spread
                measures.append(Item(name="Moves with the market", shown=f"{beta:.2f}", note="beta",
                                     about=f"If the S&P 500 falls 10%, expect about {abs(10 * beta):.0f}% {'down' if beta >= 0 else 'up'}"))
    return Item(measures=measures, missing=missing)


def goal_checks(session: Session, goals: Goals | None, shown: Item | None) -> list[Item]:
    """Whether the practice account keeps to each goal that can be measured."""
    if goals is None or shown is None:
        return []
    checks = []
    if goals.max_position_pct is not None:
        over = [p for p in shown.positions if 100 * p.value / shown.equity > goals.max_position_pct]
        top = max((100 * p.value / shown.equity for p in shown.positions), default=0)
        checks.append(Item(name=f"No position above {goals.max_position_pct:g}%", met=not over,
                           now=f"{' and '.join(p.name for p in over)} {'is' if len(over) == 1 else 'are'} above it" if over
                           else f"The largest is {top:.1f}%"))
    if goals.min_cash_pct is not None:
        part = 100 * shown.cash / shown.equity
        checks.append(Item(name=f"At least {goals.min_cash_pct:g}% in cash", met=part >= goals.min_cash_pct, now=f"{part:.1f}% is in cash"))
    if goals.max_drawdown_pct is not None:
        fall = 100 * (1 - shown.equity / max(v for _, v in shown.points))
        checks.append(Item(name=f"Never more than {goals.max_drawdown_pct:g}% below its highest value", met=fall < goals.max_drawdown_pct,
                           now=f"{fall:.1f}% below it now"))
    if goals.never_buy:
        held = [p.name for p in shown.positions if p.ticker in goals.never_buy]
        checks.append(Item(name=f"Never own {', '.join(goals.never_buy)}", met=not held,
                           now=f"{', '.join(held)} is held" if held else "None is held"))
    return checks


def size(session: Session, settings: Settings, thesis: Thesis, review: Verdict | None, now: datetime) -> Item | None:
    """What the limits would make of buying a bullish forecast now. It uses the trading job's own rules and orders nothing."""
    if thesis.stance != "bullish":
        return None
    goals = current_goals(session)
    settings = with_goals(settings, goals)
    days = session.scalars(select(AccountDay.day).order_by(AccountDay.day.desc()).limit(1)).first()
    if days:
        account = account_now(session, settings, positions(session, days, now), order_day(settings, now))
    else:
        start = settings.account.paper_equity_usd
        account = Account(equity=start, cash=start, holdings=[], new_today=0, halts=open_halts(session))
    if goals and thesis.ticker in goals.never_buy:
        d = Decision(["your goals say never to buy it"])
    else:
        d = decide_buy(Idea(thesis.ticker, thesis.theme_id, thesis.stance, thesis.trade_type, review and review.verdict,
                            review and review.adjusted_probability), account, market_now(session, settings, thesis.ticker, now),
                       settings.limits, settings.trading)
    cost = d.quantity * d.limit_price
    return Item(refusals=d.refusals, quantity=d.quantity, price=d.limit_price, stop=d.stop_price, decided_by=d.decided_by,
                cost=cost, part=cost / account.equity if account.equity > 0 else None, at_risk=d.quantity * (d.limit_price - d.stop_price))


def broker(session: Session) -> list[BrokerReading]:
    """The latest reading of each account."""
    latest = select(func.max(BrokerReading.id)).group_by(BrokerReading.broker, BrokerReading.account)
    return list(session.scalars(select(BrokerReading).where(BrokerReading.id.in_(latest)).order_by(BrokerReading.id)))


def find_listings(session: Session, rows: Sequence[dict]) -> None:
    """Adds which listing each holding belongs to, so that its prices and figures can be shown."""
    known = dict(session.execute(select(Asset.symbol, Asset.name).where(Asset.symbol.in_({r["ticker"] for r in rows}))).all())
    for r in rows:
        if listing := canada.held_as(r):
            r["listed"], r["same"] = listing.symbol, True
            continue
        name = known.get(r["ticker"])
        abroad = r["currency"] != "USD" or r["exchange"] in own.CANADIAN
        # The same letters can be another company in Canada: T is Telus there and AT&T here.
        first, other = ((words or "").upper().replace(",", " ").split()[:1] for words in (r["name"], name))
        fits = r["kind"] in ("stock", "fund") and r["ticker"] in known and (not abroad or bool(first) and first == other)
        r["listed"], r["same"] = r["ticker"] if fits else None, fits and not abroad


def exchange_rates(session: Session, now: datetime) -> tuple[dict[str, float], date | None]:
    """Canadian dollars for one of each currency, on the latest day. None that is older than ten days."""
    rows = session.execute(select(Observation.entity, Observation.value, Observation.period_end).ext(distinct_on(Observation.entity)).where(
        Observation.series == "cad_per", Observation.first_seen_at <= now, Observation.period_end >= now.date() - timedelta(days=10))
        .order_by(Observation.entity, Observation.period_end.desc())).all()
    return {r.entity: float(r.value) for r in rows}, max((r.period_end for r in rows), default=None)


def holdings(session: Session, shown_in: str, now: datetime) -> Item:
    """What the owner really holds, from files and Interactive Brokers, at the latest prices we have."""
    today, rows, sources = now.astimezone(NEW_YORK).date(), [], {}
    for file, r in held_rows(session):
        sources[file.name] = Item(name=file.name, day=file.day, file=True)
        rows.append(Item(**r, place=file.name, day=file.day))
    for b in broker(session):
        if b.practice:
            continue
        place, day = f"Interactive Brokers, ending in {b.account}", b.read_at.astimezone(NEW_YORK).date()
        sources[place] = Item(name=place, day=day, file=False)
        kinds = {"STK": "stock", "FUND": "fund", "OPT": "option", "BOND": "bond", "CRYPTO": "crypto", "FUT": "future"}
        read = [dict(ticker=p["ticker"].replace(" ", "."), name="", account="", kind=kinds.get(p["kind"], "stock"), exchange="", currency=p["currency"], quantity=p["quantity"],
                     price=p["price"], value=p["value"], paid=None if p["paid"] is None else p["paid"] * p["quantity"], paid_in=p["currency"])
                for p in b.positions if p["kind"] != "CASH"]
        read.append(dict(ticker="CASH", name="", account="", kind="cash", exchange="", currency=b.currency, quantity=b.cash, price=1.0, value=b.cash, paid=None, paid_in=b.currency))
        find_listings(session, read)
        rows += [Item(**r, place=place, day=day) for r in read]
    tickers = {r.listed for r in rows if r.listed}
    kinds = dict(session.execute(select(Asset.symbol, Asset.kind).where(Asset.symbol.in_(tickers))).all())
    codes = dict(session.execute(select(CompanyCode.ticker, CompanyCode.code).where(CompanyCode.ticker.in_(tickers))).all())
    named, prices, splits = names(session, tickers), history(session, tickers, today - timedelta(days=10), now), _splits(session, tickers, now)
    paid_out, income = _dividends(session, tickers, now), 0.0
    rates, rates_day = exchange_rates(session, now)
    for r in rows:
        r.title = named.get(r.listed) or short_name(r.name) or (f"Cash in {r.currency}" if r.kind == "cash" else r.ticker)
        r.priced = r.day
        if r.same and prices.get(r.listed) and prices[r.listed][-1][0] >= r.day:
            ratio = math.prod(ratio for day, ratio in splits.get(r.listed, ()) if day > r.day)
            r.quantity *= ratio
            r.priced, r.price = prices[r.listed][-1]
            r.value = r.price * r.quantity
        listing = canada.find(r.listed or "")
        r.fund = r.kind == "fund" or (listing is not None and listing.fund) or kinds.get(r.listed) in ("ETF", "ETV", "ETN", "ETS", "FUND")
        r.industry = "Cash" if r.kind == "cash" else "Funds" if r.fund else SECTORS.get(INDUSTRIES.get(
            listing.industry if listing else own.industry(codes.get(r.listed))), "Not known") \
            if r.kind == "stock" else {"crypto": "Crypto", "option": "Options", "bond": "Bonds", "future": "Futures"}[r.kind]
        paid_in = canada.currency(r.listed or "")
        rate = own.exchange_rate(rates, paid_in, shown_in)
        yearly = events.dividends(paid_out.get(r.listed, []), None, today, paid_in) if r.same else None
        r.income = yearly.paid * r.quantity * rate if yearly and rate else None
        income += r.income or 0
    found = own.total(rows, rates, shown_in)
    accounts = {(r.place, r.account) for r in found.rows}
    largest = [r for r in found.rows if r.kind != "cash" and not r.fund]
    return Item(**vars(found), sources=list(sources.values()), rates_day=rates_day, income=income,
                industries=own.split_by(found.rows, lambda r: r.industry, found.worth),
                accounts=own.split_by(found.rows, lambda r: r.account or r.place, found.worth) if len(accounts) > 1 else [],
                currencies=own.split_by(found.rows, lambda r: r.currency, found.worth), largest=largest[0] if largest else None,
                oldest=min((r.priced for r in found.rows if r.kind != "cash"), default=None),
                coming=coming_events(session, tickers, now, days=30))


def skipped_words(text: str) -> list[str]:
    return [t[:60] for t in text.split("|") if t][:8]


def notes(session: Session, ticker: str | None = None) -> list[Item]:
    """Newest first. All of them, or one company's."""
    rows = session.scalars(select(Note).where(Note.ticker == ticker if ticker else true()).order_by(Note.id.desc())).all()
    named = names(session, {n.ticker for n in rows if n.ticker})
    return [Item(id=n.id, ticker=n.ticker, name=named.get(n.ticker), text=n.text, at=n.written_at) for n in rows]


# --- the wider world


def _latest_values(session: Session, source: str, series: str, since: date, now: datetime) -> dict[str, dict[date, float]]:
    """Each day's last known figure, by entity."""
    found = defaultdict(dict)
    for r in session.execute(select(Observation.entity, Observation.period_end, Observation.value).where(
            Observation.source == source, Observation.series == series, Observation.period_end >= since, Observation.first_seen_at <= now)
            .order_by(Observation.period_end, Observation.first_seen_at, Observation.id)):
        found[r.entity][r.period_end] = float(r.value)
    return found


def world(session: Session, now: datetime) -> Item:
    today = now.astimezone(NEW_YORK).date()
    return Item(risk=_risk(session, today, now), lanes=_lanes(session, today, now), economies=_economies(session, today, now))


def _risk(session: Session, today: date, now: datetime) -> Item | None:
    """Geopolitical risk as averages of 30 days, since single days jump around."""
    days = sorted(_latest_values(session, "geopolitical_risk", "risk", today - timedelta(days=3 * 366), now).get("", {}).items())
    if len(days) < 60 or today - days[-1][0] > timedelta(days=75):  # it comes once a month
        return None
    smooth = [(d, statistics.fmean(v for _, v in days[i - 29:i + 1])) for i, (d, _) in enumerate(days) if i >= 29]
    last, level = smooth[-1]
    year = [v for d, v in smooth if d > last - timedelta(days=365)]
    before = next((v for d, v in reversed(smooth) if d <= last - timedelta(days=30)), None)
    parts = _latest_values(session, "geopolitical_risk", "country_risk", today - timedelta(days=130), now)
    month = max((d for v in parts.values() for d in v), default=None)
    ranked = sorted(((v[month], c) for c, v in parts.items() if month in v), reverse=True)[:6]
    return Item(day=last, level=level, points=[(d, round(v)) for d, v in smooth], month_ago=before, high=max(year), low=min(year),
                month=month, countries=[Item(name=c, value=v) for v, c in ranked], most=ranked[0][0] if ranked else 0)


def _lanes(session: Session, today: date, now: datetime) -> list[Item]:
    """Ships a day over the last week that is known, against the same week a year before."""
    found = []
    for lane, known in _latest_values(session, "shipping_lanes", "ships", today - timedelta(days=420), now).items():
        last = max(known)
        if today - last > timedelta(days=30) or lane not in LANES:
            continue

        def week(end: date) -> float | None:
            values = [known[d] for i in range(7) if (d := end - timedelta(days=i)) in known]
            return statistics.fmean(values) if len(values) >= 5 else None

        ships, earlier = week(last), week(last - timedelta(days=364))
        found.append(Item(name=LANES[lane], day=last, ships=ships, change=ships / earlier - 1 if ships is not None and earlier else None,
                          weeks=[w for i in range(52, -1, -1) if (w := week(last - timedelta(days=7 * i))) is not None]))
    return sorted((lane for lane in found if lane.ships is not None), key=lambda lane: -abs(lane.change or 0))


def _economies(session: Session, today: date, now: datetime) -> list[Item]:
    """The latest yearly figures of each country, and what its currency did against the Canadian dollar in a year."""
    figures = {name: _latest_values(session, "world_bank", name, today - timedelta(days=4 * 366), now) for name in INDICATORS}
    rates, found = _latest_values(session, "bank_of_canada", "cad_per", today - timedelta(days=380), now), []
    for country, (code, currency) in ECONOMIES.items():
        shown = {name: Item(value=known[code][max(known[code])], year=max(known[code]).year) if known.get(code) else None for name, known in figures.items()}
        if not any(shown.values()):
            continue
        days, move = rates.get(currency) or {}, None
        if days and today - (last := max(days)) <= timedelta(days=10):
            old = next((d for i in range(8) if (d := last - timedelta(days=364 + i)) in days), None)
            move = days[last] / days[old] - 1 if old else None
        found.append(Item(name=country, currency=currency, move=move, **shown))
    return sorted(found, key=lambda c: -(c.size.value if c.size else 0))


def company_map(session: Session, now: datetime, theme_id: int | None = None, ticker: str | None = None) -> Item:
    """Companies of the live themes and every sourced tie between companies. Only one theme's, or only those near one company."""
    named, nodes, ties = {t.theme_id: t.name for t in live_themes(session, now)}, {}, {}

    def node(name: str, symbol: str | None) -> str:
        key = symbol or name.lower()
        nodes.setdefault(key, Item(name=short_name(name), kind="listed" if symbol else "other", href=f"/company/{quote(symbol)}" if symbol else None))
        return key

    def tie(a: str, b: str, kind: str, words: str) -> None:
        ties.setdefault((a, b, kind), Item(a=a, b=b, kind=kind, words=words))

    for t in [theme_id] if theme_id in named else named:
        trace = session.scalars(select(ThemeChain).where(ThemeChain.theme_id == t, ThemeChain.as_of <= now).order_by(ThemeChain.as_of.desc(), ThemeChain.id.desc()).limit(1)).first()
        links = {k.id: k for k in session.scalars(select(ChainLink).where(ChainLink.run_id == trace.run_id).order_by(ChainLink.id))} if trace else {}
        if not links:
            continue
        nodes[f"theme {t}"] = Item(name=named[t], kind="theme", href=f"/themes/{t}")
        for link in links.values():
            key, parent = node(link.company, link.ticker), links.get(link.parent_link_id)
            if parent:
                tie(key, node(parent.company, parent.ticker), "chain", link.product)
            else:
                tie(key, f"theme {t}", "theme", link.product)
    words = {"supplier": "supplies {b}", "customer": "buys from {b}", "substitute": "can replace {b}", "material": "goes into what {b} makes"}
    for r in session.scalars(select(CompanyRelation).where(CompanyRelation.first_seen_at <= now).order_by(CompanyRelation.id)):
        known = (r.ticker or r.company.lower()) in nodes or (r.other_ticker or r.other.lower()) in nodes
        if theme_id in named and not known:
            continue
        tie(node(r.other, r.other_ticker), node(r.company, r.ticker), r.relation, words[r.relation].format(b=short_name(r.company)))
    if ticker:
        near = {ticker}
        for _ in range(2):  # its neighbours, and theirs
            near |= {k for t in ties.values() if near & {t.a, t.b} for k in (t.a, t.b) if ticker in (t.a, t.b) or not k.startswith("theme ")}
        nodes, ties = {k: v for k, v in nodes.items() if k in near}, {k: t for k, t in ties.items() if t.a in near and t.b in near}
    listed = [Item(name=nodes[t.a].name, href=nodes[t.a].href, words=t.words, kind=t.kind,
                   other=nodes[t.b].name, other_href=nodes[t.b].href) for t in ties.values()]
    return Item(picture=companymap.draw(nodes, list(ties.values())) if ties else None, ties=listed, themes=named)


# --- questions


def chats(session: Session, limit: int = 20) -> list[Question]:
    """The first question of each chat, newest first."""
    return list(session.scalars(select(Question).where(Question.chat_id.is_(None)).order_by(Question.id.desc()).limit(limit)))


RECORDS = {"account": ("Practice account", "/portfolio"), "risk": ("Risk", "/portfolio"), "limits": ("Safety limits", "/portfolio"),
           "goals": ("Your goals", "/goals"), "goal_checks": ("Your goals", "/goals"), "themes": ("Themes", "/themes"),
           "forecasts": ("Forecasts", "/forecasts"), "broker": ("Interactive Brokers", "/broker"), "watchlist": ("Watchlist", "/watchlist"),
           "economy": ("The economy", "/markets"), "market_mood": ("Fear and volatility", "/"), "what_you_own": ("What you own", "/holdings"),
           "investments": ("Crypto, gold and more", "/other"), "canadian_stocks": ("Canadian stocks", "/screener?market=ca"),
           "canadian_economy": ("Canada's economy", "/markets?market=ca"), "asian_stocks": ("Asian stocks", "/markets?market=asia"),
           "emerging_stocks": ("Emerging markets", "/markets?market=emerging"), "crypto_market": ("Crypto", "/markets?market=crypto")}


def chat(session: Session, chat_id: int, active: int | None) -> list[Item] | None:
    """Every question of a chat with its answer. One that is unfinished without being worked on was cut off."""
    rows = session.scalars(select(Question).where(or_(Question.id == chat_id, Question.chat_id == chat_id)).order_by(Question.id)).all()
    if not rows or rows[0].chat_id is not None:
        return None
    return [Item(id=r.id, text=r.text, asked_at=r.asked_at, error=r.error,
                 status="stopped" if r.status == "working" and r.id != active else r.status, looked_up=len(r.run_ids),
                 left_out=r.answer["left_out"] if r.answer else 0, points=_points(session, r.answer["points"] if r.answer else []), refused=(r.answer or {}).get("refused_views", []),
                 views=[Item(**v | {"why": _points(session, v["why"]), "against": _points(session, v["against"]), "words": views.WORDS[v["call"], v["owned"]],
                                    "day": date.fromisoformat(v["day"])}) for v in (r.answer or {}).get("views", [])]) for r in rows]


def _points(session: Session, points: Iterable[dict]) -> list[Item]:
    return [Item(text=p["text"], unknown=p["unknown_numbers"], claims=sourced(session, p["claims"]),
                 records=list(dict.fromkeys(filter(None, (_record(session, n) for n in p["records"]))))) for p in points]


def past_views(session: Session, now: datetime, *, canadian: bool = False, region: str | None = None, limit: int = 30) -> list[Item]:
    """Earlier calls to buy or sell in one market, with what the price did since. Of the same call on the same price day, one counts."""
    rows = session.execute(select(Question.id, Question.chat_id, Question.answer).where(
        Question.status == "answered", Question.asked_at > now - timedelta(days=400)).order_by(Question.id.desc()).limit(300)).all()
    given = {}
    for r in rows:
        for v in r.answer.get("views", []):
            if v["call"] != "hold" and (regions.belongs(v["ticker"], region) if region else canada.is_canadian(v["ticker"]) == canadian):
                given.setdefault((v["ticker"], v["day"]), (r.chat_id or r.id, v))
    given = list(given.values())[:limit]
    if not given:
        return []
    first = min(date.fromisoformat(v["day"]) for _, v in given)
    closes = history(session, {v["ticker"] for _, v in given}, first, now)
    index = canadian_index(session, first, now) if canadian else Item(name="S&P 500", closes=history(session, [MARKET], first, now).get(MARKET, []))
    market, against = index.closes, index.name
    return [Item(chat=chat_id, ticker=v["ticker"], name=v["company"], words=views.WORDS[v["call"], v["owned"]], since=after, against=against)
            for chat_id, v in given if (after := views.since(v, closes.get(v["ticker"], []), market))]


def canadian_views(session: Session, now: datetime) -> list[Item]:
    return latest_views(session, now, canada.is_canadian)


def latest_views(session: Session, now: datetime, wanted: Callable[[str], bool], days: int = 60) -> list[Item]:
    """Claude's latest view on each wanted stock, newest first, with what the price did since."""
    latest = {}
    for r in session.scalars(select(Question).where(Question.status == "answered", Question.asked_at > now - timedelta(days=days))
                             .order_by(Question.id.desc()).limit(300)):
        for v in r.answer.get("views", []):
            if wanted(v["ticker"]):
                latest.setdefault(v["ticker"], (r, v))
    if not latest:
        return []
    closes = history(session, latest, now.date() - timedelta(days=days + 10), now)
    found = []
    for ticker, (r, v) in latest.items():
        last = closes[ticker][-1][1] if ticker in closes else None
        found.append(Item(ticker=ticker, name=v["company"], call=v["call"], words=views.WORDS[v["call"], v["owned"]], sure=v["sure"], months=v["months"],
                          why=v["why"][0]["text"], price=v["price"], day=date.fromisoformat(v["day"]), last=last,
                          since=last / v["price"] - 1 if last and v["price"] else None, chat=r.chat_id or r.id, at=r.asked_at))
    return found


def _record(session: Session, name: str) -> tuple[str, str] | None:
    """The name of a record for people, and the page that shows it."""
    if name in RECORDS:
        return RECORDS[name]
    kind, _, what = name.partition(": ")
    if kind == "company" and (match := search(session, what, limit=1)):
        return match[0].name, f"/company/{match[0].ticker}"
    if kind == "theme" and what.isdecimal() and (row := session.get(Theme, int(what))):
        return row.name, f"/themes/{row.id}"
    if kind == "forecast" and what.isdecimal() and (row := session.get(Thesis, int(what))):
        return f"Forecast for {row.ticker}", f"/forecasts/{row.id}"
    return ("News", "/news") if kind == "news" else None


def practice_link(session: Session) -> Item:
    """Whether new practice orders go to Interactive Brokers, and what the latest look at that account found."""
    last = executor.latest_check(session)
    there = session.scalar(select(func.count(Order.id)).where(Order.venue == executor.VENUE))
    return Item(on=executor.is_on(session), there=there, account=last and last.account, at=last and last.at,
                problems=[p["text"] for p in last.problems] if last else [])


def orders(session: Session, *, waiting: bool, limit: int = 20) -> list[Item]:
    rows = session.execute(select(Order, Fill).outerjoin(Fill, Fill.order_id == Order.id).where(
        Order.status == "open" if waiting else Order.status != "open")
        .order_by(func.coalesce(Fill.day, Order.day).desc(), Order.id.desc()).limit(limit)).all()
    named = names(session, [o.ticker for o, _ in rows])
    return [Item(ticker=o.ticker, name=named[o.ticker], buy=o.kind == "entry", kind=o.kind, day=f.day if f else o.day,
                 quantity=f.quantity if f else o.quantity, price=f.price if f else o.limit_price, status=o.status,
                 filled=f is not None, reason=o.reason, note=o.note, at_broker=o.venue == executor.VENUE) for o, f in rows]


def decisions(session: Session, limit: int = 12) -> list[Item]:
    """What the limits made of each proposal, newest first."""
    rows = session.execute(select(Proposal, RiskDecision).join(RiskDecision, RiskDecision.proposal_id == Proposal.id)
                           .order_by(Proposal.id.desc()).limit(limit)).all()
    named = names(session, [p.ticker for p, _ in rows])
    return [Item(ticker=p.ticker, name=named[p.ticker], action=p.action, day=p.day, approved=d.approved, reasons=d.reasons,
                 thesis_id=p.thesis_id, rationale=p.rationale) for p, d in rows]


def pause_after_loss(session: Session, settings: Settings) -> str | None:
    return day_loss(session, settings)


# --- today


def overview(session: Session, now: datetime) -> Item | None:
    """The facts of the latest daily overview, by subject."""
    run = session.scalars(select(AgentRun).where(
        AgentRun.agent == "macro_themes", AgentRun.status == "succeeded", AgentRun.as_of <= now,
        AgentRun.output.is_not(None)).order_by(AgentRun.as_of.desc(), AgentRun.id.desc()).limit(1)).first()
    if run is None or not run.output:
        return None
    areas = [(AREAS.get(a["area"], a["area"]), sourced(session, a["claims"])) for a in run.output.get("overview", [])]
    return Item(at=run.as_of, old=now - run.as_of > timedelta(days=4), areas=[Item(name=n, claims=c) for n, c in areas if c])


def calendar(session: Session, settings: Settings, now: datetime) -> list[Item]:
    return [Item(day=date.fromisoformat(e["day"]), name=e["event"], href=None) for e in coming_up(session, settings, now)]


def figures(session: Session, settings: Settings, now: datetime) -> list[Item]:
    shown = []
    for f in official_figures(session, settings, now):
        yearly, before = f.get("percent_change_on_year"), f.get("previous")
        if yearly is not None:
            value, note = f"{yearly:+.1f}%", "over a year"
        elif f["unit"] == "thousands" and before is not None:
            value, note = f"{(f['value'] - before) * 1000:+,.0f}", "jobs on the month"
        elif f["unit"] in ("percent", "percentage points"):
            value, note = f"{f['value']:.2f}%", "" if before is None or before == f["value"] else f"was {before:.2f}%"
        else:
            value, note = f"{f['value']:,.1f}", "" if before is None else f"was {before:,.1f}"
        shown.append(Item(name=f["name"], value=value, note=note, day=date.fromisoformat(f["date"])))
    return shown


# --- themes


def themes(session: Session, now: datetime) -> list[Item]:
    live = live_themes(session, now)
    first = dict(session.execute(select(Theme.id, Theme.first_seen_at).where(Theme.id.in_([t.theme_id for t in live]))).all())
    found = []
    for t in live:
        chain = last_chain(session, t.theme_id, now)
        companies = session.execute(select(ChainLink.ticker, ChainLink.company).where(
            ChainLink.run_id == chain.run_id).order_by(ChainLink.hop, ChainLink.id)).all() if chain else []
        found.append(Item(id=t.theme_id, name=t.name, summary=t.summary, stage=t.stage, direction=t.direction,
                          confidence=t.confidence, change=t.change, first=first[t.theme_id], at=t.as_of, rank=t.rank,
                          companies=list(dict.fromkeys(c.ticker or c.company for c in companies))))
    return found


def theme(session: Session, theme_id: int, now: datetime) -> Item | None:
    updates = session.scalars(select(ThemeUpdate).where(ThemeUpdate.theme_id == theme_id, ThemeUpdate.as_of <= now)
                              .order_by(ThemeUpdate.as_of.desc(), ThemeUpdate.id.desc())).all()
    if not updates:
        return None
    latest = updates[0]
    # Only what changed is worth reading: the first view, then each new stage.
    turns = [u for i, u in enumerate(updates) if i == len(updates) - 1 or u.stage != updates[i + 1].stage]
    return Item(
        **{k: getattr(latest, k) for k in ("name", "summary", "stage", "direction", "confidence", "gains", "loses",
                                           "expected_signs", "disproof", "change", "horizon_days")},
        id=theme_id, at=latest.as_of, first=session.get_one(Theme, theme_id).first_seen_at,
        live=any(t.theme_id == theme_id for t in live_themes(session, now)), turns=turns,
        claims=sourced(session, latest.claims), chain=chain(session, theme_id, now), forecasts=forecasts(session, now, theme_id=theme_id))


def chain(session: Session, theme_id: int, now: datetime) -> Item | None:
    """The latest trace of a theme to companies, as a tree."""
    trace = last_chain(session, theme_id, now)
    if trace is None:
        return None
    links = session.scalars(select(ChainLink).where(ChainLink.run_id == trace.run_id).order_by(ChainLink.id)).all()
    prices = history(session, {k.ticker for k in links if k.ticker}, now.date() - timedelta(days=45), now)
    nodes = {k.id: Item(id=k.id, company=short_name(k.company), ticker=k.ticker, product=k.product, mechanism=k.mechanism,
                        bullish=k.direction == "bullish", hop=k.hop, share=k.revenue_exposure_pct, confidence=k.confidence,
                        month=change(prices.get(k.ticker), 20), claims=sourced(session, k.claims), children=[]) for k in links}
    for k in links:
        if k.parent_link_id in nodes:
            nodes[k.parent_link_id].children.append(nodes[k.id])
    return Item(at=trace.as_of, roots=[nodes[k.id] for k in links if k.parent_link_id not in nodes], links=list(nodes.values()))


# --- forecasts


def forecasts(session: Session, now: datetime, *, theme_id: int | None = None, ticker: str | None = None,
              limit: int = 100) -> list[Item]:
    """Forecasts that were not replaced by a newer one, newest first."""
    newer = aliased(Thesis)
    query = select(Thesis).where(Thesis.created_at <= now, ~select(newer.id).where(newer.supersedes_id == Thesis.id).exists())
    if theme_id is not None:
        query = query.where(Thesis.theme_id == theme_id)
    if ticker is not None:
        query = query.where(Thesis.ticker == ticker)
    return _forecasts(session, session.scalars(query.order_by(Thesis.created_at.desc(), Thesis.id.desc()).limit(limit)).all(), now)


def forecast(session: Session, thesis_id: int, settings: Settings, now: datetime) -> Item | None:
    row = session.get(Thesis, thesis_id)
    if row is None:
        return None
    shown, = _forecasts(session, [row], now)
    path, link = [], session.get(ChainLink, row.link_id) if row.link_id else None
    while link:
        path.insert(0, Item(company=short_name(link.company), ticker=link.ticker, product=link.product, mechanism=link.mechanism))
        link = session.get(ChainLink, link.parent_link_id) if link.parent_link_id else None
    shown.path, shown.claims = path, sourced(session, row.claims)
    shown.ends = horizon_end(settings, row.created_at, row.horizon_days)
    shown.review_claims = sourced(session, shown.review.claims) if shown.review else []
    shown.theme = session.get_one(Theme, row.theme_id).name
    shown.newer = session.scalar(select(Thesis.id).where(Thesis.supersedes_id == thesis_id))
    return shown


def _forecasts(session: Session, rows: Sequence[Thesis], now: datetime) -> list[Item]:
    if not rows:
        return []
    named = names(session, [t.ticker for t in rows])
    latest = select(func.max(Verdict.id)).where(Verdict.thesis_id.in_([t.id for t in rows])).group_by(Verdict.thesis_id)
    reviews = {v.thesis_id: v for v in session.scalars(select(Verdict).where(Verdict.id.in_(latest)))}
    prices = history(session, {x for t in rows for x in (t.ticker, t.benchmark)},
                     min(t.created_at for t in rows).date() - timedelta(days=10), now)
    shown = []
    for t in rows:
        lead, days = _lead(prices.get(t.ticker), prices.get(t.benchmark), t.created_at, t.horizon_days)
        shown.append(Item(
            **{k: getattr(t, k) for k in ("id", "ticker", "theme_id", "stance", "trade_type", "probability", "benchmark",
                                          "horizon_days", "summary", "catalysts", "counterargument", "invalidation", "crowding_risk")},
            name=named[t.ticker], at=t.created_at, review=reviews.get(t.id), lead=lead, days=days,
            versus=VERSUS.get(t.benchmark, t.benchmark),
            right=None if lead is None or t.stance == "no_view" else (lead > 0) == (t.stance == "bullish")))
    return shown


def _lead(own, other, made: datetime, horizon: int) -> tuple[float | None, int]:
    """How far the stock is ahead of its benchmark since the last close before the forecast, up to the end of
    its horizon, and how many trading days that covers."""
    day = made.astimezone(NEW_YORK).date()
    market = dict(other or [])
    shared = [(d, c, market[d]) for d, c in own or [] if d in market]
    before = [row for row in shared if d_before(row[0], day, made)]
    after = [row for row in shared if not d_before(row[0], day, made)][:horizon]
    if not before or not after:
        return None, 0
    start, end = before[-1], after[-1]
    return end[1] / start[1] - end[2] / start[2], len(after)


def d_before(price_day: date, day: date, made: datetime) -> bool:
    """Whether that day's close was already known when the forecast was made."""
    return price_day < day or (price_day == day and made.astimezone(NEW_YORK).hour >= 16)


# --- markets


def latest_day(session: Session, now: datetime) -> date | None:
    """SPY's prices arrive last, so its latest day is the latest full one."""
    start = session.scalar(select(func.max(Bar.start)).where(
        Bar.symbol == MARKET, Bar.timeframe == "1Day", Bar.first_seen_at <= now))
    return start and start.astimezone(NEW_YORK).date()


def funds(session: Session, wanted: dict[str, str], now: datetime) -> list[Item]:
    prices = history(session, wanted, now.date() - timedelta(days=100), now)
    return [Item(ticker=t, name=name, price=prices[t][-1][1], day=change(prices[t], 1), month=change(prices[t], 20),
                 values=[c for _, c in prices[t]][-60:]) for t, name in wanted.items() if t in prices]


def market_fear(session: Session, now: datetime) -> Item | None:
    """How nervous the market is, from the VIX, the S&P 500, the high-yield spread and the industries' funds."""
    known: dict[str, dict[date, float]] = defaultdict(dict)
    for series, day, value in session.execute(select(Observation.series, Observation.period_end, Observation.value).where(
            Observation.source == "fred", Observation.series.in_(("VIXCLS", "SP500", "BAMLH0A0HYM2")), Observation.first_seen_at <= now,
            Observation.period_end > now.date() - timedelta(days=600)).order_by(Observation.period_end, Observation.version)):
        known[series][day] = float(value)  # the last revision wins
    funds = history(session, SECTORS, now.date() - timedelta(days=110), now)
    return fear.reading(now.astimezone(NEW_YORK).date(), *(list(known[s].items()) for s in ("VIXCLS", "SP500", "BAMLH0A0HYM2")),
                        list(funds.values()))


def canadian_fear(session: Session, now: datetime) -> Item | None:
    """How nervous Toronto is, from the index and the stocks themselves. There is no Canadian VIX that we may use."""
    today = now.astimezone(NEW_YORK).date()
    stocks = history(session, [t for t, x in canada.listings().items() if not x.fund], today - timedelta(days=110), now)
    # Whichever of the two funds has the longer past, since Toronto's own may only have been collected for a while.
    since = today - timedelta(days=800)
    market = max(canadian_index(session, since, now).closes, history(session, [canada.INDEX_FUND], since, now).get(canada.INDEX_FUND, []), key=len)
    return fear.from_prices(today, market, list(stocks.values()), "Canadian stocks")


def movers(session: Session, now: datetime, count: int = 8) -> tuple[list[Item], list[Item]]:
    """The largest rises and falls of the latest day among stocks that trade enough to matter."""
    days = session.scalars(select(Bar.start).where(
        Bar.symbol == MARKET, Bar.timeframe == "1Day", Bar.first_seen_at <= now).order_by(Bar.start.desc()).limit(2)).all()
    if len(days) < 2:
        return [], []
    last, before = aliased(Bar), aliased(Bar)
    split = select(Observation.id).where(Observation.series == "split", Observation.entity == last.symbol,
                                         Observation.period_end == days[0].astimezone(NEW_YORK).date())
    moved = (last.close / before.close - 1).label("moved")
    query = select(last.symbol, Asset.name, last.close, moved).join(before, (before.symbol == last.symbol) & (
        before.timeframe == last.timeframe) & (before.feed == last.feed)).join(Asset, Asset.symbol == last.symbol).where(
        last.timeframe == "1Day", last.start == days[0], before.start == days[1], before.close >= MOVER_PRICE,
        last.close * last.volume >= MOVER_VALUE, Asset.kind.in_(STOCKS), ~split.exists())
    up, down = (session.execute(query.order_by(order).limit(count)).all() for order in (moved.desc(), moved))
    return ([Item(ticker=r.symbol, name=short_name(r.name or r.symbol), price=r.close, day=r.moved) for r in up if r.moved > 0],
            [Item(ticker=r.symbol, name=short_name(r.name or r.symbol), price=r.close, day=r.moved) for r in down if r.moved < 0])


def search(session: Session, words: str, limit: int = 8, *, canadian: bool | None = None, first: str = "us") -> list[Item]:
    """Listings by ticker or name. `canadian` leaves out one market, and `first` says whose matches come first."""
    ours, theirs = [] if canadian is False else _search_canada(words), [] if canadian else _search_us(session, words, limit)
    typed = words.strip().upper()
    if first == "us" and ours and ours[0].ticker == typed:
        first = "ca"
    before, after = (ours, theirs) if first == "ca" else (theirs, ours)
    return [*before[:max(1, limit - min(len(after), 3))], *after][:limit]


def _plain(words: str) -> str:
    return unicodedata.normalize("NFKD", words).encode("ascii", "ignore").decode().upper().strip()


def _search_canada(words: str) -> list[Item]:
    typed = _plain(words)
    if not typed:
        return []
    symbol = re.sub(r"[. /]", "-", typed.removesuffix(canada.SUFFIX))
    found = []
    for i, x in enumerate(canada.listings().values()):
        code, name = x.symbol.removesuffix(canada.SUFFIX), _plain(x.name)
        exact = code == symbol
        if exact or code.startswith(symbol) or name.startswith(typed) or f" {typed}" in name:
            found.append(((not exact, not name.startswith(typed), i), Item(ticker=x.symbol, name=x.name)))
    return [x for _, x in sorted(found, key=lambda f: f[0])]


def _search_us(session: Session, words: str, limit: int) -> list[Item]:
    words = words.strip()
    if not words:
        return []
    exact, start = words.upper(), words.replace("\\", "").replace("%", "").replace("_", "")
    rows = session.execute(select(Asset.symbol, Asset.name).where(or_(
        Asset.symbol.ilike(f"{start}%"), Asset.name.ilike(f"{start}%"), Asset.name.ilike(f"% {start}%")))
        .order_by((Asset.symbol == exact).desc(), Asset.kind.in_(STOCKS).desc(), Asset.name.ilike(f"{start}%").desc(),
                  func.length(Asset.symbol), Asset.symbol).limit(limit)).all() if start else []
    return [Item(ticker=r.symbol, name=short_name(r.name or r.symbol)) for r in rows]


RANGES = {"1m": ("1 month", 31), "3m": ("3 months", 92), "1y": ("1 year", 366), "all": ("All", 10_000)}


def company(session: Session, ticker: str, period: str, now: datetime) -> Item | None:
    asset, listing = session.scalar(select(Asset).where(Asset.symbol == ticker)), canada.find(ticker)
    days = price_days(session, ticker, now)
    rows = [(d.day, d.close) for d in days]
    if asset is None and listing is None and not rows:
        return None
    # The research and the news know a Canadian company by its US ticker.
    us, other = (listing.us or ticker, listing.us) if listing else (ticker, (x := canada.of_us(ticker)) and x.symbol)
    short = {r.name: r for r in crowding(session, ticker, now)}
    since = now.date() - timedelta(days=RANGES[period][1])
    value = market_values(session, {ticker: rows[-1][1]}, now).get(ticker) if rows else None
    last = session.scalars(select(Bar).where(Bar.symbol == ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now)
                           .order_by(Bar.start.desc()).limit(1)).first()
    year = [c for d, c in rows if d >= now.date() - timedelta(days=365)]
    links = session.execute(select(ChainLink, Theme).join(Theme, Theme.id == ChainLink.theme_id).where(
        ChainLink.ticker == us).order_by(ChainLink.id.desc())).all()
    seen, reasons = set(), []
    for link, about in links:  # the newest trace of each theme
        if about.id not in seen:
            seen.add(about.id)
            reasons.append(Item(theme_id=about.id, theme=about.name, product=link.product, mechanism=link.mechanism,
                                bullish=link.direction == "bullish", hop=link.hop))
    ties = session.scalars(select(CompanyRelation).where(or_(
        CompanyRelation.ticker == us, CompanyRelation.other_ticker == us))
        .order_by(CompanyRelation.id.desc()).limit(40)).all()
    return Item(
        ticker=ticker, name=names(session, [ticker])[ticker], fund=is_fund(asset, listing), us=us, other=other, estimated=last is not None and last.feed == ESTIMATED,
        reports_in=(told := reported(session, ticker, value, now)).currency,
        price=rows[-1][1] if rows else None, day=rows[-1][0] if rows else None, moves=[
            ("1 day", change(rows, 1)), ("1 week", change(rows, 5)), ("1 month", change(rows, 20))],
        days=days, since=since, traded=last and last.volume, low=min(year) if year else None, high=max(year) if year else None,
        value=value, ratios=told.ratios,
        alerts=alerts(session, now, [ticker]), notes=notes(session, ticker), watched=ticker in watched(session), short=short["short_pct_of_shares"].value,
        short_day=short["short_pct_of_shares"].detail.get("settled"), reasons=reasons,
        forecasts=forecasts(session, now, ticker=us, limit=10), news=news(session, now, ticker=ticker, limit=12),
        ties=_ties(ties, us))


def known(session: Session, ticker: str) -> bool:
    return canada.find(ticker) is not None or session.scalar(select(Asset.id).where(Asset.symbol == ticker)) is not None


def is_fund(asset: Asset | None, listing: canada.Listing | None) -> bool:
    return listing.fund if listing else asset is not None and asset.kind == "ETF"


def price_days(session: Session, ticker: str, now: datetime) -> list[Day]:
    """Every stored day of one stock, restated for splits that have happened."""
    days = [Day(start.astimezone(NEW_YORK).date(), *prices) for start, *prices in session.execute(select(
        Bar.start, Bar.open, Bar.high, Bar.low, Bar.close, Bar.volume).where(
        Bar.symbol == ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now).order_by(Bar.start))]
    for day, ratio in _splits(session, [ticker], now).get(ticker, []):
        if days and days[-1].day >= day:
            days = [Day(d.day, d.open / ratio, d.high / ratio, d.low / ratio, d.close / ratio, d.volume * ratio) if d.day < day else d
                    for d in days]
    return days


def _splits(session: Session, symbols: Iterable[str] | None, now: datetime) -> dict[str, list[tuple[date, float]]]:
    query = select(Observation.entity, Observation.period_end, Observation.value).where(
        Observation.series == "split", Observation.period_end <= now.astimezone(NEW_YORK).date())
    found = defaultdict(list)
    for symbol, day, ratio in session.execute(query if symbols is None else query.where(Observation.entity.in_(symbols))):
        found[symbol].append((day, float(ratio)))
    return found


def market_values(session: Session, prices: dict[str, float], now: datetime) -> dict[str, float]:
    """What each whole company costs: its price times its shares, restated for splits since they were counted."""
    wanted = {*prices, *(x.us for t in prices if (x := canada.find(t)) and x.us)} if len(prices) < 100 else None
    counts, splits = share_counts(session, now, wanted), _splits(session, wanted, now)
    for t in prices:  # the same share in both countries, and the newer count of it
        if (x := canada.find(t)) and x.us in counts and (t not in counts or counts[x.us][1] > counts[t][1]):
            counts[t] = counts[x.us]
    return {t: price * counts[t][0] * math.prod(ratio for day, ratio in splits.get(t, []) if day > counts[t][1])
            for t, price in prices.items() if t in counts}


# --- accounts, screener and watchlist


def company_facts(session: Session, ticker: str, now: datetime) -> dict[str, dict[tuple[date, date], float]]:
    """What a company reported in dollars, by name and period. The last filing wins."""
    return _facts(session, now, {c for _, c, _ in financials.ROWS if isinstance(c, str) and c != "free"} | {*financials.SALES, *financials.PROFIT}, [ticker]).get(ticker, {})


def _facts(session: Session, now: datetime, concepts: Iterable[str], tickers: Iterable[str] | None = None, since: date | None = None):
    query = select(Observation.entity, Observation.series, Observation.period_start, Observation.period_end, Observation.value).where(
        Observation.series.in_([f"{c}:USD" for c in concepts]), Observation.first_seen_at <= now)
    if tickers is not None:
        query = query.where(Observation.entity.in_(tickers))
    if since is not None:
        query = query.where(Observation.period_end >= since)
    found: dict[str, dict] = {}
    for ticker, series, start, end, value in session.execute(query.order_by(Observation.first_seen_at, Observation.id)):
        found.setdefault(ticker, {}).setdefault(series.removesuffix(":USD"), {})[start, end] = float(value)
    return found


def canadian_facts(session: Session, now: datetime, tickers: Iterable[str] | None = None) -> dict[str, tuple[str, dict]]:
    """What each Canadian company reported, with the currency of its newest accounts."""
    query = select(Observation.entity, Observation.series, Observation.period_start, Observation.period_end, Observation.value).where(
        Observation.source == "canadian_accounts", Observation.first_seen_at <= now, ~Observation.series.endswith(":shares"))
    if tickers is not None:
        query = query.where(Observation.entity.in_(tickers))
    found: dict[str, dict[str, dict]] = {}
    for ticker, series, start, end, value in session.execute(query.order_by(Observation.first_seen_at, Observation.id)):
        name, currency = series.split(":")
        found.setdefault(ticker, {}).setdefault(currency, {}).setdefault(name, {})[start, end] = float(value)
    return {t: max(by.items(), key=lambda kv: (max(end for values in kv[1].values() for _, end in values), len(kv[1]))) for t, by in found.items()}


def reported(session: Session, ticker: str, value: float | None, now: datetime) -> Item:
    """A company's figures, their currency and its ratios. `value` is in the currency of the listing."""
    if not canada.is_canadian(ticker):
        facts = company_facts(session, ticker, now)
        return Item(facts=facts, currency="USD", ratios=financials.ratios(facts, value, now.date()))
    currency, facts = canadian_facts(session, now, [ticker]).get(ticker, ("CAD", {}))
    rate = own.exchange_rate(exchange_rates(session, now)[0], "CAD", currency)
    return Item(facts=facts, currency=currency, ratios=financials.ratios(facts, value * rate if value and rate else None, now.date()))


def accounts(session: Session, ticker: str, now: datetime, *, yearly: bool) -> Item | None:
    """A company's accounts for its own page."""
    asset, listing = session.scalar(select(Asset).where(Asset.symbol == ticker)), canada.find(ticker)
    if asset is None and listing is None:
        return None
    prices = history(session, [ticker], now.date() - timedelta(days=30), now).get(ticker)
    value = market_values(session, {ticker: prices[-1][1]}, now).get(ticker) if prices else None
    told = reported(session, ticker, value, now)
    ends, lines = financials.statement(told.facts, yearly=yearly)
    by_name = dict(lines)
    return Item(ticker=ticker, name=names(session, [ticker])[ticker], fund=is_fund(asset, listing), ends=ends, lines=lines, value=value, reports_in=told.currency,
                in_us=listing is None or listing.us is not None, price_day=prices[-1][0] if prices else None, ratios=told.ratios,
                bars=[(name, by_name[name]) for name in ("Sales", "Net profit", "Free cash") if name in by_name],
                watched=ticker in watched(session))


def _filings(session: Session, ticker: str, kind: str, now: datetime) -> list[Item]:
    return [Item(filed_at=r.filed_at, data=r.data, url=f"https://www.sec.gov/Archives/edgar/data/{r.cik}/{r.accession}-index.html")
            for r in session.scalars(select(CompanyEvent).where(CompanyEvent.ticker == ticker, CompanyEvent.kind == kind, CompanyEvent.first_seen_at <= now)
                                     .order_by(CompanyEvent.filed_at.desc(), CompanyEvent.id.desc()))]


def _dividends(session: Session, tickers: Iterable[str], now: datetime) -> dict[str, list[Item]]:
    """Newest first, per ticker, in today's shares."""
    tickers, found = set(tickers), defaultdict(list)
    here = {x.us: t for t in tickers if (x := canada.find(t)) and x.us}
    wanted = {t for t in tickers if not canada.is_canadian(t)}
    splits, rates = _splits(session, wanted | here.keys(), now), exchange_rates(session, now)[0] if here else {}
    for d in session.scalars(select(Dividend).where(Dividend.ticker.in_(wanted | here.keys()), Dividend.first_seen_at <= now).order_by(Dividend.ex_day.desc())):
        ratio = math.prod(r for day, r in splits.get(d.ticker, ()) if day > d.ex_day)
        row = dict(ex_day=d.ex_day, pay_day=d.pay_day, a_year=d.a_year)
        if d.ticker in wanted:
            found[d.ticker].append(Item(**row, amount=float(d.amount) / ratio, currency=d.currency))
        if d.ticker in here and (rate := own.exchange_rate(rates, d.currency, "CAD")):  # at today's rate
            found[here[d.ticker]].append(Item(**row, amount=float(d.amount) / ratio * rate, currency="CAD"))
    return found


def company_events(session: Session, ticker: str, now: datetime) -> Item:
    today, filer = now.astimezone(NEW_YORK).date(), (x.us or ticker) if (x := canada.find(ticker)) else ticker
    past = events.reports([f.filed_at for f in _filings(session, filer, "results", now)])
    closes = history(session, [ticker], today - timedelta(days=800), now).get(ticker, [])
    for p in past:
        p.move = events.reaction(p, closes)
    return Item(results=past[:8], next=events.next_report(past, today), dividends=events.dividends(
        _dividends(session, [ticker], now).get(ticker, []), closes[-1][1] if closes else None, today, canada.currency(ticker)),
        insiders=events.insiders(_filings(session, filer, "insider", now), now), owners=events.owners(_filings(session, filer, "owner", now)),
        collected=session.scalar(select(CompanyEvent.id).where(CompanyEvent.ticker == filer).limit(1)) is not None)


def takeovers(session: Session, now: datetime) -> list[Item]:
    """Deals with a filing in the past 45 days, with the prices of the listed companies."""
    rows = [Item(accession=f.accession, form=f.form, filed_at=f.filed_at, parties=f.parties) for f in session.scalars(select(DealFiling).where(
        DealFiling.first_seen_at <= now, DealFiling.filed_at > now - timedelta(days=400)))]
    found = [d for d in deals.group(rows) if deals.recent(d, now)]
    today, listed = now.astimezone(NEW_YORK).date(), {c.ticker for d in found for c in d.companies if c.ticker}
    closes = history(session, listed, today - timedelta(days=45), now)
    for c in (c for d in found for c in d.companies):
        days = closes.get(c.ticker)
        c.price = days[-1][1] if days and today - days[-1][0] <= timedelta(days=7) else None
        c.month = alternatives.since(days, 30) if c.price else None
    return found


def other_investments(session: Session, now: datetime) -> Item:
    today = now.astimezone(NEW_YORK).date()
    funds = history(session, [*alternatives.FUNDS, "SPY"], today - timedelta(days=380), now)
    stocks, coins = funds.get("SPY", []), _latest_values(session, "massive_crypto", "crypto_close", today - timedelta(days=380), now)
    groups = {"Crypto": [alternatives.measure(c, title, sorted(coins.get(c, {}).items()), stocks, today, 365) for c, title in COINS.items()]}
    for symbol, (title, kind) in alternatives.FUNDS.items():
        groups.setdefault(kind, []).append(alternatives.measure(symbol, title, funds.get(symbol, []), stocks, today, 252))
    return Item(groups={kind: shown for kind, rows in groups.items() if (shown := [r for r in rows if r])}, stocks=alternatives.measure("SPY", "US stocks", stocks, stocks, today, 252))


def option_market(session: Session, ticker: str, now: datetime) -> Item:
    """What an option's worth depends on: the last price, past swings, interest and dividends."""
    today = now.astimezone(NEW_YORK).date()
    closes = history(session, [ticker], today - timedelta(days=120), now).get(ticker, [])
    if not closes or today - closes[-1][0] > timedelta(days=7):
        return Item(missing="There is no price from the past week to work with.")
    past = own_options.swings([c for _, c in closes])
    if not past:
        return Item(missing="This needs at least 41 days of prices that move.")
    rate = session.execute(select(Observation.value, Observation.period_end).where(
        Observation.source == "fred", Observation.series == "DGS2", Observation.first_seen_at <= now, Observation.period_end > today - timedelta(days=30))
        .order_by(Observation.period_end.desc(), Observation.version.desc()).limit(1)).first()
    paid = events.dividends(_dividends(session, [ticker], now).get(ticker, []), closes[-1][1], today)
    return Item(missing=None, price=closes[-1][1], day=closes[-1][0], swings=past, rate=float(rate.value) / 100 if rate else 0.0, rate_known=rate is not None,
                dividend=paid.of_price or 0.0 if paid else 0.0)


def coming_events(session: Session, tickers: Iterable[str], now: datetime, days: int = 14) -> list[Item]:
    """Expected results and ex-dividend days of the owner's companies, soonest first."""
    today, found, tickers = now.astimezone(NEW_YORK).date(), [], set(tickers)
    until, named, filed = today + timedelta(days=days), names(session, tickers), defaultdict(list)
    here = {x.us: t for t in tickers if (x := canada.find(t)) and x.us}
    for ticker, at in session.execute(select(CompanyEvent.ticker, CompanyEvent.filed_at).where(
            CompanyEvent.ticker.in_(tickers | here.keys()), CompanyEvent.kind == "results", CompanyEvent.first_seen_at <= now)):
        for t in {ticker} & tickers | {here.get(ticker)} - {None}:
            filed[t].append(at)
    for ticker, times in filed.items():
        due = events.next_report(events.reports(times), today)
        if due and due.day <= until:
            found.append(Item(day=due.day, name=f"{named[ticker]} results, our estimate", href=f"/company/{ticker}/events"))
    for ticker, rows in _dividends(session, tickers, now).items():
        found += [Item(day=d.ex_day, name=f"{named[ticker]} starts trading without its next dividend", href=f"/company/{ticker}/events")
                  for d in rows if today < d.ex_day <= until]
    return sorted(found, key=lambda e: e.day)


def alerts(session: Session, now: datetime, tickers: Iterable[str] | None = None) -> list[Item]:
    """Price alerts, reached ones first."""
    query = select(PriceAlert).order_by(PriceAlert.id.desc())
    rows = session.scalars(query if tickers is None else query.where(PriceAlert.ticker.in_(tickers))).all()
    hits, named, today = reached(session, rows, now), names(session, [r.ticker for r in rows]), now.astimezone(NEW_YORK).date()
    shown = [Item(id=r.id, ticker=r.ticker, name=named[r.ticker], rises=r.rises, hit=hits.get(r.id), set_at=r.set_at,
                  price=restated(session, r, hits[r.id].day if r.id in hits else today)) for r in rows]
    return sorted(shown, key=lambda a: a.hit is None)


def watchlist(session: Session, now: datetime, *, canadian: bool | None = None, region: str | None = None) -> list[Item]:
    """The listings that the owner follows, in all markets or in one."""
    tickers = [t for t in watched(session) if (regions.belongs(t, region) if region else canadian in (None, canada.is_canadian(t)))]
    waiting, flags = defaultdict(list), flagged(session)
    for a in alerts(session, now, tickers):
        waiting[a.ticker].append(a)
    views = {t: next(iter(forecasts(session, now, ticker=x.us or t if (x := canada.find(t)) else t, limit=1)), None) for t in tickers}
    shown = quotes(session, tickers, now, own_names=True)
    return [Item(**vars(shown[t]), ticker=t, alerts=waiting[t], forecast=views[t], flagged=t in flags) for t in tickers]


def watched_codes(session: Session) -> set[str]:
    return set(session.scalars(select(Watched.ticker)))


def watches(session: Session, code: str) -> bool:
    return code in watched_codes(session)


def flagged(session: Session) -> set[str]:
    return set(session.scalars(select(Watched.ticker).where(Watched.flagged)))


def watched_others(session: Session, now: datetime, market: str | None = None) -> list[Item]:
    """The currencies, coins, rates and indexes that the owner follows: all of them, or those that go with one of the app's markets."""
    codes = [c for c in session.scalars(select(Watched.ticker).where(Watched.ticker.contains(":")).order_by(Watched.added_at, Watched.id))
             if (x := instruments.OTHERS.get(c)) and (market in (None, "us") or (market == "ca" and "CAD" in x.symbol) or (market == "crypto" and x.group == "crypto"))]
    shown, flags = quotes(session, codes, now), flagged(session)
    return [Item(**vars(shown[c]), ticker=c, alerts=[], forecast=None, flagged=c in flags) for c in codes]


def last_close(session: Session, ticker: str, now: datetime) -> float | None:
    rows = history(session, [ticker], now.date() - timedelta(days=30), now).get(ticker)
    return rows[-1][1] if rows else None


def market_stamp(session: Session, now: datetime) -> tuple:
    """Changes when the screener's figures could have."""
    return latest_day(session, now), session.scalar(select(func.max(Observation.id))), session.scalar(select(func.max(Asset.id)))


def all_stocks(session: Session, now: datetime) -> list[Item]:
    """Every stock that traded on the latest day, with what the screener compares."""
    calendar = [d for d in session.scalars(select(Bar.start).where(
        Bar.symbol == MARKET, Bar.timeframe == "1Day", Bar.first_seen_at <= now).order_by(Bar.start.desc()).limit(253))]
    if not calendar:
        return []
    marks = {name: calendar[back] for name, back in (("day", 1), ("month", 20), ("quarter", 63), ("year", 252)) if back < len(calendar)}
    assets = dict(session.execute(select(Asset.symbol, Asset.name).where(Asset.kind.in_(STOCKS))).all())
    closes: dict[datetime, dict[str, float]] = defaultdict(dict)
    for symbol, start, close in session.execute(select(Bar.symbol, Bar.start, Bar.close).where(
            Bar.timeframe == "1Day", Bar.start.in_([calendar[0], *marks.values()]), Bar.first_seen_at <= now)):
        closes[start][symbol] = close
    traded = dict(session.execute(select(Bar.symbol, func.sum(Bar.close * Bar.volume)).where(
        Bar.timeframe == "1Day", Bar.start >= calendar[:20][-1], Bar.first_seen_at <= now).group_by(Bar.symbol)).all())
    prices = {t: c for t, c in closes[calendar[0]].items() if t in assets}
    values, splits, today = market_values(session, prices, now), _splits(session, None, now), now.date()
    facts = _facts(session, now, (*financials.SALES, *financials.PROFIT, "StockholdersEquity"), since=today - timedelta(days=1300))

    def moved(ticker: str, mark: str) -> float | None:
        before = closes[marks[mark]].get(ticker) if mark in marks else None
        if not before:
            return None
        start, end = (d.astimezone(NEW_YORK).date() for d in (marks[mark], calendar[0]))
        return prices[ticker] * math.prod(r for d, r in splits.get(ticker, []) if start < d <= end) / before - 1

    return [Item(ticker=t, name=short_name(assets[t] or t), price=price, value=values.get(t), traded=(traded.get(t) or 0) / min(20, len(calendar)),
                 **{mark: moved(t, mark) for mark in ("day", "month", "quarter", "year")},
                 **{k: getattr(r, k) for k in ("sales", "profit", "growth", "margin", "price_to_profit")})
            for t, price in prices.items() for r in [financials.ratios(facts.get(t, {}), values.get(t), today)]]


# --- Canada


def canadian_index(session: Session, since: date, now: datetime) -> Item:
    """What Canadian stocks did in Canadian dollars: Toronto's own index fund, or else the fund of Canadian stocks in the US."""
    own_fund = history(session, [canada.INDEX_FUND], since, now).get(canada.INDEX_FUND, [])
    if own_fund and now.date() - own_fund[-1][0] <= timedelta(days=7) and own_fund[0][0] - since <= timedelta(days=7):
        return Item(name="S&P/TSX 60", ticker=canada.INDEX_FUND, closes=own_fund)
    rates = _latest_values(session, "bank_of_canada", "cad_per", since, now).get("USD", {})
    closes = history(session, [canada.US_INDEX_FUND], since, now).get(canada.US_INDEX_FUND, [])
    return Item(name="Canadian stocks", ticker=canada.US_INDEX_FUND, closes=[(d, c * rates[d]) for d, c in closes if d in rates])


def canadian_index_now(session: Session, now: datetime) -> Item | None:
    """The index for a tile: its last value, its moves and a small line."""
    index = canadian_index(session, now.date() - timedelta(days=380), now)
    if not (rows := index.closes) or now.date() - rows[-1][0] > timedelta(days=14):
        return None
    return Item(name=index.name, ticker=index.ticker, on=rows[-1][0], day=change(rows, 1), month=change(rows, 20), year=change(rows, 250), values=[v for _, v in rows[-60:]])


def canadian_links(session: Session, now: datetime) -> list[Item]:
    """Companies of the live themes that are also listed in Toronto."""
    found = {}
    for t in themes(session, now):
        for k in (c.links if (c := chain(session, t.id, now)) else []):
            if k.ticker and (listing := canada.of_us(k.ticker)):
                found.setdefault(listing.symbol, Item(ticker=listing.symbol, name=listing.name, theme_id=t.id, theme=t.name, mechanism=k.mechanism, bullish=k.bullish))
    return list(found.values())


def canadian_stamp(session: Session, now: datetime) -> tuple:
    """Changes when a figure of `canadian_stocks` could have."""
    return now.astimezone(NEW_YORK).date(), session.scalar(select(func.max(Observation.id))), session.scalar(select(func.max(Bar.id)))


def canadian_stocks(session: Session, now: datetime) -> list[Item]:
    """Every Canadian stock and fund with a price, with what the screener compares. A price older than two weeks is left out."""
    everything, today = canada.listings(), now.astimezone(NEW_YORK).date()
    closes = history(session, everything, today - timedelta(days=380), now)
    closes = {t: rows for t, rows in closes.items() if today - rows[-1][0] <= timedelta(days=14)}
    last = {t: rows[-1][1] for t, rows in closes.items()}
    traded, estimated = defaultdict(list), set()
    for symbol, amount, feed in session.execute(select(Bar.symbol, Bar.close * Bar.volume, Bar.feed).where(
            Bar.symbol.in_(closes), Bar.timeframe == "1Day", Bar.first_seen_at <= now, Bar.start > now - timedelta(days=30))):
        traded[symbol].append(amount)
        if feed == ESTIMATED:
            estimated.add(symbol)
    values, facts, rates = market_values(session, last, now), canadian_facts(session, now), exchange_rates(session, now)[0]
    found = []
    for t, rows in closes.items():
        x, (currency, reported_) = everything[t], facts.get(t, ("CAD", {}))
        rate, value = own.exchange_rate(rates, "CAD", currency), values.get(t)
        r = financials.ratios(reported_, value * rate if value and rate else None, today)
        found.append(Item(
            ticker=t, name=x.name, us=x.us, industry=x.industry, fund=x.fund, price=last[t], on=rows[-1][0], value=value, estimated=t in estimated,
            traded=statistics.fmean(traded[t]) if traded[t] else None, day=change(rows, 1), week=change(rows, 5), month=change(rows, 20), quarter=change(rows, 63),
            year=change(rows, 250), **{k: getattr(r, k) for k in ("sales", "profit", "growth", "margin", "price_to_profit")}))
    return found


def canadian_day(stocks: Sequence[Item]) -> date | None:
    """The day that most prices are from. Toronto has holidays of its own."""
    return Counter(x.on for x in stocks).most_common(1)[0][0] if stocks else None


def canadian_movers(stocks: Sequence[Item], count: int = 8) -> tuple[list[Item], list[Item]]:
    on = canadian_day(stocks)
    known = [x for x in stocks if x.on == on and x.day and not x.fund and x.price >= 2 and (x.traded or 0) >= 1_000_000]
    return sorted((x for x in known if x.day > 0), key=lambda x: -x.day)[:count], sorted((x for x in known if x.day < 0), key=lambda x: x.day)[:count]


def canadian_industries(stocks: Sequence[Item]) -> list[Item]:
    """How the middle stock of each industry did. Three stocks are the least that say something."""
    found = []
    for key in INDUSTRIES:
        some = [x for x in stocks if x.industry == key and x.month is not None and x.day is not None]
        if len(some) >= 3:
            found.append(Item(key=key, name=SECTORS[INDUSTRIES[key]], count=len(some), day=statistics.median(x.day for x in some), week=statistics.median(w) if len(w := [x.week for x in some if x.week is not None]) >= 3 else None, month=statistics.median(x.month for x in some)))
    return sorted(found, key=lambda i: -i.month)


def canadian_economy(session: Session, now: datetime) -> list[Item]:
    """Rates and prices from the Bank of Canada, and what a US dollar costs."""
    today = now.astimezone(NEW_YORK).date()
    figures = {name: sorted(_latest_values(session, "canadian_economy", name, today - timedelta(days=430), now).get("", {}).items())
               for name in ("policy_rate", "prime_rate", "mortgage_5_years", "consumer_prices", "core_inflation", "commodities")}
    dollar = sorted(_latest_values(session, "bank_of_canada", "cad_per", today - timedelta(days=60), now).get("USD", {}).items())
    found = []

    def show(name: str, rows: list, value: str, note: str, oldest: int = 21) -> None:
        if today - rows[-1][0] <= timedelta(days=oldest):  # an old figure is left out
            found.append(Item(name=name, value=value, note=note, day=rows[-1][0]))

    for key, name in (("policy_rate", "Bank of Canada's interest rate"), ("prime_rate", "Banks' prime rate"), ("mortgage_5_years", "Mortgage for 5 years")):
        if rows := figures[key]:
            before = next(((d, v) for d, v in reversed(rows) if v != rows[-1][1]), None)
            since = next((d for d, _ in rows if before and d > before[0]), None)
            show(name, rows, f"{rows[-1][1]:.2f}%", f"was {before[1]:.2f}% until {since:%B %Y}" if before else "unchanged for a year")
    if rows := figures["consumer_prices"]:
        year_ago = dict(rows).get(rows[-1][0].replace(year=rows[-1][0].year - 1))
        if year_ago:
            show("Consumer prices", rows, f"{100 * (rows[-1][1] / year_ago - 1):+.1f}%", "over a year", 75)
    if rows := figures["core_inflation"]:
        show("Underlying inflation", rows, f"{rows[-1][1]:+.1f}%", "over a year, the middle of all price changes", 75)
    if rows := figures["commodities"]:
        move = change(rows, 4)
        show("Canada's commodities", rows, "–" if move is None else f"{100 * move:+.1f}%", "in 4 weeks")
    if dollar:
        move = change(dollar, 20)
        show("One US dollar", dollar, f"C${dollar[-1][1]:.4f}", "" if move is None else f"{100 * move:+.1f}% in a month")
    return found


# --- anything with a price, for lists and cards that mix them


def quotes(session: Session, codes: Iterable[str], now: datetime, *, own_names: bool = False) -> dict[str, Item]:
    """The latest price, its moves and a small line for each code, with nothing in their place where no price is stored.
    A fund that stands for an index or a commodity is called by that, unless `own_names` is set."""
    codes = list(dict.fromkeys(codes))
    listed = [c for c in codes if c not in instruments.OTHERS]
    rows = history(session, listed, now.date() - timedelta(days=100), now) if listed else {}
    rows |= _other_rows(session, [instruments.OTHERS[c] for c in codes if c in instruments.OTHERS], now.date() - timedelta(days=100), now)
    named = names(session, listed)
    kinds = dict(session.execute(select(Asset.symbol, Asset.kind).where(Asset.symbol.in_(listed))).all()) if listed else {}
    found = {}
    for c in codes:
        x, days = instruments.OTHERS.get(c), rows.get(c, [])
        fund = x is None and (listing.fund if (listing := canada.find(c)) else kinds.get(c) == "ETF")
        name = x.name if x else named[c] if own_names else instruments.STANDS_FOR.get(c, named[c])
        coin = c.startswith("COIN:")  # traded every day
        found[c] = Item(code=c, symbol=x.symbol if x else c, name=name, group=x.group if x else instruments.group_of(c, fund), href=instruments.href(c), marks=instruments.marks(c, name, fund),
                        price=days[-1][1] if days else None, on=days[-1][0] if days else None, gain=days[-1][1] - days[-2][1] if len(days) > 1 else None, day=change(days, 1),
                        week=change(days, 7 if coin else 5), month=change(days, 30 if coin else 20), values=[v for _, v in days][-90 if coin else -60:])
    return found


def _other_rows(session: Session, wanted: Sequence[instruments.Instrument], since: date, now: datetime) -> dict[str, list[tuple[date, float]]]:
    """Daily values of what isn't listed. A pair of currencies is worked out from both rates against the Canadian dollar."""
    found = {}
    if pairs := [x for x in wanted if x.code.startswith("FX:")]:
        rates = _latest_values(session, "bank_of_canada", "cad_per", since, now)
        for x in pairs:
            ours, theirs = rates.get(x.symbol[:3], {}), rates.get(x.symbol[3:], {})
            found[x.code] = [(d, v if x.symbol[3:] == "CAD" else v / theirs[d]) for d, v in sorted(ours.items()) if x.symbol[3:] == "CAD" or theirs.get(d)]
    if coins_ := [x for x in wanted if x.group == "crypto"]:
        closes = _latest_values(session, "massive_crypto", "crypto_close", since, now)
        found |= {x.code: sorted(closes.get(x.code.removeprefix("COIN:"), {}).items()) for x in coins_}
    if series := {x.series: x.code for x in wanted if x.series}:
        known: dict[str, dict[date, float]] = defaultdict(dict)
        for name, day, value in session.execute(select(Observation.series, Observation.period_end, Observation.value).where(
                Observation.source == "fred", Observation.series.in_(series), Observation.period_end >= since, Observation.first_seen_at <= now)
                .order_by(Observation.period_end, Observation.version)):
            known[series[name]][day] = float(value)  # the last revision wins
        found |= {code: list(days.items()) for code, days in known.items()}
    return found


def instrument(session: Session, symbol: str, period: str, now: datetime) -> Item | None:
    """A page for a pair of currencies, a rate or an index. Coins have one of their own."""
    x = instruments.find(symbol)
    if x is None or x.group == "crypto":
        return None
    today = now.astimezone(NEW_YORK).date()
    days = _other_rows(session, [x], today - timedelta(days=800), now).get(x.code, [])
    year, shown = [v for d, v in days if d >= today - timedelta(days=365)], quotes(session, [x.code], now)[x.code]
    return Item(**vars(shown), source=x.source, old=bool(days) and today - days[-1][0] > timedelta(days=14), last=days[-1] if days else None,
                points=[(d, v) for d, v in days if d >= today - timedelta(days=RANGES[period][1])], low=min(year) if year else None, high=max(year) if year else None,
                watched=watches(session, x.code))


def explore(session: Session, kind: str, market: str, now: datetime) -> list[Item]:
    """The cards of one kind of asset, those with a price of the last two weeks."""
    today = now.astimezone(NEW_YORK).date()
    funds = [t for t, x in canada.listings().items() if x.fund] if market == "ca" else [t for t, x in regions.listings(market).items() if x.fund] if market in regions.PLACES else list(SECTORS)
    wanted = {
        "indices": [*regions.HEADLINE[market], *(p.ticker for p in region_places(market, region_stocks(session, market, now)))] if market in ("asia", "emerging") else
                   ["XIU.TO", "XIC.TO", canada.US_INDEX_FUND, "INDEX:VIX"] if market == "ca" else ["SPY", "DIA", "ONEQ", "QQQ", "IWM", "VTI", "INDEX:VIX"],
        "funds": [t for t in funds if t not in instruments.STANDS_FOR],
        "futures": list(instruments.FUTURES_FUNDS), "bonds": [c for c, x in instruments.OTHERS.items() if x.group == "bonds"] + list(instruments.BOND_FUNDS),
        "forex": [c for c, x in instruments.OTHERS.items() if x.group == "forex"], "crypto": [c for c, x in instruments.OTHERS.items() if x.group == "crypto"]}[kind]
    shown = quotes(session, wanted, now).values()
    for q in shown:
        q.name = SECTORS.get(q.code, q.name)
    return [q for q in shown if q.on and today - q.on <= timedelta(days=14)]


# --- Asia, emerging markets and crypto


def region_stocks(session: Session, market: str, now: datetime) -> list[Item]:
    """Every stock and fund of a market with a price of the last two weeks, with its moves. All are US listings in US dollars."""
    everything, today = regions.listings(market), now.astimezone(NEW_YORK).date()
    closes = {t: rows for t, rows in history(session, everything, today - timedelta(days=380), now).items() if today - rows[-1][0] <= timedelta(days=14)}
    traded = dict(session.execute(select(Bar.symbol, func.avg(Bar.close * Bar.volume)).where(
        Bar.symbol.in_(closes), Bar.timeframe == "1Day", Bar.first_seen_at <= now, Bar.start > now - timedelta(days=30)).group_by(Bar.symbol)).all())
    return [Item(ticker=t, name=x.name, country=x.country, industry=x.industry, fund=x.fund, coin=x.coin, price=rows[-1][1], on=rows[-1][0], traded=traded.get(t),
                 day=change(rows, 1), week=change(rows, 5), month=change(rows, 20), quarter=change(rows, 63), year=change(rows, 250), values=[v for _, v in rows[-60:]])
            for t, x in everything.items() if (rows := closes.get(t))]


def region_places(market: str, stocks: Sequence[Item]) -> list[Item]:
    """How each country did, by the first fund that holds its stocks. The best of the past month comes first."""
    first = {}
    for x in stocks:
        if x.fund and x.month is not None and x.country in regions.COUNTRIES[market]:
            first.setdefault(x.country, x)
    return sorted((Item(name=country, ticker=x.ticker, day=x.day, month=x.month, on=x.on) for country, x in first.items()), key=lambda c: -c.month)


def region_fear(session: Session, market: str, now: datetime) -> Item | None:
    """How nervous a market is, from its fund and its stocks. For crypto, from Bitcoin and the coins on weekdays, as the measure counts in trading days."""
    today = now.astimezone(NEW_YORK).date()
    if market == "crypto":
        known = _latest_values(session, "massive_crypto", "crypto_close", today - timedelta(days=800), now)
        rows = {c: [(d, v) for d, v in sorted(days.items()) if d.weekday() < 5] for c, days in known.items()}
        return fear.from_prices(today, rows.get("BTC", []), list(rows.values()), "Bitcoin's prices", "coins")
    index = regions.HEADLINE[market][0]
    closes = history(session, [t for t, x in regions.listings(market).items() if not x.fund], today - timedelta(days=110), now)
    return fear.from_prices(today, history(session, [index], today - timedelta(days=800), now).get(index, []), list(closes.values()), "Prices")


def region_links(session: Session, market: str, now: datetime) -> list[Item]:
    """Companies of the live themes that belong to a market."""
    found = {}
    for t in themes(session, now):
        for k in (c.links if (c := chain(session, t.id, now)) else []):
            if k.ticker and regions.belongs(k.ticker, market):
                found.setdefault(k.ticker, Item(ticker=k.ticker, name=regions.everything()[k.ticker].name, theme_id=t.id, theme=t.name, mechanism=k.mechanism, bullish=k.bullish))
    return list(found.values())


def region_economies(session: Session, market: str, now: datetime) -> list[Item]:
    return [c for c in _economies(session, now.astimezone(NEW_YORK).date(), now) if c.name in regions.PLACES[market]]


def region_owned(session: Session, market: str, now: datetime) -> list[Item]:
    """What the owner really holds of a market, in US dollars. For crypto that includes coins and the funds in Toronto."""
    toronto = {s for some in regions.TORONTO_FUNDS.values() for s in some}
    found = []
    for r in holdings(session, "USD", now).rows:
        r.coin = _coin(r.ticker) if r.kind == "crypto" else None
        if (r.listed and regions.belongs(r.listed, market)) or (market == "crypto" and (r.kind == "crypto" or r.listed in toronto)):
            found.append(r)
    return found


def _coin(ticker: str) -> str | None:
    """The coin of a broker's line, which can read BTC, BTC-USD or BTC.CAD."""
    code = re.split(r"[-./ ]", ticker.upper())[0]
    return code if code in COINS else None


def coins(session: Session, now: datetime) -> list[Item]:
    """The coins with a recent price, the largest first. A coin's day ends at midnight UTC, also at weekends."""
    known, today, found = _latest_values(session, "massive_crypto", "crypto_close", now.date() - timedelta(days=380), now), now.date(), []
    for code, name in COINS.items():
        days = sorted(known.get(code, {}).items())
        if len(days) >= 2 and today - days[-1][0] <= timedelta(days=7):
            found.append(Item(code=code, name=name, price=days[-1][1], on=days[-1][0], day=change(days, 1), week=alternatives.since(days, 7), month=alternatives.since(days, 30),
                              year=alternatives.since(days, 365), values=[v for _, v in days[-90:]]))
    return found


def coin(session: Session, code: str, period: str, now: datetime) -> Item | None:
    """One coin: its prices, how it swings, its news, and the funds that hold it."""
    if code not in COINS:
        return None
    days = sorted(_latest_values(session, "massive_crypto", "crypto_close", now.date() - timedelta(days=800), now).get(code, {}).items())
    year = [v for d, v in days if d >= now.date() - timedelta(days=365)]
    stocks = history(session, [MARKET], now.date() - timedelta(days=380), now).get(MARKET, [])
    here, there = regions.coin_funds(code), [x for s in regions.TORONTO_FUNDS.get(code, ()) if (x := canada.find(s))]
    prices = history(session, [x.symbol for x in (*here, *there)], now.date() - timedelta(days=60), now)
    funds = [Item(ticker=x.symbol, name=x.name, price=rows[-1][1] if (rows := prices.get(x.symbol)) else None, day=change(rows, 1), month=change(rows, 20)) for x in (*here, *there)]
    return Item(code=code, name=COINS[code], price=days[-1][1] if days else None, on=days[-1][0] if days else None, old=bool(days) and now.date() - days[-1][0] > timedelta(days=7),
                points=[(d, v) for d, v in days if d >= now.date() - timedelta(days=RANGES[period][1])],
                moves=[(name, alternatives.since(days, back) if days else None) for name, back in (("1 day", 1), ("1 week", 7), ("1 month", 30), ("1 year", 365))],
                low=min(year) if year else None, high=max(year) if year else None, about=alternatives.measure(code, COINS[code], days, stocks, now.date(), 365),
                funds=funds, news=news(session, now, coin=code, limit=10))


def _ties(rows: Sequence[CompanyRelation], ticker: str) -> list[Item]:
    """Each tie once, seen from this company. A supplier's customer is, from the other side, a buyer."""
    mirror = {"supplier": "customer", "customer": "supplier"}
    ties = {}
    for r in rows:
        own = r.ticker == ticker
        kind = r.relation if own else mirror.get(r.relation)
        name, symbol = (r.other, r.other_ticker) if own else (r.company, r.ticker)
        if kind:
            ties.setdefault((kind, symbol or name), Item(kind=kind, name=short_name(name), ticker=symbol, quote=r.quote))
    return sorted(ties.values(), key=lambda t: (t.kind, t.name))


# --- news


KINDS = {"news": "News", "filing": "Company filings", "macro": "Government"}


def news(session: Session, now: datetime, *, ticker: str | None = None, kind: str | None = None, important: bool = False,
         before: int | None = None, sentiment: str | None = None, industry: str | None = None, topic: str | None = None,
         canadian: bool | None = None, region: str | None = None, coin: str | None = None, limit: int = 40) -> list[Item]:
    """Collected items, newest first, without near-copies. Social posts are only ever counted, never shown."""
    query = select(Evidence, Triage).outerjoin(Triage, Triage.evidence_id == Evidence.id).where(
        Evidence.kind.in_([kind] if kind in KINDS else list(KINDS)), Evidence.duplicate_of.is_(None),
        Evidence.first_seen_at <= now)
    if ticker:
        listing = canada.find(ticker)
        codes = [ticker, *([listing.us] if listing and listing.us else [])]
        query = query.where(or_(Evidence.tickers.overlap(codes), Triage.tickers.overlap(codes),
                                *([Evidence.title.regexp_match(_named([listing]))] if listing and _named([listing]) else [])))
    if canadian is not None:
        query = query.where(in_country(canadian))
    if region:
        query = query.where(in_region(region))
    if coin:
        codes = [x.symbol for x in regions.coin_funds(coin)]
        query = query.where(or_(Evidence.tickers.overlap(codes), Triage.tickers.overlap(codes), Evidence.title.regexp_match(regions.coin_pattern(coin))))
    if important:
        query = query.where(Triage.relevance == 3)
    if sentiment:
        query = query.where(Triage.sentiment == sentiment)
    if industry:
        query = query.where(Triage.industry == industry)
    if topic:
        query = query.where(Triage.topics.contains([topic]))
    if before:
        query = query.where(Evidence.id < before)
    rows = session.execute(query.order_by(Evidence.id.desc()).limit(limit)).all()
    return [Item(id=e.id, title=e.title, url=web_link(e.url), outlet=outlet(e), at=e.published_at or e.first_seen_at,
                 tickers=list(dict.fromkeys(t.tickers if t else e.tickers))[:4], important=bool(t and t.relevance == 3),
                 kind=KINDS[e.kind], sentiment=t and t.sentiment) for e, t in rows]


def in_country(canadian: bool) -> ColumnElement[bool]:
    """Items for one side of the app. News that names Canada belongs to both, but what only Canadian sources say to one."""
    if not canadian:
        return Evidence.source.not_in(CANADIAN_SOURCES)
    everything = canada.listings().values()
    codes = [code for x in everything for code in (x.symbol, x.us) if code]
    return or_(Evidence.source.in_(CANADIAN_SOURCES), Evidence.tickers.overlap(codes), Triage.tickers.overlap(codes),
               Evidence.title.regexp_match(rf"\y(Canad|Toronto|Ottawa|TSX|Alberta|Ontario|Quebec|Québec)|{_named(everything)}"))


def in_region(region: str) -> ColumnElement[bool]:
    """Items about Asia, emerging markets or crypto: they name one of its companies, or the place or subject in the headline."""
    codes = list(regions.listings(region))
    return or_(Evidence.tickers.overlap(codes), Triage.tickers.overlap(codes), Evidence.title.regexp_match(regions.pattern(region)))


CANADIAN_SOURCES = ("canadian_filings", "bank_of_canada")
ORDINARY_WORDS = {"Metro"}  # company names that would find other things


def _named(some: Iterable[canada.Listing]) -> str:
    """Finds the names of companies without a US ticker in a title, as a pattern for Postgres."""
    words = [re.escape(x.name) for x in some if not x.us and not x.fund and x.name not in ORDINARY_WORDS]
    return rf"\y({'|'.join(words)})\y" if words else ""


def breaking_events(session: Session, now: datetime, *, since: datetime, confirmed: bool = False, limit: int | None = None) -> list[Item]:
    """Breaking news, newest first, with its reports."""
    query = select(BreakingEvent).where(BreakingEvent.made_at > since, BreakingEvent.made_at <= now)
    if confirmed:
        query = query.where(BreakingEvent.confirmed_at.is_not(None))
    rows = session.scalars(query.order_by(func.coalesce(BreakingEvent.confirmed_at, BreakingEvent.made_at).desc(), BreakingEvent.id.desc()).limit(limit)).all()
    reports = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_({i for r in rows for i in r.evidence_ids})))}
    called, found = names(session, {r.ticker for r in rows}), []
    stopped = trading_halts(session, {r.ticker for r in rows}, since)
    for r in rows:
        own = [reports[i] for i in r.evidence_ids if i in reports]
        halt = stopped.get(r.ticker)
        found.append(Item(id=r.id, ticker=r.ticker, name=called[r.ticker], direction=r.direction, kind=TYPES[r.event_type], headline=r.headline, important=r.importance == 3,
                          by=r.confirmed_by, at=known_at(r), told=r.told_at is not None, halted=halt.halted_at if halt and abs(halt.halted_at - known_at(r)) < timedelta(hours=6) else None,
                          reports=[Item(outlet="SEC filing" if e.kind == "filing" else outlet(e), url=web_link(e.url), at=e.published_at or e.first_seen_at) for e in own], row=r))
    return found


def world_events(session: Session, now: datetime, *, days: int = 7, limit: int = 5) -> list[Item]:
    """World events of the past days, with the companies Claude linked to them and what those did afterwards."""
    rows = session.scalars(select(WorldEvent).where(WorldEvent.headline.is_not(None), WorldEvent.found_at > now - timedelta(days=days), WorldEvent.found_at <= now)
                           .order_by(WorldEvent.found_at.desc(), WorldEvent.id.desc()).limit(limit)).all()
    reports = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_({i for r in rows for i in r.evidence_ids})))}
    called = names(session, {e["ticker"] for r in rows for e in r.effects})
    effects = [Item(id=(r.id, e["ticker"]), event=r.id, name=called[e["ticker"]], made_at=r.found_at, confirmed_at=r.confirmed_at, **{k: e[k] for k in ("ticker", "direction", "why", "tie")})
               for r in rows for e in r.effects]
    after = moves(session, effects, now)
    for e in effects:
        e.move = after.get(e.id)
    return [Item(headline=r.headline, at=known_at(Item(confirmed_at=r.confirmed_at, made_at=r.found_at)), sites=r.sites, sure=r.confirmed_at is not None, told=r.told_at is not None,
                 effects=[e for e in effects if e.event == r.id],
                 reports=[Item(outlet=outlet(e), url=web_link(e.url)) for i in r.evidence_ids if (e := reports.get(i))]) for r in rows]


def news_since(session: Session, ticker: str, day: date, now: datetime) -> date | None:
    """The day of the latest breaking news or world event about a stock that its price of `day` can't contain yet."""
    close = datetime.combine(day, time(16), NEW_YORK)
    found = [*session.scalars(select(BreakingEvent.confirmed_at).where(BreakingEvent.ticker == ticker, BreakingEvent.confirmed_at > close, BreakingEvent.confirmed_at <= now)),
             *session.scalars(select(WorldEvent.confirmed_at).where(WorldEvent.effects.contains([{"ticker": ticker}]), WorldEvent.confirmed_at > close, WorldEvent.confirmed_at <= now))]
    return max(found).astimezone(NEW_YORK).date() if found else None


def breaking(session: Session, settings: Settings, now: datetime) -> Item:
    """The monitor's state, what it found, and what the stocks did afterwards."""
    everything = breaking_events(session, now, since=now - timedelta(days=TRACKED_DAYS))
    rows = [e.row for e in everything]
    after = moves(session, rows, now)
    for e in everything:
        e.move = after.get(e.id)
    sure, alone = [r for r in rows if r.confirmed_at], [r for r in rows if not r.confirmed_at]
    groups = [("All confirmed news", sure), *((name, [r for r in sure if r.event_type == key]) for key, name in TYPES.items()), ("Only one source", alone)]
    record = [Item(name=name, count=len(some), scores={x.days: x for x in scored}) for name, some in groups if (scored := scores(some, after, settings))]
    sign, (arrived, by_claude, dropped) = last_sign(session), read_today(session, now)
    at = sign and datetime.fromisoformat(sign["at"])
    return Item(on=settings.monitor.enabled, at=at, running=bool(at and now - at < SILENT_AFTER), problem=sign and sign["problem"], arrived=arrived, by_claude=by_claude,
                dropped=dropped.most_common(), alerts=session.scalar(select(func.count()).where(BreakingEvent.told_at >= new_york_day(now))),
                confirmed=[e for e in everything if e.by][:40], alone=[e for e in everything if not e.by][:15], world=world_events(session, now), record=record, after=AFTER, days=TRACKED_DAYS)


def x_feed(session: Session, settings: Settings, now: datetime, *, market: str | None = None) -> Item:
    """Posts of the chosen X accounts, what each is about and what that did afterwards. Never their text."""
    rows = session.execute(select(XPost, Evidence.url, Evidence.withdrawn_at).join(Evidence, Evidence.id == XPost.evidence_id).where(
        XPost.posted_at > now - timedelta(days=TRACKED_DAYS), XPost.posted_at <= now).order_by(XPost.posted_at.desc(), XPost.id.desc())).all()
    everything = [r[0] for r in rows]
    after = post_moves(session, everything, now)

    def only(posts: list[XPost], name: str) -> list[Item]:
        """Posts about this market, for counting what followed them."""
        return [Item(id=p.id, account=p.account, direction=p.direction, links=[x for x in p.links if x["market"] == name]) for p in posts]

    markets = [name for name in x_posts.MARKET_NAMES if market in (None, name)]
    groups = [(x_posts.MARKET_NAMES[m], only(everything, m)) for m in markets]
    counted = [p for m in markets for p in only(everything, m)]
    groups += [(f"@{account}", [p for p in counted if p.account == account]) for account in sorted({p.account for p in counted if p.links}, key=str.lower)]
    record = [Item(name=name, scores={x.days: x for x in scored}) for name, some in groups if (scored := score_posts(some, after, settings))]
    shown = [(p, url) for p, url, gone in rows if not gone and p.posted_at > now - timedelta(days=FEED_DAYS)
             and (market is None or market == p.market or any(x["market"] == market for x in p.links))][:FEED_LENGTH]
    paid = session.scalar(select(func.coalesce(func.sum(CollectorRun.billed_items), 0)).where(
        CollectorRun.collector == x_posts.SOURCE, CollectorRun.started_at >= now.replace(hour=0, minute=0, second=0, microsecond=0)))
    last = session.scalars(select(CollectorRun).where(CollectorRun.collector == x_posts.SOURCE).order_by(CollectorRun.id.desc()).limit(1)).first()
    return Item(record=record, after=AFTER, days=TRACKED_DAYS, feed_days=FEED_DAYS, paid=paid, cap=settings.monitor.x_daily_post_cap,
                problem=last.error if last and last.error and last.started_at > now - timedelta(days=1) else None,
                accounts={x_posts.MARKET_NAMES[m]: names for m, names in settings.monitor.x_accounts.items() if names},
                posts=[Item(account=p.account, group=x_posts.MARKET_NAMES[p.market], direction=p.direction, url=web_link(url), at=p.posted_at, told=p.told_at is not None,
                            links=[Item(**x, page=_page_of(x), move=after.get((p.id, x["market"], x["symbol"]))) for x in p.links]) for p, url in shown])


def _page_of(link: dict) -> str | None:
    """The app's page about it: a future's is that of the fund that follows it."""
    if link["market"] == "crypto":
        return "/other" if link["follows"] else None
    return f"/company/{quote(link['follows'])}" + ("/options" if link["market"] == "options" else "")


# --- the research itself


def runs(session: Session, limit: int = 15) -> list[AgentRun]:
    return list(session.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)))


STEP_NAMES = {
    "collect": "Collect news and data", "triage": "Sort the news", "signals": "Measure what is growing", "macro": "Find themes",
    "chain": "Trace themes to companies", "company accounts": "Fetch company accounts", "share counts": "Count shares",
    "candidates": "Choose companies to study", "annual reports": "Fetch annual reports",
    "company map": "Map suppliers and customers", "research": "Write and review forecasts", "trade": "Place practice trades"}


def daily(session: Session, now: datetime, *, starting: bool = False) -> Item:
    """How far the research is. `starting` says that the app has just started it."""
    run = session.scalars(select(DailyRun).order_by(DailyRun.id.desc()).limit(1)).first()
    today = run is not None and run.day == now.astimezone(NEW_YORK).date()
    working = starting or _daily_lock_held(session)
    if working:
        state = "working"
    elif run is None:
        state = "never"
    elif run.finished_at is None:
        # A run that says it is running while nothing holds the lock was cut off.
        state = "waiting" if run.status == "waiting" and today else "stopped"
    else:
        state = "done" if run.status == "succeeded" else "failed"
    latest = {t.step: t for t in session.scalars(
        select(DailyStep).where(DailyStep.daily_run_id == run.id).order_by(DailyStep.id))} if run else {}
    steps = []
    for step in STEPS:
        t = latest.get(step.name)
        status = "to do" if t is None else "stopped" if t.status == "running" and not working else t.status
        steps.append(Item(name=STEP_NAMES.get(step.name, step.name.capitalize()), status=status,
                          minutes=round((t.finished_at - t.started_at).total_seconds() / 60) if t and t.finished_at else None,
                          retry_at=t.retry_at if t else None, message=_last_line(t.output) if t else None))
    at = next((n for n, step in enumerate(steps, 1) if step.status == "running"), None)
    return Item(state=state, paused=is_paused(session), run=run, note=_note(run.note) if run else None, today=today, steps=steps, at=at,
                finished=today and state in ("done", "failed"),
                left=sum(step.status not in ("succeeded", "skipped") for step in steps),
                retry_at=max((step.retry_at for step in steps if step.status == "waiting" and step.retry_at), default=None))


def _note(note: str | None) -> str | None:
    """A run's note, with the steps under the names that the app uses."""
    if note and note.startswith("without "):
        return "without: " + ", ".join(STEP_NAMES.get(name, name) for name in note.removeprefix("without ").split(", "))
    for name, shown in STEP_NAMES.items():
        if note and note.startswith((f"{name}: ", f"{name} failed ")):
            return shown + note.removeprefix(name)
    return note


def _daily_lock_held(session: Session) -> bool:
    """The daily run holds this lock while it works. Looking it up never takes it."""
    return session.scalar(text(
        "select exists(select 1 from pg_locks where locktype = 'advisory' and granted and objsubid = 1 "
        "and database = (select oid from pg_database where datname = current_database()) "
        "and (classid::bigint << 32 | objid::bigint) = hashtext('daily')::bigint)"))


def _last_line(output: str) -> str | None:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else None


# --- strategies


def strategies(session: Session, active: int | None) -> list[Item]:
    """The owner's strategies, the latest saved first, each with its last test."""
    last = {r.strategy_id: r for r in session.scalars(select(StrategyRun).where(StrategyRun.practice_id.is_(None)).order_by(StrategyRun.id))}
    return [Item(id=x.id, name=x.name, saved_at=x.saved_at, last=_run(last[x.id], active) if x.id in last else None)
            for x in session.scalars(select(Strategy).order_by(Strategy.saved_at.desc()))]


def _run(row: StrategyRun, active: int | None) -> Item:
    # A run that nobody works on any more was cut off when the app closed.
    status = "stopped" if row.status == "working" and row.id != active else row.status
    result = row.result if status == "done" else None
    return Item(id=row.id, strategy_id=row.strategy_id, practice_id=row.practice_id, status=status, error=row.error, tickers=row.tickers,
                money=row.money, since=row.since, code=row.code, at=row.started_at, result=result, printed=(row.result or {}).get("printed", ""))


def strategy(session: Session, strategy_id: int, active: int | None, limit: int = 10) -> Item | None:
    row = session.get(Strategy, strategy_id)
    if row is None:
        return None
    runs = session.scalars(select(StrategyRun).where(StrategyRun.strategy_id == row.id, StrategyRun.practice_id.is_(None))
                           .order_by(StrategyRun.id.desc()).limit(limit)).all()
    return Item(id=row.id, name=row.name, code=row.code, runs=[_run(r, active) for r in runs],
                practices=practices(session, active, strategy_id=row.id))


def strategy_run(session: Session, run_id: int, active: int | None) -> Item | None:
    row = session.get(StrategyRun, run_id)
    if row is None or row.practice_id:
        return None
    shown = _run(row, active)
    shown.name, code = session.execute(select(Strategy.name, Strategy.code).where(Strategy.id == row.strategy_id)).one()
    shown.changed = code != row.code
    shown.versions = session.scalar(select(func.count(func.distinct(StrategyRun.code))).where(
        StrategyRun.strategy_id == row.strategy_id, StrategyRun.practice_id.is_(None), StrategyRun.id <= row.id))
    shown.chart = _compared(shown.result)
    return shown


def practices(session: Session, active: int | None, *, strategy_id: int | None = None, practice_id: int | None = None) -> list[Item]:
    """Strategies on practice money, those still going first."""
    query = select(StrategyPractice, Strategy.name).join(Strategy).order_by(StrategyPractice.ended_on.isnot(None), StrategyPractice.id.desc())
    if strategy_id is not None:
        query = query.where(StrategyPractice.strategy_id == strategy_id)
    if practice_id is not None:
        query = query.where(StrategyPractice.id == practice_id)
    rows = session.execute(query).all()
    looks = defaultdict(list)
    for r in session.scalars(select(StrategyRun).where(StrategyRun.practice_id.in_([p.id for p, _ in rows])).order_by(StrategyRun.id.desc())):
        looks[r.practice_id].append(_run(r, active))
    return [Item(id=p.id, strategy_id=p.strategy_id, name=name, tickers=p.tickers, money=p.money, begins=p.begins, ended_on=p.ended_on,
                 started_at=p.started_at, code=p.code, last=next(iter(looks[p.id]), None),
                 shown=next((r for r in looks[p.id] if r.result), None)) for p, name in rows]


def practice(session: Session, practice_id: int, active: int | None, now: datetime) -> Item | None:
    found = practices(session, active, practice_id=practice_id)
    if not found:
        return None
    p = found[0]
    p.chart = _compared(p.shown.result if p.shown else None)
    newest = min((d for t in p.tickers if (d := _last_day(session, t, now))), default=None)
    p.behind = bool(not p.ended_on and newest and p.shown and newest.isoformat() > p.shown.result["through"])
    return p


def _last_day(session: Session, ticker: str, now: datetime) -> date | None:
    last = session.scalar(select(func.max(Bar.start)).where(Bar.symbol == ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now))
    return last and last.astimezone(NEW_YORK).date()


def _compared(result: dict | None):
    return result_chart([date.fromisoformat(d) for d in result["days"]], result["equity"], result["held"]) if result else None
