"""Canadian stocks: their collectors with stand-in replies, and the Canadian side of the app on sample data."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from conftest import reply
from pydantic import SecretStr
from sqlalchemy import select

from deskapp import brief, queries, views
from tradingdesk import canada, macro, research, signals, triage
from tradingdesk.breaking import waiting
from tradingdesk.collectors.base import new_york
from tradingdesk.collectors.canada import ESTIMATED, REAL, headline_of, reported
from tradingdesk.evidence import add_evidence
from tradingdesk.tables import AgentRun, Asset, Bar, Evidence, HoldingsImport, Observation, Question, StrategyRun, Triage, Watched
from tradingdesk.triage import waiting as triage_waiting
from tradingdesk.watching import followed, held_rows

from test_ask import Turns, ask_and_wait, filled, open_app, press, says  # noqa: F401
from test_collectors import Web, collect, env, web  # noqa: F401

NOW = datetime.now(UTC)
LIST = ["symbol,name,us,industry", "RY,Royal Bank of Canada,RY,financials", "CSU,Constellation Software,,technology",
        "T,Telus,TU,communication", "XIU,Toronto 60 fund,,fund"]


@pytest.fixture
def few():
    canada.invent(canada.read(LIST))


def now():
    """The moment of the check. What a collector just saved is newer than NOW."""
    return datetime.now(UTC)


def weekdays(count, before=0):
    """The last weekdays before today, the oldest first."""
    found, day = [], NOW.date() - timedelta(days=1 + before)
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day)
        day -= timedelta(days=1)
    return found[::-1]


def us_bar(symbol, day, close, volume=10.0):
    return Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=close, high=close, low=close, close=close, volume=volume, first_seen_at=NOW)


def rate(day, value):
    return Observation(source="bank_of_canada", series="cad_per", entity="USD", period_start=day, period_end=day, value=value, first_seen_at=NOW)


def bars(sessions, symbol):
    with sessions() as s:
        return s.execute(select(Bar.feed, Bar.close).where(Bar.symbol == symbol).order_by(Bar.start)).all()


# --- the list


def test_the_list_of_companies_is_sound():
    everything = canada.listings()
    us = [x.us for x in everything.values() if x.us]
    assert len(everything) > 200 and len(us) == len(set(us)) and all(s.endswith(".TO") for s in everything)
    assert all(x.fund or x.industry in queries.INDUSTRIES for x in everything.values())
    assert canada.INDEX_FUND in everything and canada.find("RY.TO").us == "RY" and canada.of_us("CNI").symbol == "CNR.TO"


def test_a_symbol_is_followed_into_the_other_market(few):
    assert canada.in_market("T.TO", "us") == "TU" and canada.in_market("TU", "ca") == "T.TO"
    assert canada.in_market("CSU.TO", "us") is None and canada.in_market("AAPL", "ca") is None and canada.in_market("RY.TO", "ca") == "RY.TO"


def test_a_holding_belongs_to_its_toronto_listing(few):
    def row(ticker, name="", currency="CAD", exchange="", kind="stock"):
        found = canada.held_as(dict(ticker=ticker, name=name, currency=currency, exchange=exchange, kind=kind))
        return found and found.symbol

    assert row("RY", "Royal Bank of Canada") == "RY.TO" and row("T", "TELUS Corp") == "T.TO" and row("RY", exchange="TSX") == "RY.TO"
    assert row("RY", currency="USD") is None and row("T", "Tamarack Mines") is None and row("RY", exchange="TSXV") is None and row("RY", kind="option") is None


# --- collectors


def test_prices_are_estimated_from_the_us_listing(sessions, settings, env, web, few):
    a, b, c = weekdays(3)
    with sessions.begin() as s:
        s.add_all([us_bar("RY", a, 100), us_bar("RY", b, 102), us_bar("RY", c, 51), rate(a, 1.4), rate(b, 1.5)])  # no rate yet for the last day
        s.add(Observation(source="massive", series="split", entity="RY", period_start=c, period_end=c, value=2, first_seen_at=NOW))
    collect(sessions, settings, env, web, "canadian_prices")
    assert bars(sessions, "RY.TO") == [(ESTIMATED, 140), (ESTIMATED, pytest.approx(153))] and not bars(sessions, "CSU.TO")
    with sessions.begin() as s:
        s.add(rate(c, 1.5))
    collect(sessions, settings, env, web, "canadian_prices")
    collect(sessions, settings, env, web, "canadian_prices")  # adds nothing twice
    with sessions() as s:
        assert [round(v, 2) for _, v in queries.history(s, ["RY.TO"], a, now())["RY.TO"]] == [70, 76.5, 76.5]
        assert s.scalar(select(Asset.id).where(Asset.symbol == "RY.TO")) is None
    assert not web.requests


def test_prices_from_toronto_replace_the_estimates_within_the_plan(sessions, settings, env, web, few):
    days = weekdays(3)
    with sessions.begin() as s:
        s.add_all([us_bar("RY", days[0], 100), rate(days[0], 1.4), Watched(ticker="RY.TO", added_at=NOW)])
    env.eodhd_api_key, settings.canada.eodhd_calls_per_day = SecretStr("s3cret"), 4

    def eod(*closes, adjusted=None):
        return httpx.Response(200, json=[dict(date=d.isoformat(), open=c, high=c, low=c, close=c, adjusted_close=a, volume=5) for d, c, a in zip(days, closes, adjusted or closes)])

    web.add("/eod/RY.TO", eod(150, 75, 76, adjusted=(75, 75, 76)))
    web.add("/splits/RY.TO", httpx.Response(200, json=[{"date": days[1].isoformat(), "split": "2.000000/1.000000"}]))
    web.add("/eod/XIU.TO", eod(40, 41, 42))
    web.add("/eod/CSU.TO", eod(4000, 4100, 4200))
    run = collect(sessions, settings, env, web, "canadian_prices")
    # The watched stock with its split, then the index fund. The fourth call isn't enough for one more.
    assert [r.url.path.rsplit("/", 2)[1:] for r in web.requests] == [["eod", "RY.TO"], ["splits", "RY.TO"], ["eod", "XIU.TO"]]
    assert {f for f, _ in bars(sessions, "RY.TO")} == {REAL} and not bars(sessions, "CSU.TO")
    with sessions() as s:
        assert [v for _, v in queries.history(s, ["RY.TO"], days[0], now())["RY.TO"]] == [75, 75, 76]
    collect(sessions, settings, env, web, "canadian_prices")
    assert len(web.requests) == 3 and "s3cret" not in str(run.error)
    assert {f for f, _ in bars(sessions, "RY.TO")} == {REAL}


def filing(form="10", end="2026-09-30", value=1, **more):
    return dict(accn=form, end=end, filed="2026-11-15", val=value) | more


def test_accounts_come_from_the_standard_in_use():
    old = {"NetIncomeLoss": {"units": {"USD": [filing(end="2023-12-31", start="2023-01-01")]}}}
    new = {"Revenue": {"units": {"CAD": [filing(end="2024-12-31", start="2024-01-01")]}},
           "RevenueFromContractsWithCustomers": {"units": {"CAD": [filing(start="2026-07-01", value=9)]}},
           "ProfitLoss": {"units": {"CAD": [filing(start="2026-07-01", value=2)]}}}
    assert [(n, u, f["val"]) for n, u, f in reported({"us-gaap": old, "ifrs-full": new})] == [("Revenues", "CAD", 9), ("NetIncomeLoss", "CAD", 2)]


def test_accounts_and_ratios_in_the_currency_of_the_reports(sessions, settings, env, web, few):
    year = NOW.year - 1 if NOW.month > 3 else NOW.year - 2
    facts = {"us-gaap": {"Revenues": {"units": {"USD": [filing(start=f"{year}-01-01", end=f"{year}-12-31", value=1000, filed=f"{year + 1}-02-10")]}},
                         "NetIncomeLoss": {"units": {"USD": [filing(start=f"{year}-01-01", end=f"{year}-12-31", value=100, filed=f"{year + 1}-02-10")]}}},
             "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [filing(end=f"{year}-12-31", value=20, filed=f"{year + 1}-02-10")]}}}}
    web.add("company_tickers.json", {"0": {"cik_str": 1, "ticker": "RY", "title": "Royal"}})
    web.add("companyfacts/CIK0000000001", {"facts": facts})
    assert "TU" in collect(sessions, settings, env, web, "canadian_accounts").error
    day = weekdays(1)[0]
    with sessions.begin() as s:
        s.add_all([us_bar("RY", day, 100), rate(day, 1.5)])
    collect(sessions, settings, env, web, "canadian_prices")
    with sessions() as s:
        c = queries.accounts(s, "RY.TO", now(), yearly=True)
        assert (c.reports_in, c.value) == ("USD", pytest.approx(3000))  # 20 shares at C$150
        found = queries.canadian_stocks(s, now())[0]
        if c.ratios.until:  # else the report is too old by now
            assert c.ratios.price_to_profit == pytest.approx(20) == found.price_to_profit
        assert found.estimated and queries.accounts(s, "CSU.TO", now(), yearly=True).in_us is False


RELEASE = "NEWS RELEASE\nRoyal Bank of Canada raises its dividend by 6%\nTORONTO, December 3, 2026 - Royal Bank of Canada (TSX: RY) today announced a higher dividend.\n"


def test_press_releases_are_kept_away_from_the_daily_research(sessions, settings, env, web, few):
    at = (NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    web.add("company_tickers.json", {"0": {"cik_str": 1, "ticker": "RY", "title": "Royal"}})
    web.add("submissions/CIK0000000001", {"filings": {"recent": {"form": ["6-K", "40-F"], "accessionNumber": ["a-1", "a-2"], "acceptanceDateTime": [at, at]}}})
    web.add("/a-1.txt", f"<DOCUMENT><TYPE>6-K<TEXT>cover</TEXT></DOCUMENT><DOCUMENT><TYPE>EX-99.1<TEXT><html><p>{RELEASE.replace(chr(10), '</p><p>')}</p></html></TEXT></DOCUMENT>")
    collect(sessions, settings, env, web, "canadian_filings")
    collect(sessions, settings, env, web, "canadian_filings")
    with sessions() as s:
        found = s.scalars(select(Evidence)).one()
        assert found.title == "Royal Bank of Canada raises its dividend by 6%" and found.tickers == ["RY", "RY.TO"]
        assert [n.title for n in queries.news(s, now(), ticker="RY.TO")] == [n.title for n in queries.news(s, now(), canadian=True)] == [found.title]
        assert not queries.news(s, now(), canadian=False) and not waiting(s, settings, now())
        assert triage_waiting(s, settings, now()) == [found.id]  # marked for the app


def test_only_press_releases_have_a_headline():
    assert headline_of(RELEASE) == "Royal Bank of Canada raises its dividend by 6%"
    assert headline_of("NEWS RELEASE\nManagement's discussion and analysis\nFor the quarter") is None and headline_of("Credit agreement between two banks") is None


def test_canadas_economy(sessions, settings, env, web):
    today = NOW.date()
    first = today.replace(day=1)
    rows_ = [dict(d=(today - timedelta(days=d)).isoformat(), V39079={"v": v}) for d, v in ((1, "2.25"), (30, "2.25"), (60, "2.50"))]
    rows_ += [dict(d=first.replace(year=first.year - back).isoformat(), V41690973={"v": v}) for back, v in ((0, "102"), (1, "100"))]
    web.add("valet/observations", {"observations": rows_})
    collect(sessions, settings, env, web, "canadian_economy")
    with sessions() as s:
        shown = {f.name: f for f in queries.canadian_economy(s, now())}
        assert shown["Bank of Canada's interest rate"].value == "2.25%" and "was 2.50%" in shown["Bank of Canada's interest rate"].note
        assert shown["Consumer prices"].value == "+2.0%" and "Banks' prime rate" not in shown
        assert not queries.canadian_economy(s, now() + timedelta(days=200))  # old figures are left out


# --- the app


def test_the_switch_is_remembered_and_splits_the_pages(filled, settings):
    app = open_app(filled, settings, demo=True)
    assert "Lakeman Oil" not in app.get("/").text and "Lakeman Oil" not in app.get("/watchlist").text
    canadian = app.get("/?market=ca").text
    assert "Lakeman Oil" in canadian and "Stay away" in canadian and "place these trades yourself" in canadian
    pages = {path: app.get(path).text for path in ("/", "/markets", "/watchlist", "/screener", "/news", "/forecasts", "/ask")}
    assert "Canadian markets" in pages["/markets"] and "Maple Harbour" in pages["/watchlist"] and "Meadowell" not in pages["/watchlist"]
    assert "Toronto-listed" in pages["/screener"] and "Havelock Cable" in pages["/forecasts"] and "Brasswell" not in pages["/forecasts"]
    assert "S&amp;P/TSX 60" in pages["/ask"] and "Lighterage" not in pages["/ask"].split("Earlier questions")[0]
    assert "The news leans" in app.get("/?market=us").text and "The news leans" in app.get("/?market=nonsense").text


def test_marks_of_canadian_releases_stay_out_of_the_research(sessions, settings):
    with sessions.begin() as s:
        run = AgentRun(agent="triage", prompt_version="v", model="m", as_of=NOW, inputs={}, input_evidence_ids=[], cost_usd=0, status="succeeded")
        s.add(run)
        s.flush()
        for source in ("canadian_filings", "wire"):
            item, _ = add_evidence(s, source=source, kind="filing", external_id=source, title=f"From {source}", text=source, first_seen_at=NOW - timedelta(hours=5), tickers=["RY"])
            s.add(Triage(run_id=run.id, evidence_id=item, seen_at=NOW, topics=[source], tickers=["RY" if source == "wire" else "TD"], rejected_tickers=[], event_type="other",
                         real_world_action=True, relevance=3, manipulation_risk="low", sentiment="bullish", industry="financials"))
    with sessions() as s:
        wire = s.scalars(select(Evidence.id).where(Evidence.source == "wire")).all()
        assert macro.top_evidence(s, settings, NOW - timedelta(days=1), NOW) == wire and research.about(s, settings, "TD", NOW) == []
        assert {t for m in signals._mentions(s, settings.signals, NOW) for t in m.topics} == {"wire"}
        assert "canadian_filings" not in triage.known_topics(s, settings, NOW) and "TD" not in triage.followed_tickers(s, settings, NOW)[len(settings.watchlist):]
        since = NOW - timedelta(days=1)
        assert [i.title for i in brief.stories(s, NOW, since)] == ["From wire"] and len(brief.stories(s, NOW, since, queries.in_country(True))) == 2


def test_the_canadian_home_reads_the_news_like_the_us_one(filled, settings):
    app = open_app(filled, settings, demo=True)
    page = app.get("/?market=ca").text
    assert "Canadian news leans bullish" in page and "stories this week" in page and "What is behind the score" in page
    watch = page[page.index('id="part-stocks"'):page.index('id="part-own"')]
    assert "/company/HVLC.TO" in watch and "Its US listing is forecast to beat" in watch and "You own it" in watch and "C$" in watch and 'href="/company/HVLC"' not in watch
    bearish = app.get("/?news=bearish").text
    news = bearish[bearish.index('id="stories"'):bearish.index('id="part-stocks"')]
    assert "Lakeman Oil cuts" in news and "tone bullish" not in news
    assert "Lakeman Oil cuts" not in app.get("/?market=us").text


def test_stories_get_the_symbols_of_toronto(few):
    story = SimpleNamespace(title="Constellation Software buys a rival of Royal", tickers=["RY", "AAPL"])
    found, = brief.as_listed([story], {"RY": "RY.TO"}, {"Constellation Software": "CSU.TO"})
    assert found.tickers == ["RY.TO", "AAPL", "CSU.TO"] and story.tickers == ["RY", "AAPL"]


def test_a_quiet_spell_is_read_by_the_week():
    items = [SimpleNamespace(seen=NOW - timedelta(days=d), sentiment="bullish") for d in (1, 5, 6)]
    assert [len(x) if isinstance(x, list) else x for x in brief.recent(items, NOW, week_if_few=True)] == [3, 7] and brief.recent(items, NOW)[1] == 3


def test_every_section_of_home_has_a_button(filled, settings):
    app = open_app(filled, settings, demo=True)
    for market in ("us", "ca"):
        page = app.get(f"/?market={market}").text
        buttons, parts = re.findall(r'<a href="#(part-\w+)"', page), re.findall(r'<div class="part[^"]*" id="(part-\w+)"', page)
        assert buttons == parts and len(parts) == len(set(parts)) == {"us": 8, "ca": 10}[market] and {"part-news", "part-own", "part-watch"} <= set(parts)
        own = page[page.index('id="part-own"'):page.index('id="part-watch"')]
        assert ("/company/MAPL.TO" in own) == (market == "ca") and ("/company/SPY" in own) == (market == "us")


def test_home_works_before_anything_is_collected(sessions, settings):
    app = open_app(sessions, settings)
    assert "No US stocks yet" in app.get("/").text and "No confirmed breaking news" in app.get("/").text
    canadian = app.get("/?market=ca").text
    assert "No Canadian stocks yet" in canadian and "No recent prices yet" in canadian and "No known dates" in canadian


def test_a_company_page_names_its_currency_and_other_listing(filled, settings):
    app = open_app(filled, settings, demo=True)
    here, there = app.get("/company/HVLC.TO").text, app.get("/company/HVLC").text
    assert "C$" in here and "close estimate" in here and "/company/HVLC?market=us" in here and "/options" not in here
    assert "C$" not in there and "/company/HVLC.TO?market=ca" in there
    assert app.get("/company/HVLC.TO/options").status_code == 404 and "sedarplus" in app.get("/company/MAPL.TO/financials").text
    assert "US$" in app.get("/company/HVLC.TO/financials").text and "C$" in app.get("/company/MAPL.TO/outlook").text
    assert "Toronto has no" not in here and app.get("/company/NONE.TO").status_code == 404


def test_search_puts_the_chosen_market_first(filled, settings):
    app = open_app(filled, settings, demo=True)
    assert app.get("/search?q=hvlc").headers["location"].endswith("/company/HVLC")
    assert app.get("/search?q=hvlc.to").headers["location"].endswith("/company/HVLC.TO")
    assert app.get("/search?q=hvlc&market=ca").headers["location"].endswith("/company/HVLC.TO")
    assert [r["ticker"] for r in app.get("/search.json?q=havelock").json()] == ["HVLC.TO", "HVLC"]
    with filled() as s:
        assert [r.ticker for r in queries.search(s, "%", first="ca")] == []


def test_following_alerts_and_strategies_keep_the_markets_apart(filled, settings):
    app = open_app(filled, settings)
    app.get("/?market=ca")
    press(app, "/watchlist", ticker="ngtx", to="watchlist")
    press(app, "/watchlist", ticker="Lakeman")
    with filled() as s:
        assert {"NGTX.TO", "LKMN.TO"} <= set(s.scalars(select(Watched.ticker)))
        ours = followed(s)
        assert "NGTX" in ours and "HVLC" in ours and not any(t.endswith(".TO") for t in ours)
    assert press(app, "/alerts", ticker="LKMN.TO", price="C$11.50").status_code == 303
    assert "Rises to C$11.50" in app.get("/company/LKMN.TO").text
    mixed = press(app, "/strategies", name="x", code="def decide(day, s):\n    return 1", tickers="MAPL.TO, SPY", money="", period="all", do="test")
    assert mixed.status_code == 400 and "different dollars" in mixed.text
    with filled() as s:
        assert not s.scalars(select(StrategyRun).where(StrategyRun.tickers.contains(["MAPL.TO"]))).all()


def test_old_imports_find_their_toronto_listing(filled):
    with filled.begin() as s:
        file = s.scalars(select(HoldingsImport).where(HoldingsImport.name == "Questrade")).one()
        file.rows = [r | {"listed": None, "same": False} for r in file.rows]
    with filled() as s:
        assert "CNTR.TO" in {r["listed"] for _, r in held_rows(s)}
        held = next(r for r in queries.holdings(s, "CAD", NOW).rows if r.ticker == "CNTR")
        assert held.shown == pytest.approx(24 * queries.last_close(s, "CNTR.TO", NOW))


def test_a_view_on_a_canadian_stock(filled, settings):
    def judges(shown):
        return reply(json.dumps({"look_up": [], "answer": [{"text": "Keep both.", "records": ["canadian_stocks"], "claims": []}], "views": [
            {"ticker": t, "call": "buy", "sure": "high", "months": 6, "why": [{"text": "Orders.", "records": [], "claims": []}], "against": [], "changes_if": "News."}
            for t in ("HVLC.TO", "MAPL.TO", "HVLC")]}))

    claude = Turns(says(look_up=[("company", "havelock"), ("company", "MAPL.TO")]), judges)
    app = open_app(filled, settings, claude)
    page = app.get(ask_and_wait(app, "What should I buy?", canadian="1")).text
    first, then = (x["inputs"] for x in claude.shown)
    assert first["question"] == "What should I buy? (About Canadian stocks)"
    assert {"MAPL.TO", "HVLC.TO"} <= {x["ticker"] for x in first["records"]["canadian_stocks"]["stocks"]} and first["records"]["canadian_economy"]
    cable, bank = then["records"]["company: HVLC.TO"], then["records"]["company: MAPL.TO"]
    assert cable["price_cad"] and "price_usd" not in cable and cable["price_is_estimated"] and cable["accounts_of_the_past_year"]["sales_usd"]
    assert "accounts" in bank["not_collected"] and not bank["price_is_estimated"] and bank["you_own"]
    with filled() as s:
        given = s.scalars(select(Question).order_by(Question.id.desc())).first().answer
    assert [(v["ticker"], v["currency"], v["sure"]) for v in given["views"]] == [("HVLC.TO", "CAD", "medium"), ("MAPL.TO", "CAD", "medium")]
    assert any("Check the price in Toronto" in w for w in given["views"][0]["warnings"]) and "HVLC, because Claude" in page and "C$" in page


def test_a_question_about_the_us_stays_as_it_was(filled, settings):
    claude = Turns(says(("Ok.", [], [])))
    app = open_app(filled, settings, claude)
    ask_and_wait(app, "What should I buy?")
    assert "canadian_stocks" not in claude.shown[0]["inputs"]["records"]


def test_canadian_calls_are_compared_with_the_canadian_market(filled):
    with filled() as s:
        ours, theirs = queries.past_views(s, NOW, canadian=True), queries.past_views(s, NOW)
        assert {p.ticker for p in ours} == {"TKNA.TO"} and ours[0].against == "S&P/TSX 60"
        assert {p.ticker for p in theirs} == {"NGTX", "LGHT"} and theirs[0].against == "S&P 500"


def test_the_index_falls_back_to_the_us_fund(sessions, few):
    a, b = weekdays(2)
    with sessions.begin() as s:
        s.add_all([us_bar("EWC", a, 40), us_bar("EWC", b, 40), rate(a, 1.4), rate(b, 1.54)])
    with sessions() as s:
        index = queries.canadian_index_now(s, NOW)
        assert (index.ticker, index.name, index.day) == ("EWC", "Canadian stocks", pytest.approx(.1))


def test_old_answers_without_a_currency_are_dollars():
    assert views.price_of({"price_usd": 5.0}) == (5.0, "USD") and views.price_of({"price_cad": None}) == (None, "CAD")
    assert "no price" in views.refused({"price_cad": None, "price_day": "2026-12-24"}, "A.TO", date(2026, 12, 28))
