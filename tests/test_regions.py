"""Asia, emerging markets and crypto: the list, what belongs to a market, and their side of the app on sample data."""

import json
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import reply
from sqlalchemy import select

from deskapp import fear, queries
from tradingdesk import canada, regions
from tradingdesk.collectors.crypto import COINS
from tradingdesk.collectors.world import ECONOMIES
from tradingdesk.tables import Evidence, Question, Triage, Watched

from test_ask import Turns, ask_and_wait, filled, open_app, press, says  # noqa: F401
from test_canada import us_bar, weekdays

NOW = datetime.now(UTC)
MARKETS = ("asia", "emerging", "crypto")


# --- the list


def test_the_list_is_sound():
    everything = regions.everything()
    assert len(everything) > 200 and all(x.fund or x.industry in queries.INDUSTRIES for x in everything.values())
    assert {x.country for x in everything.values()} <= {p for places in regions.PLACES.values() for p in places}
    assert {x.coin for x in everything.values()} - {None} <= set(COINS) and all(x.fund for x in everything.values() if x.coin)
    for market in MARKETS:
        assert all(regions.belongs(t, market) for t in regions.HEADLINE[market])
    assert set(regions.TORONTO_FUNDS) <= set(COINS) and all(canada.find(s).fund for some in regions.TORONTO_FUNDS.values() for s in some)
    for country in regions.COUNTRIES["asia"]:  # its first line stands for the country
        first = next(x for x in everything.values() if x.country == country)
        assert first.fund, country


def test_a_country_can_be_in_two_markets():
    assert regions.belongs("TSM", "asia") and regions.belongs("TSM", "emerging") and not regions.belongs("TSM", "crypto")
    assert regions.belongs("TM", "asia") and not regions.belongs("TM", "emerging") and not regions.belongs("MELI", "asia") and not regions.belongs("AAPL", "asia")


@pytest.mark.parametrize("market, title, there", [
    ("asia", "Japan's exports rise", True), ("asia", "Stocks in Hong Kong fall", True), ("asia", "Indiana opens a plant", False), ("asia", "Fine china is back in fashion", False),
    ("emerging", "Brazilian miners gain", True), ("emerging", "New Mexico approves a mine", False), ("emerging", "Mexico approves a mine", True), ("emerging", "Turkey recall widens", False),
    ("emerging", "Japan's exports rise", False), ("crypto", "Bitcoin slips", True), ("crypto", "Rules for cryptocurrencies", True), ("crypto", "Solar demand rises", False)])
def test_headlines_place_a_story(sessions, market, title, there):
    with sessions.begin() as s:
        s.add(Evidence(source="sample", kind="news", external_id="1", title=title, text=title, tickers=[], first_seen_at=NOW, content_hash="x"))
    with sessions() as s:
        assert bool(queries.news(s, datetime.now(UTC), region=market)) == there


@pytest.mark.parametrize("question, asked", [
    ("What about Asian stocks?", {"asia"}), ("Which stocks look best? (About emerging markets)", {"emerging"}), ("Is Taiwan risky?", {"asia"}),
    ("Should I buy bitcoin?", {"crypto"}), ("Which crypto funds in Brazil?", {"crypto", "emerging"}), ("Which banks look best?", set())])
def test_a_question_names_its_markets(question, asked):
    assert {m for m, words in regions.ASKED.items() if words.search(question)} == asked


# --- figures


def test_moves_of_a_market_and_its_countries(sessions):
    days = weekdays(21)
    with sessions.begin() as s:
        for symbol, last in (("EWJ", 110), ("MCHI", 90), ("FXI", 150), ("TSM", 105), ("AAPL", 200)):
            s.add_all(us_bar(symbol, d, last if d == days[-1] else 100) for d in days)
        s.add_all(us_bar("INFY", d, 20) for d in weekdays(3, before=30))  # too old
    with sessions() as s:
        now = datetime.now(UTC)
        asia, emerging = (queries.region_stocks(s, m, now) for m in ("asia", "emerging"))
    assert {x.ticker for x in asia} == {"EWJ", "MCHI", "FXI", "TSM"} and {x.ticker for x in emerging} == {"MCHI", "FXI", "TSM"}
    assert [(c.name, c.ticker, pytest.approx(c.month)) for c in queries.region_places("asia", asia)] == [("Japan", "EWJ", .1), ("China", "MCHI", -.1)]


def test_the_fear_score_names_its_members():
    days = [(date(2026, 1, 1) + timedelta(days=i), 100 + i % 7 + i / 10) for i in range(300)]
    found = fear.from_prices(days[-1][0], days, [days] * 10, "Bitcoin's prices", "coins")
    assert found.score is not None and "of 10 coins" in found.parts[2].text and found.parts[2].name == "Coins taking part"


def test_a_brokers_line_finds_its_coin():
    assert [queries._coin(t) for t in ("BTC", "eth-usd", "SOL.CAD", "PEPE")] == ["BTC", "ETH", "SOL", None]


def test_every_country_shown_has_figures_or_none_exist():
    named = {c for places in regions.COUNTRIES.values() for c in places}
    assert named - set(ECONOMIES) == {"Taiwan", "Uruguay", "Panama", "Kazakhstan"}  # the World Bank has none of Taiwan


# --- the app


def test_home_of_every_market(filled, settings):
    app = open_app(filled, settings, demo=True)
    pages = {m: app.get(f"/?market={m}").text for m in MARKETS}
    for market, page in pages.items():
        buttons, parts = re.findall(r'<a href="#(part-\w+)"', page), re.findall(r'<div class="part[^"]*" id="(part-\w+)"', page)
        assert buttons == parts and len(parts) == len(set(parts)) and {"part-today", "part-news", "part-views", "part-own", "part-watch"} <= set(parts)
        assert 'class="pair"' in page and "How the news leans" in page and "Fear and greed" in page and "from canada" in page.lower()
        assert "Meadowell" not in page and "Lakeman" not in page
    assert "Taoyuan Chip Works" in pages["asia"] and "Rio Verde" not in pages["asia"] and "Taoyuan Chip Works" in pages["emerging"] and "Kitano" not in pages["emerging"]
    assert "Coin Harbor" in pages["crypto"] and "/crypto/BTC" in pages["crypto"] and "/crypto/ETH" in pages["crypto"][pages["crypto"].index('id="part-own"'):]
    bearish = app.get("/?market=crypto&news=bearish").text
    assert "stablecoins" in bearish and "Coin Harbor wins" not in bearish[bearish.index('id="stories"'):bearish.index('id="part-views"')]


def test_the_switch_reaches_the_other_pages(filled, settings):
    app = open_app(filled, settings, demo=True)
    app.get("/?market=asia")
    pages = {path: app.get(path).text for path in ("/markets", "/watchlist", "/screener", "/news", "/forecasts", "/ask")}
    assert "Countries in the past month" in pages["/markets"] and "Hanbit Memory" in pages["/markets"] and "Karoo" not in pages["/markets"]
    assert "Taoyuan" in pages["/watchlist"] and "Rio Verde" not in pages["/watchlist"] and "No forecast is about an Asian company" in pages["/forecasts"]
    assert "Kitano wins" in pages["/news"] and "Hashmere" not in pages["/news"] and "Asian stocks by their figures" in pages["/screener"]
    assert "About Asian stocks" in pages["/ask"] and "Which Chinese stocks" in pages["/ask"]
    results = app.get("/screener?month_min=-90").text
    assert "Taoyuan" in results and "Northgrid" not in results and "Karoo" not in results


def test_a_company_page_leads_to_its_markets(filled, settings):
    app = open_app(filled, settings, demo=True)
    app.get("/?market=asia")
    page = app.get("/company/TWCS").text
    assert re.search(r'href="/company/TWCS\?market=asia" aria-current', page) and "/company/TWCS?market=emerging" in page and 'href="/?market=crypto"' in page
    assert re.search(r'href="/company/NGTX\?market=us" aria-current', app.get("/company/NGTX").text)


def test_a_coin_has_a_page(filled, settings):
    app = open_app(filled, settings, demo=True)
    page = app.get("/crypto/btc?range=1y").text
    assert "Bitcoin" in page and "/company/IBIT" in page and "Hashmere switches off" in page and "Coin Harbor" not in page and "Yearly swings" in page
    assert "$0." in app.get("/crypto/DOGE").text and app.get("/crypto/PEPE").status_code == 404


def test_the_markets_work_before_anything_is_collected(sessions, settings):
    app = open_app(sessions, settings)
    for market in MARKETS:
        for path in ("/", "/markets", "/watchlist", "/screener", "/news", "/forecasts", "/ask"):
            assert app.get(f"{path}?market={market}").status_code == 200, (market, path)
    assert "No prices collected" in app.get("/crypto/BTC").text and "Fidelity Advantage" in app.get("/crypto/BTC").text


def test_a_question_about_a_market(filled, settings):
    def judges(shown):
        return reply(json.dumps({"look_up": [], "answer": [{"text": "Buy one.", "records": ["asian_stocks"], "claims": []}], "views": [
            {"ticker": "TWCS", "call": "buy", "sure": "high", "months": 6, "why": [{"text": "Orders.", "records": [], "claims": []}], "against": [], "changes_if": "News."}]}))

    claude = Turns(says(look_up=[("company", "TWCS")]), judges)
    app = open_app(filled, settings, claude)
    page = app.get(ask_and_wait(app, "What should I buy?", about="asia")).text
    first, then = (x["inputs"] for x in claude.shown)
    assert first["question"] == "What should I buy? (About Asian stocks)" and "canadian_stocks" not in first["records"] and "crypto_market" not in first["records"]
    listed = first["records"]["asian_stocks"]
    assert "TWCS" in {x["ticker"] for x in listed["listings"]} and "RIOV" not in {x["ticker"] for x in listed["listings"]} and listed["countries_past_month_pct"]["Japan"] is not None
    assert then["records"]["company: TWCS"]["price_usd"] and "Taoyuan" in page
    with filled() as s:
        assert s.scalars(select(Question).order_by(Question.id.desc())).first().answer["views"][0]["currency"] == "USD"
        assert queries.latest_views(s, datetime.now(UTC), lambda t: regions.belongs(t, "asia"))[0].call == "buy"


def test_a_question_about_crypto_shows_the_coins(filled, settings):
    claude = Turns(says(("Ok.", [], [])))
    app = open_app(filled, settings, claude)
    ask_and_wait(app, "How is it going?", about="crypto")
    market = claude.shown[0]["inputs"]["records"]["crypto_market"]
    assert {"Bitcoin", "Ethereum"} <= {c["coin"] for c in market["coins"]} and "a fund that holds Bitcoin" in {x["is"] for x in market["listings"]}


def test_following_from_a_market(filled, settings):
    app = open_app(filled, settings)
    app.get("/?market=emerging")
    press(app, "/watchlist", ticker="karo", to="watchlist")
    with filled() as s:
        assert "KARO" in set(s.scalars(select(Watched.ticker)))
    assert "Karoo Gold" in app.get("/watchlist").text and "Karoo Gold" not in app.get("/watchlist?market=asia").text
