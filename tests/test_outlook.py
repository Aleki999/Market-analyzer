"""The simulated price range of one stock."""

import math
import random
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from starlette.testclient import TestClient

from deskapp import demo, main
from deskapp.outlook import FUTURES, chances, outlook
from tradingdesk.config import Env
from tradingdesk.tables import Bar

NOW = datetime.now(UTC)


def closes(count, drift=0.0, swing=.02, seed=4):
    rng, price, found = random.Random(seed), 0.0, [100.0]
    for _ in range(count):
        price += rng.gauss(drift, swing)
        found.append(100 * math.exp(price))
    return found


def test_the_range_is_as_wide_as_theory_says():
    """For independent moves, the range after n days is known: 1.645 times the daily swing times the root of n."""
    past = closes(500)
    moves = [math.log(b / a) for a, b in zip(past, past[1:])]
    mean = sum(moves) / len(moves)
    swing = math.sqrt(sum((m - mean) ** 2 for m in moves) / len(moves))
    for days in (21, 252):
        low, _, middle, _, high = (math.log(v / past[-1]) for v in outlook(past, days).levels[-1])
        wide = 1.645 * swing * math.sqrt(days)
        assert high == pytest.approx(wide, rel=.15) and low == pytest.approx(-wide, rel=.15) and abs(middle) < wide / 10


def test_the_range_held_the_right_share_of_real_ends():
    """Simulate from the first part of many made-up stocks, then look where each really ended."""
    inside = 0
    for seed in range(120):
        whole = closes(271, seed=seed)
        low, *_, high = outlook(whole[:251], 21, seed=str(seed)).levels[-1]
        inside += low <= whole[-1] <= high
    assert .82 <= inside / 120 <= .97  # 9 of 10 are meant


def test_the_past_trend_only_counts_when_asked():
    past = closes(300, drift=.004)
    assert outlook(past, 63).levels[-1][2] == pytest.approx(past[-1], rel=.06)
    assert outlook(past, 63, trend=True).levels[-1][2] > past[-1] * 1.15


def test_chances():
    past = closes(300)
    o, last = outlook(past, 63, seed="a"), past[-1]
    assert o.levels == outlook(past, 63, seed="a").levels and len(o.levels) == 63 and len(o.ends) == FUTURES
    for price in (last * 1.1, last * .9):
        touched, ended = chances(o, last, price)
        assert 0 < ended < touched < 1
    assert chances(o, last, last * 1.2)[0] < chances(o, last, last * 1.1)[0]
    assert chances(o, last, last * 100) == (0, 0)


@pytest.fixture
def app(sessions, settings):
    demo.fill(sessions, settings, NOW)
    return TestClient(main.Desk(sessions, settings, Env(_env_file=None)).app(), base_url="http://127.0.0.1")


def test_the_page(app):
    page = app.get("/company/ngtx/outlook?ahead=1y&price=120").text
    assert "9 of 10 simulated futures" in page and page.count('data-l="Middle"') == 4 and "at some point within 1 year" in page
    assert 'href="?ahead=1y&amp;trend=past&amp;price=120"' in page and "assumes no trend" in page
    assert re.search(r"<b>(\d+|Under 1|Over 99)%</b>", page)
    assert "keeps rising or falling" in app.get("/company/NGTX/outlook?trend=past").text
    for typed in ("nan", "-4", "<b>", "0"):
        page = app.get("/company/NGTX/outlook", params={"price": typed, "ahead": "x"}).text
        assert "Write a price" in page and "<b><b>" not in page
    assert app.get("/company/NOPE/outlook").status_code == 404


def test_it_stops_without_good_prices(app, sessions):
    with sessions.begin() as s:
        s.execute(delete(Bar).where(Bar.symbol == "ALDS", Bar.start < NOW - timedelta(days=60)))
        s.execute(delete(Bar).where(Bar.symbol == "HVLC", Bar.start > NOW - timedelta(days=20)))
        s.execute(delete(Bar).where(Bar.symbol == "KSTL"))
    for ticker, why in (("ALDS", "needs more than 60 days"), ("HVLC", "too old to look ahead"), ("KSTL", "no stored prices")):
        page = app.get(f"/company/{ticker}/outlook")
        assert page.status_code == 200 and why in page.text and "simulated futures" not in page.text
