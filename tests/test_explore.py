"""The Explore page, the watchlist by kind of asset, the price bar and the settings."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_app import HERE, NOW, filled, open_app  # noqa: F401

from deskapp import instruments, main, queries
from tradingdesk.tables import Asset, Observation, Watched
from tradingdesk.watching import followed, watched


@pytest.fixture
def app(filled, settings):  # noqa: F811
    return open_app(filled, settings)


def press(app, path, **form):
    return app.post(path, data=form, headers=HERE)


def rate(entity, value, back, series="cad_per", source="bank_of_canada"):
    day = NOW.date() - timedelta(days=back)
    return Observation(source=source, series=series, entity=entity, period_start=day, period_end=day, value=value, first_seen_at=NOW - timedelta(days=back))


def test_pairs_come_from_both_rates_of_the_same_day(sessions):
    with sessions.begin() as s:
        s.add_all([rate("USD", 1.40, 2), rate("EUR", 1.54, 2), rate("USD", 1.25, 1), rate("EUR", 1.50, 1), rate("EUR", 1.60, 0)])
    with sessions() as s:
        shown = queries.quotes(s, ["FX:EURUSD", "FX:USDCAD", "FX:USDJPY"], NOW)
    euro, dollar, yen = shown.values()
    assert euro.price == pytest.approx(1.2) and euro.on == NOW.date() - timedelta(days=1) and euro.day == pytest.approx(1.2 / 1.1 - 1)
    assert dollar.price == 1.25 and main.quoted(dollar) == "1.2500" and main.moved(dollar) == "−0.1500"
    assert yen.price is None and main.quoted(yen) == "–" and yen.group == "forex"


def test_a_yield_moves_by_points_and_the_last_revision_counts(sessions):
    with sessions.begin() as s:
        first, second = rate("", 4.10, 2, "DGS10", "fred"), rate("", 4.90, 1, "DGS10", "fred")
        revised = rate("", 4.15, 1, "DGS10", "fred")
        first.version, second.version, revised.version = "2026-01-01", "2026-01-01", "2026-01-02"
        s.add_all([first, second, revised])
    with sessions() as s:
        x = queries.quotes(s, ["RATE:US10Y"], NOW)["RATE:US10Y"]
    assert main.quoted(x) == "4.15%" and main.moved(x) == "+0.05 points"


def test_old_prices_are_left_out_of_explore(sessions):
    with sessions.begin() as s:
        s.add_all([rate("USD", 1.4, 20), rate("USD", 1.4, 21)])
    with sessions() as s:
        assert queries.explore(s, "forex", "us", NOW) == []


def test_what_is_typed_finds_the_right_thing():
    assert instruments.find("eur/usd").code == "FX:EURUSD" and instruments.find("BTC-USD").code == "COIN:BTC" and instruments.find("vix").code == "INDEX:VIX"
    assert instruments.find("BTC") is None  # also a fund's ticker
    assert instruments.named("bitcoin").code == "COIN:BTC" and instruments.named("") is None and instruments.named("euro") is None


def test_explore_shows_one_kind_at_a_time(app):
    indices, forex, crypto = (app.get(f"/explore?type={k}").text for k in ("indices", "forex", "crypto"))
    assert "/company/SPY" in indices and "Dow 30" in indices and "/quote/VIX" in indices and "through a fund" in indices and "Top stories" in indices
    assert "/quote/EURUSD" in forex and "Bank of Canada" in forex and "Dow 30" not in forex
    assert "/crypto/BTC" in crypto and "Largest rises" in app.get("/explore?type=stocks").text
    first = app.get("/explore?market=crypto").text
    assert "/crypto/BTC" in first and re.search(r'<a href="\?type=(\w+)"', first)[1] == "crypto"
    assert "C$" in app.get("/explore?market=ca").text


def test_the_watchlist_takes_more_than_stocks_and_keeps_them_apart(app, filled):  # noqa: F811
    with filled.begin() as s:
        s.add(Asset(symbol="LINK", name="Linkage Chains", kind="CS", exchange="XNYS", first_seen_at=NOW))
    assert press(app, "/watchlist", ticker="Chainlink").headers["location"] == "/crypto/LINK"
    assert press(app, "/watchlist", ticker="gbp/usd").headers["location"] == "/quote/GBPUSD"
    assert press(app, "/watchlist", ticker="LINK").headers["location"] == "/company/LINK"
    with filled() as s:
        assert {"COIN:LINK", "FX:GBPUSD", "LINK"} <= set(s.scalars(select(Watched.ticker)))
        assert not [t for t in [*watched(s), *followed(s)] if ":" in t]
    page = app.get("/watchlist").text
    titles = re.findall(r'<h3 class="group">(\w+)</h3>', page)
    assert titles == [t for t in instruments.GROUPS.values() if t in titles] and {"Indices", "Stocks", "Futures", "Forex", "Bonds", "Crypto"} <= set(titles)
    assert "GBPUSD" in page and "LINKUSD" in page and "Remove from watchlist" in app.get("/crypto/LINK").text
    canadian = app.get("/watchlist?market=ca").text.split('class="dock"')[0]
    assert "/quote/USDCAD" in canadian and "/quote/GBPUSD" not in canadian and "/crypto/LINK" not in canadian


def test_flags(app, filled):  # noqa: F811
    def listed(path):
        return app.get(path).text.split('id="add"')[0]  # the price alerts below name companies too

    assert "/company/CELL" not in listed("/watchlist?list=flagged")
    assert press(app, "/watchlist/flag", ticker="CELL", flagged="1", to="watchlist", edit="1", list="all").headers["location"] == "/watchlist?list=all&edit=1"
    assert "/company/CELL" in listed("/watchlist?list=flagged&market=ca")  # flags are shown from every market
    press(app, "/watchlist/flag", ticker="CELL", flagged="0")
    with filled() as s:
        assert "CELL" not in queries.flagged(s)
    assert press(app, "/watchlist/flag", ticker="NOPE", flagged="1").status_code == 404
    assert press(app, "/watchlist/flag", ticker="MDWL", flagged="1", to="watchlist", list="//evil").headers["location"] == "/watchlist"


def test_an_empty_watchlist_can_start_with_the_main_markets(sessions, settings):
    with sessions.begin() as s:
        s.add(Asset(symbol="SPY", name="S&P 500 fund", kind="ETF", exchange="XNYS", first_seen_at=NOW))
    app = open_app(sessions, settings)
    assert "Start with the main markets" in app.get("/watchlist").text
    press(app, "/watchlist", start="1", to="watchlist")
    with sessions() as s:
        assert watched(s) == ["SPY"] and "COIN:BTC" in queries.watched_codes(s)  # only funds that are known
    assert "Start with the main markets" not in app.get("/watchlist").text


def test_the_price_bar_shows_what_was_looked_at_last(app):
    assert 'class="dock"' in app.get("/").text and "SPY" in app.get("/").text.split('class="dock"')[1]
    assert 'class="dock"' not in app.get("/company/NGTX").text
    assert "NGTX" in app.get("/news").text.split('class="dock"')[1]
    app.get("/company/NOPE")
    app.get("/crypto/ETH")
    assert "ETHUSD" in app.get("/news").text.split('class="dock"')[1]
    press(app, "/settings", do="bar", bar="off")
    assert 'class="dock"' not in app.get("/news").text
    press(app, "/settings", do="bar", bar="on")
    app.cookies.clear()
    app.cookies.set("last", "<b>")
    assert "SPY" in app.get("/news").text.split('class="dock"')[1]


def test_dark_mode_is_switched_on_and_off(app):
    assert "data-look" not in app.get("/").text  # follows the device
    assert press(app, "/settings", do="look", look="dark").headers["location"] == "/settings"
    assert '<html lang="en" data-look="dark">' in app.get("/news").text and 'data-look="dark"' in app.get("/nowhere").text
    press(app, "/settings", do="bar", bar="off")  # the other choice leaves it alone
    press(app, "/settings", do="look", look="nonsense")
    assert 'data-look="dark"' in app.get("/").text
    press(app, "/settings", do="look", look="light")
    assert 'data-look="light"' in app.get("/").text
    press(app, "/settings", do="look", look="")
    assert "data-look" not in app.get("/").text
    assert app.post("/settings", data={"do": "look", "look": "dark"}, headers={"origin": "http://evil.example"}).status_code == 403


def test_search_finds_pairs_and_coins(app):
    assert {"ticker": "EURUSD", "name": "Euro / US dollar", "href": "/quote/EURUSD"} in app.get("/search.json?q=eur").json()
    assert app.get("/search?q=EUR/USD").headers["location"] == "/quote/EURUSD"
    assert app.get("/quote/BTCUSD").status_code == 404 and app.get("/quote/NOPE").status_code == 404
