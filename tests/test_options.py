"""Option formula, plans, the page and the look-up of closing prices."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as Item

import pytest
from starlette.testclient import TestClient

from deskapp import main, optionprices, options
from deskapp.options import Leg, Market
from tradingdesk.config import Env
from tradingdesk.http import SourceError

from test_app import filled, open_app  # noqa: F401

M = Market(price=100, swings=.2, rate=.05, dividend=0)


def test_formula_matches_the_textbook_and_put_call_parity():
    assert options.worth("call", 100, 100, 1, M) == pytest.approx(10.4506, abs=1e-4)
    assert options.worth("put", 100, 100, 1, M) == pytest.approx(5.5735, abs=1e-4)
    assert options.worth("call", 90, 100, 0, M) == 10
    leg = Leg("put", 1, 95, options.worth("put", 95, 100, .5, Market(100, .43, .05, 0)))
    assert options.implied(leg, .5, M) == pytest.approx(.43, abs=1e-6)
    assert options.implied(Leg("call", 1, 100, 200), 1, M) is None


@pytest.mark.parametrize("legs, cost, best, worst, evens", [
    ([Leg("call", 1, 100, 5)], 500, None, -500, [105]),
    ([Leg("put", 1, 100, 4)], 400, 9600, -400, [96]),
    ([Leg("put", -1, 95, 2)], -200, 200, -9300, [93]),
    ([Leg("call", -1, 100, 5)], -500, 500, None, [105]),
    ([Leg("stock", 1, 100, 100), Leg("call", -1, 105, 2)], 9800, 700, -9800, [98]),
    ([Leg("stock", 1, 100, 100), Leg("put", 1, 95, 2)], 10200, None, -700, [102]),
    ([Leg("call", 1, 100, 5), Leg("call", -1, 110, 2)], 300, 700, -300, [103]),
    ([Leg("call", 1, 100, 5), Leg("put", 1, 100, 4)], 900, None, -900, [91, 109]),
    ([Leg("put", 1, 90, 1), Leg("put", -1, 95, 2), Leg("call", -1, 105, 2), Leg("call", 1, 110, 1)], -200, 200, -300, [93, 107])])
def test_what_each_plan_costs_gains_and_loses(legs, cost, best, worst, evens):
    a = options.analyse(legs, 30, M)
    assert (a.cost, a.best, a.worst, a.evens) == (pytest.approx(cost), best if best is None else pytest.approx(best),
                                                  worst if worst is None else pytest.approx(worst), pytest.approx(evens))
    # The chance agrees with counting the outcomes of the same distribution.
    import math
    from statistics import NormalDist
    spread, middle = .2 * math.sqrt(30 / 365), (.05 - .02) * 30 / 365
    ends = [100 * math.exp(middle + spread * NormalDist().inv_cdf((i + .5) / 4000)) for i in range(4000)]
    assert a.chance == pytest.approx(sum(a.end(s) > 0 for s in ends) / 4000, abs=.002)


def test_swings_and_the_usual_day():
    assert options.swings([100] * 40) is None
    assert not options.swings([100] * 61)  # a price that never moves gives nothing to work with
    assert options.swings([100 * (1.01 if i % 2 else 1) for i in range(61)]) == pytest.approx(.159, abs=.001)
    assert options.usual_day(date(2026, 12, 28)) == date(2027, 2, 19)
    assert options.usual_day(date(2026, 12, 10)) == date(2027, 1, 15)
    assert [options.usual_strikes("call", p) for p in (4.3, 33.4, 212, 641)] == [[4.5], [33], [210], [640]]
    assert options.usual_strikes("straddle", 79) == [80, 80]
    for price in (.4, 4, 12, 30, 79, 101, 240, 900):
        assert len(set(options.usual_strikes("condor", price))) == 4, price
        assert price < 4 or options.usual_strikes("condor", price) == sorted(options.usual_strikes("condor", price))


def test_page_uses_what_was_typed_and_the_usual_value_for_nonsense(sessions, settings, filled):
    web = open_app(sessions, settings)
    until = (datetime.now(UTC).date() + timedelta(days=40)).isoformat()
    page = web.get(f"/company/HVLC/options?plan=call&until={until}&k0=50&p0=3.21&swings=35").text
    assert "$321" in page and "$53.21" in page and 'value="35"' in page
    page = web.get("/company/HVLC/options?plan=magic&until=yesterday&k0=-4&p0=x&swings=9999999").text
    assert "Buy a call" in page and "Most you can lose" in page
    assert web.get("/company/NOSUCH/options").status_code == 404


class Massive:
    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    def __call__(self, **kwargs):
        return self

    def json(self, url, params=None):
        self.asked.append((url, params))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def contract(kind, strike, day, shares=100):
    return {"ticker": f"O:{kind}{strike}", "contract_type": kind, "strike_price": strike, "expiration_date": day.isoformat(), "shares_per_contract": shares}


def test_look_up_takes_the_nearest_listed_contracts():
    near, far = date(2027, 2, 19), date(2027, 3, 19)
    massive = Massive({"results": [contract("call", 52.5, near), contract("call", 60, near), contract("call", 50, far), contract("call", 50, near, 10)]},
                      {"results": [{"c": 2.4, "t": 1798578000000}]}, {})
    real = optionprices.find("k", "HVLC", date(2027, 2, 21), [("call", 50), ("call", 61)], massive)
    assert real.until == near and [(leg.strike, leg.price) for leg in real.legs] == [(52.5, 2.4), (60, None)]
    assert real.legs[0].day == date(2026, 12, 29) and massive.asked[1][0].endswith("/O:call52.5/prev")


@pytest.mark.parametrize("reply, words", [({"results": []}, "No options"), (SourceError("status 429"), "5 look-ups a minute"),
                                          (SourceError("status 403"), "Options Basic"), (SourceError("timed out"), "didn't answer")])
def test_look_up_says_why_there_are_no_prices(reply, words):
    with pytest.raises(optionprices.NoPrices, match=words):
        optionprices.find("k", "HVLC", date(2027, 2, 19), [("put", 50)], Massive(reply))


def test_look_up_button_puts_the_real_prices_into_the_plan(sessions, settings, filled, monkeypatch):
    web = open_app(sessions, settings)
    headers = {"origin": "http://127.0.0.1"}
    assert web.post("/company/HVLC/options", headers=headers, data={"plan": "call"}).status_code == 409  # no key
    desk = main.Desk(sessions, settings, Env(_env_file=None, massive_api_key="k"))
    web = TestClient(desk.app(), base_url="http://127.0.0.1", follow_redirects=False)
    day = datetime.now(UTC).date()
    legs = [Item(strike=80.0, price=2.5, day=day), Item(strike=87.5, price=None, day=None)]
    monkeypatch.setattr(optionprices, "find", lambda *a: Item(until=day + timedelta(days=45), legs=legs))
    reply = web.post("/company/HVLC/options", headers=headers, data={"plan": "call_spread"})
    page = web.get(reply.headers["location"]).text
    assert reply.status_code == 303 and 'value="2.5"' in page and 'value="87.5"' in page
    assert "closing prices of" in page and "Not every option traded" in page

    def refuse(*a):
        raise optionprices.NoPrices("Try again in a minute.")
    monkeypatch.setattr(optionprices, "find", refuse)
    reply = web.post("/company/HVLC/options", headers=headers, data={"plan": "put", "k0": "70"})
    assert reply.status_code == 400 and "Try again in a minute." in reply.text and 'value="70"' in reply.text
