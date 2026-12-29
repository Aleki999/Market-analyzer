"""Claude's buy, hold and sell views on the Ask page: what code refuses, adds and compares."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import reply
from sqlalchemy import select

from deskapp import ask, views
from tradingdesk.tables import Bar, HoldingsImport, Note, OwnerGoals, Question

from test_ask import NOW, Turns, ask_and_wait, filled, open_app, says  # noqa: F401

TODAY = date(2026, 12, 28)


def point(text, records=(), claims=()):
    return {"text": text, "records": list(records), "claims": list(claims)}


def judges(*given, answer="Here is my view."):
    return reply(json.dumps({"look_up": [], "answer": [point(answer)], "views": [
        {"ticker": t, "call": call, "sure": sure, "months": 6, "why": why, "against": [], "changes_if": "News."} for t, call, sure, why in given]}))


def last(sessions):
    with sessions() as s:
        return s.scalars(select(Question).order_by(Question.id.desc())).first().answer


def test_a_view_is_shown_with_its_price_and_warnings(filled, settings):
    with filled.begin() as s:
        s.add(OwnerGoals(saved_at=NOW, goals={"never_buy": ["SNKR"]}))

    def second(shown):
        quoted = next(e for e in shown["evidence"] if "four years" in e["text"])
        claim = {"statement": "The wait is long", "evidence_id": quoted["id"], "quote": "Utilities now wait up to four years"}
        return judges(("NGTX", "hold", "high", [point("The shortage lasts.", ["company: NGTX"], [claim])]),
                      ("snkr", "buy", "low", [point("It fell 73.9%.", ["company: SNKR"])]),
                      ("HVLC", "buy", "high", [point("Never looked up.")]),
                      ("ORAX", "sell", "medium", [point("Invented.", [], [claim | {"quote": "Oravex is about to go bankrupt"}])]))

    claude = Turns(says(look_up=[("company", "NGTX"), ("company", "SNKR"), ("company", "ORAX")]), second)
    app = open_app(filled, settings, claude)
    page = app.get(ask_and_wait(app, "What should I buy or sell?")).text
    found = {v["ticker"]: v for v in last(filled)["views"]}
    assert set(found) == {"NGTX", "SNKR"} and found["NGTX"]["owned"] and found["NGTX"]["price"] > 0
    assert found["SNKR"]["warnings"][0] == "Your goals say never to buy it." and any("takeover" in w for w in found["SNKR"]["warnings"])
    assert "Keep" in page and "Buy more" in page and "Not found in your data: 73.9" in page
    assert "HVLC, because Claude didn" in page and "ORAX, because no reason" in page and "bankrupt" not in page


def test_it_sees_what_the_owner_has_but_no_amounts_accounts_or_notes(filled, settings):
    with filled.begin() as s:
        s.add(Note(ticker="NGTX", text="my secret plan", written_at=NOW))
    claude = Turns(says(look_up=[("company", "NGTX"), ("investments", ""), ("economy", "")]), says(("Ok.", [], [])))
    app = open_app(filled, settings, claude)
    ask_and_wait(app, "Hm?")
    shown, records = json.dumps(claude.shown), claude.shown[1]["inputs"]["records"]
    assert "secret" not in shown and "TFSA" not in shown and "Wealthsimple" not in shown
    held = {h["ticker"]: h for h in records["what_you_own"]["holdings"]}
    assert held["NGTX"]["share_pct"] == records["company: NGTX"]["you_own"]["share_of_everything_pct"] > 0
    assert "market_mood" in records and "Crypto" in records["investments"] and records["economy"]["geopolitical_risk_100_is_usual"]
    with filled() as s:
        quantities = {r["quantity"] for f in s.scalars(select(HoldingsImport)) for r in f.rows}
    assert quantities and "quantity" not in json.dumps(records["what_you_own"])


def test_a_follow_up_knows_the_views(filled, settings):
    claude = Turns(says(look_up=[("company", "NGTX")]), judges(("NGTX", "buy", "low", [point("Orders.")])), says(("Yes.", [], [])))
    app = open_app(filled, settings, claude)
    chat = ask_and_wait(app, "Buy it?")
    ask_and_wait(app, "Sure?", chat=chat.rsplit("/", 1)[1])
    earlier = claude.shown[2]["inputs"]["earlier"][0]["views"]
    assert earlier[0]["ticker"] == "NGTX" and earlier[0]["call"] == "buy"


def test_what_code_refuses_and_warns_of():
    company = {"ticker": "A", "price_usd": 5.0, "price_day": "2026-12-24"}
    assert views.refused(company, "A", TODAY) is None
    assert "last price is from" in views.refused(company | {"price_day": "2026-12-20"}, "A", TODAY)
    assert "no price" in views.refused(company | {"price_usd": None}, "A", TODAY)
    assert views.warnings("buy", company, {}, TODAY) == []
    full = company | {"next_results_estimate": "2027-01-05", "not_collected": ["accounts"], "forecasts": [{"review": "pass", "stance": "bearish"}]}
    assert [w.split()[0] for w in views.warnings("buy", full, {}, TODAY)] == ["Results", "Your", "Not"]
    assert views.warnings("sell", company | {"forecasts": [{"review": "reject", "stance": "bullish"}]}, {}, TODAY) == [
        "The second opinion rejected your research's latest forecast for it."]
    assert views.certainty("high", company, 1) == "high" and views.certainty("high", company, 0) == "medium" == views.certainty("high", full, 2)


def test_earlier_calls_are_compared_with_the_market():
    days = [TODAY - timedelta(days=i) for i in (3, 2, 1)]
    own, market = list(zip(days, (10, 11, 12))), list(zip(days, (100, 101, 102)))
    call = {"day": days[0].isoformat(), "call": "buy"}
    r = views.since(call, own, market)
    assert (r.move, r.market, r.right) == (pytest.approx(.2), pytest.approx(.02), True)
    assert views.since(call | {"call": "sell"}, own, market).right is False
    assert views.since(call | {"day": days[-1].isoformat()}, own, market) is None  # no newer price yet


def test_the_page_shows_how_earlier_calls_did(filled, settings):
    page = open_app(filled, settings).get("/ask").text
    assert "How earlier calls did" in page and "Buy: Northgrid" in page and "Stay away: Lighterage" in page and "S&amp;P 500 " in page
    with filled.begin() as s:
        s.query(Bar).filter(Bar.symbol == "NGTX").delete()
    assert "Buy: Northgrid" not in open_app(filled, settings).get("/ask").text


def test_old_answers_without_views_still_open(filled, settings):
    with filled.begin() as s:
        s.add(q := Question(asked_at=datetime.now(UTC), text="Old", status="answered", run_ids=[], answer={"left_out": 0, "points": []}))
        s.flush()
        number = q.id
    app = open_app(filled, settings)
    assert app.get(f"/ask/{number}").status_code == 200 and app.get("/ask").status_code == 200


def test_the_answer_has_no_place_for_an_amount():
    assert not {"quantity", "amount", "size", "shares"} & set(ask.View.model_fields)


def test_a_price_older_than_the_news_is_a_warning():
    company = {"ticker": "LGHT"}
    assert "before the news of December 28" in views.warnings("sell", company, {}, TODAY, TODAY)[0] and views.warnings("sell", company, {}, TODAY) == []


def test_ask_gets_world_events_with_the_companies_they_could_touch(filled, settings):  # noqa: F811
    claude = Turns(judges())
    ask_and_wait(open_app(filled, settings, claude), "What does the storm mean for my stocks?")
    (event,) = claude.shown[0]["inputs"]["records"]["world_events"]
    assert event["confirmed"] and event["could_touch"][0]["ticker"] == "LGHT" and "barges" in event["could_touch"][0]["because"]
