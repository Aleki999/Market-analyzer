"""Takeovers, investments other than stocks, and predictions."""

import math
import random
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as Item

import pytest

from deskapp import alternatives, deals, predictions
from tradingdesk.http import SourceError

from test_app import filled, open_app  # noqa: F401

NOON = datetime(2026, 12, 20, 12, tzinfo=UTC)


def filing(number, form, day, *parties):
    return Item(accession=f"0000000001-26-{number:06}", form=form, filed_at=NOON + timedelta(days=day), parties=[
        {"cik": cik, "name": f"Company {cik}", "ticker": f"T{cik}" if cik < 10 else None, "about": about, "shell": cik == 99} for cik, about in parties])


def test_filings_of_one_deal_are_put_together():
    found = deals.group([
        filing(1, "425", 0, (1, True), (2, False)), filing(2, "S-4/A", 3, (2, True)), filing(3, "DEFM14A", 5, (1, True)),
        filing(4, "425", 1, (3, True), (4, False)), filing(5, "425", 2, (3, True), (5, False)), filing(6, "PREM14A", 2, (3, True)),  # which of the two is unclear
        filing(7, "S-4", 4, (6, True)),  # may be an exchange of bonds
        filing(8, "425", 4, (99, True), (12, False))])
    assert [([c.name for c in d.companies], d.count, d.rank) for d in found] == [
        (["Company 1", "Company 2"], 3, 4), (["Company 99", "Company 12"], 1, 1), (["Company 3", "Company 5"], 1, 1),
        (["Company 3"], 1, 3), (["Company 3", "Company 4"], 1, 1)]
    assert found[0].last == NOON + timedelta(days=5) and found[1].shell and not found[0].shell
    assert found[0].url.endswith("/data/1/000000000126000003/0000000001-26-000003-index.htm")
    assert deals.company("UMB FINANCIAL CORP") == "UMB Financial Corp" and deals.company("Lumentum Holdings Inc.") == "Lumentum Holdings Inc."


def test_what_a_price_says_about_an_offer():
    r = deals.reading(48, 50, 40, 365)
    assert (r.gain, r.yearly, r.lose, r.chance) == tuple(map(pytest.approx, (2 / 48, 2 / 48, -8 / 48, .8)))
    assert deals.reading(51, 50, 40, 100).chance is None and deals.reading(48, 50, 55, 100).chance is None
    assert deals.reading(1, 100000, .5, 1).yearly is None


def test_measures_of_other_investments():
    rng, start = random.Random(3), date(2026, 1, 1)
    days = [start + timedelta(days=i) for i in range(200)]
    stocks, coin = [], []
    a = b = 100.0
    for i, day in enumerate(days):
        move = rng.gauss(0, .01)
        a, b = a * math.exp(move), b * math.exp(2 * move)
        coin.append((day, b))
        if day.weekday() < 5:
            stocks.append((day, a))
    m = alternatives.measure("X", "X", coin, stocks, days[-1], 365)
    assert m.link == pytest.approx(1) and m.words == "moves mostly with stocks" and m.year is None
    assert m.swings == pytest.approx(.02 * math.sqrt(365), rel=.2) and m.month == pytest.approx(coin[-1][1] / coin[-31][1] - 1)
    assert alternatives.measure("X", "X", coin, stocks[:20], days[-1], 365).link is None
    assert alternatives.measure("X", "X", coin, stocks, days[-1] + timedelta(days=8), 365) is None  # too old


def market(chance, title="", **more):
    return {"groupItemTitle": title, "outcomes": '["Yes", "No"]', "outcomePrices": f'["{chance}", "{1 - chance}"]', "active": True, "closed": False} | more


def event(title, markets, **more):
    return {"title": title, "slug": "s", "endDate": "2027-01-28T00:00:00Z", "volume24hr": 5.5, "markets": markets} | more


def test_predictions_leave_out_what_is_settled():
    found = predictions.read([
        event("Rates", [market(.1, "No change"), market(.89, "50+ bps increase"), market(.5, "Unused", active=False), market(1, "Past", closed=True)], negRisk=True),
        event("Won", [market(.995, "A"), market(.005, "B")], negRisk=True), event("Sure", [market(.001)]),
        event("By when", [market(.995, "June"), market(.4, "May")]), event("Teams", [market(.5, outcomes='["Reds", "Blues"]')])])
    assert [(e.title, [(a.text, a.chance) for a in e.answers]) for e in found] == [
        ("Rates", [("0.5 points or more increase", .89), ("No change", .1)]), ("By when", [("June", .995), ("May", .4)])]


def test_predictions_are_kept_for_minutes_and_failures_are_not():
    replies, clock = [SourceError("down"), [event("A", [market(.3)])], [event("B", [market(.3)])]], Item(now=0)
    p = predictions.Predictions(lambda **_: Item(json=lambda url, params: _next(replies)), lambda: clock.now)
    assert p.get("economy") is None
    assert p.get("economy")[0].title == "A" == p.get("economy")[0].title
    clock.now = 301
    assert p.get("economy")[0].title == "B"


def _next(replies):
    reply = replies.pop(0)
    if isinstance(reply, Exception):
        raise reply
    return reply


def test_pages(sessions, settings, filled, monkeypatch):
    web = open_app(sessions, settings)
    until = (datetime.now(UTC).date() + timedelta(days=100)).isoformat()
    assert "80%" in web.get(f"/takeovers?price=48&offer=50&before=40&until={until}").text
    assert "Fill in all three prices" in web.get("/takeovers?price=48").text
    monkeypatch.setattr(predictions.Predictions, "get", lambda self, topic: None)
    assert "doesn't answer" in web.get("/predictions").text
    monkeypatch.setattr(predictions.Predictions, "get", lambda self, topic: predictions.read([event("<b>Rates</b>", [market(.42)])]))
    page = web.get("/predictions?topic=nonsense").text
    assert "42%" in page and "&lt;b&gt;Rates" in page
