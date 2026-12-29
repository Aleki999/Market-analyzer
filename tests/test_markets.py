"""Watchlist, price alerts, candle charts, company accounts and the screener."""

import re
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from starlette.testclient import TestClient
from test_collectors import Web, collect, env  # noqa: F401  (env is a fixture)

from deskapp import demo, financials, main, queries, screener, stockchart
from deskapp.stockchart import Day
from tradingdesk.collectors.base import new_york, run_collector
from tradingdesk.collectors.sec import _quarters
from tradingdesk.config import Env
from tradingdesk.tables import Asset, Bar, Observation, PriceAlert, Watched
from tradingdesk.watching import reached, tell_reached, watched

NOW = datetime.now(UTC)
HERE = {"origin": "http://127.0.0.1"}
D = date.fromisoformat


@pytest.fixture
def filled(sessions, settings):
    demo.fill(sessions, settings, NOW)
    return sessions


@pytest.fixture
def app(filled, settings):
    return open_app(filled, settings)


def open_app(sessions, settings):
    return TestClient(main.Desk(sessions, settings, Env(_env_file=None)).app(), base_url="http://127.0.0.1", follow_redirects=False)


def press(app, path, **form):
    return app.post(path, headers=HERE, data=form)


def bars(s, symbol, days, closes, spread=0.0):
    s.add_all(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=c, high=c + spread, low=c - spread, close=c,
                  volume=1000, first_seen_at=new_york(day, 20)) for day, c in zip(days, closes))


# --- watchlist and alerts


def test_the_watchlist_is_changed_with_buttons(app, filled):
    assert press(app, "/watchlist", ticker="alds").headers["location"] == "/company/ALDS"
    assert press(app, "/watchlist", ticker="Skyferry", to="watchlist").headers["location"] == "/watchlist"
    press(app, "/watchlist", ticker="ALDS")  # twice changes nothing
    with filled() as s:
        assert watched(s)[-2:] == ["ALDS", "SKYF"]
    assert "Remove from watchlist" in app.get("/company/ALDS").text and "Skyferry Drones" in app.get("/").text + app.get("/watchlist").text
    press(app, "/watchlist", ticker="ALDS", remove="1")
    with filled() as s:
        assert "ALDS" not in watched(s)
    for typed in ("", "NOPE", "<b>", "fund"):  # nothing, unknown, unsafe, several
        page = press(app, "/watchlist", ticker=typed)
        assert page.status_code == 400 and "“<b>" not in page.text
    for path in ("/watchlist", "/alerts", "/alerts/remove"):
        assert app.post(path, headers={"origin": "https://example.com"}, data={"ticker": "ALDS", "price": "5"}).status_code == 403


def test_an_alert_knows_its_direction(app, filled):
    price = app.get("/search.json?q=ALDS") and queries.last_close(filled(), "ALDS", NOW)
    assert press(app, "/alerts", ticker="ALDS", price=f"${price * 1.5:,.2f}").status_code == 303
    assert press(app, "/alerts", ticker="ALDS", price=f"{price / 2:.2f}").status_code == 303
    page = app.get("/company/ALDS").text
    assert "Rises to" in page and "Falls to" in page
    for typed in ("", "nan", "-4", "0", "1e99", "ten", str(price)):
        assert press(app, "/alerts", ticker="ALDS", price=typed).status_code == 400, typed
    with filled() as s:
        added = s.scalars(select(PriceAlert).where(PriceAlert.ticker == "ALDS").order_by(PriceAlert.id)).all()
    assert [a.rises for a in added] == [True, False]
    assert press(app, "/alerts/remove", id=str(added[0].id), to="watchlist").headers["location"] == "/watchlist"
    assert press(app, "/alerts/remove", id=str(added[0].id)).status_code == 404


DAYS = [date(2026, 12, d) for d in (14, 15, 16, 17)]


@pytest.mark.parametrize("set_at, rises, price, day", [
    (new_york(DAYS[0], 12), True, 11, DAYS[1]),      # the high of the first day after it
    (new_york(DAYS[1], 12), True, 11, DAYS[2]),      # the day it was set may have been there before
    (new_york(DAYS[1], 8), True, 11, DAYS[1]),       # set before the market opened
    (new_york(DAYS[0], 12), False, 5, None),         # after the split the goal is 2.50
    (new_york(DAYS[2], 21), False, 9, DAYS[3])])     # 4.50 after the split
def test_when_an_alert_is_reached(sessions, set_at, rises, price, day):
    with sessions.begin() as s:
        bars(s, "AAA", DAYS, (10, 10.5, 12, 4), spread=.6)
        s.add(Observation(source="x", series="split", entity="AAA", period_start=DAYS[3], period_end=DAYS[3], value=2, first_seen_at=NOW))
        alert = PriceAlert(ticker="AAA", rises=rises, price=price, set_at=set_at)
        s.add(alert)
        s.flush()
        hit = reached(s, [alert], NOW).get(alert.id)
        assert (hit and hit.day) == day


def test_a_reached_alert_is_told_once(sessions):
    with sessions.begin() as s:
        bars(s, "AAA", DAYS, (10, 10.5, 12, 11))
        s.add_all(PriceAlert(ticker="AAA", rises=True, price=p, set_at=new_york(DAYS[0], 12)) for p in (12, 50))
    told = []

    def broken(message):
        raise RuntimeError

    with pytest.raises(RuntimeError):
        tell_reached(sessions, broken, NOW)
    assert [tell_reached(sessions, told.append, NOW) for _ in range(2)] == [1, 0]
    assert told == ["Price alerts\nAAA (AAA) rose to $12.00 on Dec 16"]


# --- charts


def test_indicators():
    assert stockchart.average([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    assert stockchart.smooth([None, 1, 3, 5], 2) == [None, None, 2, 4]
    assert stockchart.bands([1, 3], 2) == [None, (0, 4)]
    # Wilder's own example, as commonly reprinted, to one decimal.
    prices = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28, 46.00, 46.03]
    assert [round(v, 1) for v in stockchart.momentum(prices)[14:]] == [pytest.approx(v, abs=.2) for v in (70.5, 66.3, 66.5)]
    assert stockchart.momentum([5] * 20)[-1] == 50 and stockchart.momentum([1, 2]) == [None, None]
    gap, signal = stockchart.trend([float(i) for i in range(60)])
    assert gap[24] is None and gap[25] == pytest.approx(7) and signal[32] is None and signal[33] == pytest.approx(7)


def test_a_long_time_is_drawn_as_weeks():
    start = date(2026, 1, 5)
    days = [Day(start + timedelta(days=7 * (i // 5) + i % 5), 10 + i, 12 + i, 9 + i, 11 + i, 100) for i in range(150)]
    weeks = stockchart.stock_chart(days, start, True, ["avg20", "avg200"])
    assert weeks.weekly and len(weeks.rows) == 30 and weeks.short == ["avg200"]
    assert weeks.rows[0] == Day(date(2026, 1, 9), 10, 16, 9, 15, 500)
    assert not stockchart.stock_chart(days, start, False, []).weekly
    assert stockchart.stock_chart(days, date(2027, 1, 1), True, []) is None


def test_every_price_of_a_day_is_restated_for_a_split(sessions):
    with sessions.begin() as s:
        bars(s, "AAA", DAYS, (100, 102, 104, 26), spread=2)
        s.add(Observation(source="x", series="split", entity="AAA", period_start=DAYS[3], period_end=DAYS[3], value=4, first_seen_at=NOW))
        assert queries.price_days(s, "AAA", NOW)[0] == Day(DAYS[0], 25, 25.5, 24.5, 25, 4000)


def test_the_chart_follows_its_choices(app):
    page = app.get("/company/NGTX?range=1y&style=candles&show=avg200,rsi,nonsense").text
    assert 'class="candle rise"' in page and 'class="avg200"' in page and "Each candle is one week" in page and "nonsense" not in page
    assert page.count('aria-checked="true"') == 2
    assert 'class="candle' not in app.get("/company/NGTX?range=x&style=x").text


# --- accounts


Y = {(D("2025-01-01"), D("2025-03-31")): 10, (D("2025-04-01"), D("2025-06-30")): 20, (D("2025-07-01"), D("2025-09-30")): 30,
     (D("2025-01-01"), D("2025-12-31")): 100, (D("2026-01-01"), D("2026-03-31")): 15}


def test_the_missing_quarter_is_worked_out():
    assert list(financials.quarters(Y).values()) == [10, 20, 30, 40, 15]
    since_january = {(D("2025-01-01"), D(end)): v for end, v in (("2025-03-31", 10), ("2025-06-30", 25), ("2025-09-30", 45), ("2025-12-31", 80))}
    assert list(financials.quarters(since_january).values()) == [10, 15, 20, 35]
    incomplete = {k: v for k, v in Y.items() if v != 20}
    assert list(financials.quarters(incomplete).values()) == [10, 30, 15]  # no guess about the rest
    restated = Y | {(D("2025-01-01"), D("2025-12-31")): 50}  # less than its first three quarters
    assert list(financials.quarters(restated).values()) == [10, 20, 30, 15]


def test_the_two_names_for_sales():
    a, b, c = ((D(f"2025-0{m}-01"), D(e)) for m, e in ((1, "2025-03-31"), (4, "2025-06-30"), (7, "2025-09-30")))
    new, old, _ = financials.SALES
    assert financials.under(financials.SALES, {new: {b: 2, c: 3}, old: {a: 1, b: 2}}) == {a: 1, b: 2, c: 3}
    assert financials.under(financials.SALES, {new: {b: 2, c: 3}, old: {a: 1, b: 5}}) == {b: 2, c: 3}  # they mean different things here
    assert financials.under(financials.SALES, {}) == {}


def test_quarters_of_12_and_16_weeks():
    ends = [D(d) for d in ("2025-03-22", "2025-06-14", "2025-09-06", "2025-12-27", "2026-03-21")]
    starts = [D("2024-12-29"), *(e + timedelta(days=1) for e in ends)]
    facts = {(starts[i], ends[i]): v for i, v in ((0, 10), (1, 20), (2, 30), (4, 12))} | {(starts[0], ends[3]): 100}
    assert financials.quarters(facts)[ends[3]] == 40 and financials.year_to(facts, ends[4]) == 102


def test_the_past_year_and_its_growth():
    assert financials.latest_year(Y, D("2026-05-01")) == (D("2026-03-31"), 105)
    assert financials.latest_year(Y, D("2026-12-01")) is None  # reports stopped arriving
    assert financials.growth(Y, D("2026-03-31")) is None  # the year before isn't complete
    two = {(D("2024-01-01"), D("2024-12-31")): 80, (D("2025-01-01"), D("2025-12-31")): 100}
    assert financials.growth(two, D("2025-12-31")) == pytest.approx(.25)
    assert financials.growth({**two, (D("2024-01-01"), D("2024-12-31")): -5}, D("2025-12-31")) is None


def test_ratios_only_say_what_makes_sense():
    today = D("2026-02-20")
    year, end = (D("2025-01-01"), D("2025-12-31")), (D("2025-12-31"), D("2025-12-31"))
    facts = {"Revenues": {year: 200}, "NetIncomeLoss": {year: -10}, "StockholdersEquity": {end: 50}, "LongTermDebt": {end: 25}}
    r = financials.ratios(facts, 400, today)
    assert (r.price_to_profit, r.margin, r.price_to_sales, r.price_to_equity, r.debt_to_equity) == (None, -.05, 2, 8, .5)
    assert financials.ratios(facts, None, today).price_to_sales is None
    old = {(D("2024-01-01"), D("2024-12-31")): 30}  # its newer profits are filed under a name we don't read
    assert financials.ratios(facts | {"NetIncomeLoss": old}, 400, today).profit is None
    assert financials.ratios({}, 400, today) == financials.Ratios()


def test_the_accounts_page(app, filled):
    page = app.get("/company/NGTX/financials").text
    assert "Free cash" in page and "Price to profit" in page and page.count("<ol") == 3
    assert "Year to" in app.get("/company/NGTX/financials?by=year").text
    assert "Funds don" in app.get("/company/SPY/financials").text
    assert app.get("/company/NONE/financials").status_code == 404
    with filled.begin() as s:
        s.add(Asset(symbol="NEWW", name="New", kind="CS", first_seen_at=NOW))
    assert "Add it to your watchlist" in app.get("/company/NEWW/financials").text


# --- the screener


def test_the_screener_finds_what_its_figures_say(app, filled):
    with filled() as s:
        stocks = {x.ticker: x for x in queries.all_stocks(s, NOW)}
        ngtx = queries.company(s, "NGTX", "3m", NOW)
        assert set(stocks) == set(demo.COMPANIES) | {t for t, _, _, industry, *_ in demo.REGIONS if industry != "fund"}  # no funds
        assert stocks["NGTX"].value == pytest.approx(ngtx.value) and stocks["NGTX"].price_to_profit == pytest.approx(ngtx.ratios.price_to_profit)
        assert stocks["NGTX"].month == pytest.approx(dict(ngtx.moves)["1 month"])
    page = app.get("/screener?growth_min=15&margin_min=10&sort=growth").text
    shown = re.findall(r'<th scope="row"><a href="/company/(\w+)"', page)
    wanted = [x for x in stocks.values() if x.growth is not None and x.growth >= .15 and x.margin >= .1]
    assert shown == [x.ticker for x in sorted(wanted, key=lambda x: -x.growth)] and "SKYF" not in shown and len(shown) > 2
    wrong = app.get("/screener?pe_max=<x>").text
    assert "Write a number" in wrong and "<x>" not in wrong and "results" not in wrong


def test_a_missing_figure_is_counted_not_guessed(settings, sessions):
    from types import SimpleNamespace as Item
    stocks = [Item(ticker=t, price=p, month=m) for t, p, m in (("A", 5, .2), ("B", 9, None), ("C", 50, None), ("D", 8, .3))]
    found, unknown = screener.screen(stocks, {"price_max": 10, "month_min": 10}, "month", False)
    assert ([x.ticker for x in found], unknown) == (["D", "A"], 1)
    found, _ = screener.screen(stocks, {"price_max": 10}, "month", True)
    assert [x.ticker for x in found] == ["A", "D", "B"]


def test_the_screener_reads_again_when_figures_change(app, filled):
    assert "30 US-listed" in app.get("/screener").text
    with filled.begin() as s:
        day = s.scalar(select(func.max(Bar.start)))
        s.add_all([Asset(symbol="NEWW", name="New", kind="CS", first_seen_at=NOW),
                   Bar(symbol="NEWW", timeframe="1Day", feed="US", start=day, open=1, high=1, low=1, close=1, volume=1, first_seen_at=NOW)])
    assert "31 US-listed" in app.get("/screener").text


# --- collecting


def frame(*rows):
    return {"data": [dict(accn=f"a-{cik}", cik=cik, entityName="x", loc="US", start="2026-07-01", end="2026-09-30", val=v) for cik, v in rows]}


def test_the_accounts_of_all_companies(sessions, settings, env, monkeypatch):  # noqa: F811
    monkeypatch.setattr("tradingdesk.collectors.sec.FEWEST_COMPANIES", 2)
    web = Web()
    web.add("company_tickers.json", {str(i): {"cik_str": c, "ticker": t, "title": t} for i, (c, t) in enumerate(
        ((7, "ACME"), (7, "ACME-PA"), (8, "BR-B"), (9, "ADRX")))})
    run = run_collector(sessions, settings, env, "sec_market", make_http=web)
    assert run.status == "failed" and "list of stocks" in run.error
    with sessions.begin() as s:
        s.add_all(Asset(symbol=t, name=t, kind=k, first_seen_at=NOW) for t, k in (("ACME", "CS"), ("ACME.PA", "PFD"), ("BR.B", "CS"), ("ADRX", "ADRC")))
    web.add("/frames/", frame((7, 5), (8, 6), (9, 7)))
    web.add(f"CY{'%dQ%d' % _quarters(NOW.date(), 1)[0]}", httpx.Response(404, text="no"))  # nobody reported yet
    run = collect(sessions, settings, env, web, "sec_market")
    assert run.status == "succeeded", run.error
    with sessions() as s:
        found = set(s.execute(select(Observation.entity, Observation.series, Observation.backfilled)))
    assert {e for e, *_ in found} == {"ACME", "BR.B", "ADRX"} and not any(b for *_, b in found)
    assert ("ADRX", "EntityCommonStockSharesOutstanding:shares", False) not in found and ("ADRX", "NetIncomeLoss:USD", False) in found
    web.add("NetIncomeLoss", frame((7, 5)))
    assert "NetIncomeLoss" in run_collector(sessions, settings, env, "sec_market", make_http=web).error


def test_quarters_that_have_ended():
    assert _quarters(date(2026, 12, 28), 4) == [(2026, 3), (2026, 2), (2026, 1), (2025, 4)]
    assert _quarters(date(2027, 1, 1), 1) == [(2026, 4)]


def test_accounts_of_watched_companies_are_collected(sessions, settings, env):  # noqa: F811
    settings.watchlist = []
    with sessions.begin() as s:
        s.add_all([Watched(ticker="ACME", added_at=NOW), Watched(ticker="FUND", added_at=NOW)])
    web = Web()
    web.add("company_tickers.json", {"0": {"cik_str": 7, "ticker": "ACME", "title": "Acme"}})
    web.add("CIK0000000007.json", {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2026-07-01", "end": "2026-09-30", "val": 5, "accn": "a", "filed": "2026-10-29"}]}}}}})
    assert collect(sessions, settings, env, web, "sec_facts").added == 1
