"""Strategy tests: the simulated trades, the checks against luck, the separate process, and the screens."""

import contextlib
import io
import math
import random
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from starlette.testclient import TestClient

from deskapp import demo, lab, main, queries
from deskapp.lab import EXAMPLES, Lab, prepare
from deskapp.stockchart import Day
from deskapp.strategy import Code, Costs, Prices, StrategyError, hold, practise, simulate, test as try_out, verdicts
from tradingdesk.config import Env
from tradingdesk.tables import AccountDay, Bar, Strategy, StrategyPractice, StrategyRun

NOW = datetime.now(UTC)
HERE = {"origin": "http://127.0.0.1"}
FREE = Costs(0, 0, 0)
REAL = Costs(.001, .005, 1)
START = date(2026, 1, 5)


def days(closes, opens=None):
    """One weekday after the other. Without `opens`, a day opens where the one before closed."""
    found, day = [], START
    for i, c in enumerate(closes):
        o = opens[i] if opens else closes[max(0, i - 1)]
        found.append(Day(day, o, max(o, c), min(o, c), c, 1000))
        day += timedelta(days=3 if day.weekday() == 4 else 1)
    return found


def walk(count, drift=0.0, seed=3, swing=.012):
    rng, price, found = random.Random(seed), 100.0, []
    for _ in range(count):
        price *= 1 + rng.gauss(drift, swing)
        found.append(price)
    return days(found)


def code(body, settings="{}"):
    return Code(f"settings = {settings}\ndef decide(day, s):\n    {body}\n")


def run(body, series, begin=0, money=1000, costs=FREE, settings="{}"):
    c = code(body, settings)
    return simulate(c.decider(c.choices()[0]), Prices(series), begin, money, costs)


# --- trades


def test_it_trades_at_the_next_opening():
    series = days([10, 10, 20, 20], opens=[10, 11, 12, 25])
    r = run("return 1 if day.close < 15 else 0", series)
    # Decided after the first close, bought at 11, told to sell at the close of 20, sold at 25.
    assert r.equity == pytest.approx([1000, 1000 * 10 / 11, 1000 * 20 / 11, 1000 * 25 / 11])
    assert r.share == pytest.approx([0, 1, 1, 0]) and r.shares == 0
    [t] = r.trades
    assert (t.bought, t.sold) == (series[1].day, series[3].day) and t.got / t.paid == pytest.approx(25 / 11)


def test_costs_are_taken_from_both_sides():
    r = run("return 1 if day.date < day.date.replace(day=6) else 0", days([100, 100, 100]), costs=Costs(.01, 0, 2))
    bought = (1000 - 2) / 101
    assert r.equity[-1] == pytest.approx(bought * 99 - 2) and r.costs == pytest.approx(1000 - r.equity[-1])
    assert r.trades[0].paid == pytest.approx(1000)
    each = simulate(hold, Prices(days([100, 100])), 0, 1000, Costs(0, .5, 1))
    assert each.shares == pytest.approx(1000 / 100.5)  # a fee per share never takes more than there is


def test_a_part_and_none():
    r = run("return .5 if day.close == 10 else None", days([10, 10, 20, 40], opens=[10, 10, 10, 20]))
    assert r.share[1] == pytest.approx(.5) and r.equity[-1] == pytest.approx(500 + 50 * 40)
    assert len(r.trades) == 1 and r.costs == 0  # it isn't traded back to a half every day


def test_the_position_is_known():
    c = Code("seen = []\ndef decide(day, s):\n    print(day.held, None if day.gain is None else round(day.gain, 3), day.days_held)\n    return 1")
    with contextlib.redirect_stdout(out := io.StringIO()):
        simulate(c.decider({}), Prices(days([10, 10, 11, 12], opens=[10, 10, 10, 11])), 0, 1000, FREE)
    assert out.getvalue().splitlines() == ["0.0 None 0", "1.0 0.0 1", "1.0 0.1 2", "1.0 0.2 3"]


def test_later_prices_change_nothing_earlier():
    """Every kind of figure, on the same start with two different futures."""
    body = ("a, b = day.bands(5); m, n = day.trend(); "
            "return min(1, max(0, .5 + day.change(3) + (day.average(5) - day.smooth(7)) / 50 + (m - n) / 9 + day.momentum(4) / 900 + (b - a) / 900"
            " + day.swing(6) + (day.highest(4) - day.lowest(4) + sum(day.closes(3)) / 3) / 900))")
    past = walk(90)
    other = past[:60] + [Day(d.day, 3 * d.open, 9 * d.high, d.low, 5 * d.close, 7) for d in past[60:]]
    one, two = run(body, past), run(body, other)
    assert one.equity[:60] == two.equity[:60] and one.share[:60] == two.share[:60] and one.equity[60:] != two.equity[60:]
    assert len({round(s, 6) for s in one.share[35:60]}) > 10  # it did decide something


def test_it_waits_until_there_are_enough_days():
    r = run("return 1 if day.average(4) else 0", days([10] * 6))
    assert r.share == [0, 0, 0, 0, 1, 1] and r.need == 4
    assert run("return 1 if day.highest(4) else 0", days([10] * 6)).share == [0, 0, 0, 0, 0, 1]


# --- the owner's code


@pytest.mark.parametrize("text, says", [
    ("def decide(day, s)\n  return 1", "Line 1: expected ':'"), ("x = 1", "needs a function"),
    ("def decide(day, s):\n    return 1/0", "Line 2: ZeroDivisionError"), ("def decide(day, s):\n    return 2", "from 0"),
    ("def decide(day, s):\n    return 'all'", "from 0"), ("def decide(day, s):\n    return float('nan')", "from 0"),
    ("def decide(day, s):\n    return day.average(0)", "Line 2: A number of days"), ("def decide(day, s):\n    return day.swing(1)", "at least 2"),
    ("def decide(day, s):\n    return s.nope", "Line 2: AttributeError"), ("import sys\nsys.exit()", "Line 2: SystemExit"),
    ("settings = [1]\ndef decide(day, s): return 1", "has to look like"), ("settings = {'a': []}\ndef decide(day, s): return 1", "needs one or more"),
    ("settings = {'a': range(20), 'b': range(20)}\ndef decide(day, s): return 1", "400 combinations")])
def test_mistakes_are_explained(text, says):
    with pytest.raises(StrategyError, match=re.escape(says)):
        c = Code(text)
        try_out(c, {"A": walk(80)}, 1000, FREE, None)


def test_nothing_is_remembered_between_runs():
    c = Code("import random\nsettings = {'a': [1, 2]}\nn = 0\ndef decide(day, s):\n    global n\n    n += 1\n    return random.random() if n < 9 else 0")
    result = try_out(c, {"A": walk(80), "B": walk(80)}, 1000, FREE, None)
    assert result["tried"][0]["growth"] == result["tried"][1]["growth"]


# --- the checks


def test_the_comparison_starts_when_the_slowest_setting_can():
    c = code("return 1 if day.average(s.n) else 0", "{'n': [5, 30]}")
    result = try_out(c, {"A": walk(100)}, 1000, REAL, None)
    assert len(result["days"]) == 70 and result["warm_up"] == 30
    assert result["equity"] == result["held"] and result["timing"] is None  # always invested is holding
    late = try_out(c, {"A": walk(100)}, 1000, REAL, walk(100)[50].day)
    assert len(late["days"]) == 50 and late["warm_up"] == 0
    with pytest.raises(StrategyError, match="Only 15 days"):
        try_out(code("return day.average(85) and 1"), {"A": walk(100)}, 1000, REAL, None)


def test_the_money_is_split():
    flat, double = days([10] * 60), days([10] * 30 + [20] * 30)
    result = try_out(code("return 1"), {"A": flat, "B": double}, 1000, FREE, None)
    assert result["own"]["growth"] == pytest.approx(.5) and [t["ticker"] for t in result["trades"]] in (["A", "B"], ["B", "A"])


def test_real_timing_is_told_from_luck():
    """Prices that swing in a wave reward a rule that follows it. On a random walk the rule has nothing to find."""
    wave = days([100 + 20 * math.sin(i / 8) for i in range(300)])
    body = "return 1 if day.change(3) > 0 else 0"
    good = try_out(code(body), {"A": wave}, 1000, FREE, None)
    assert good["timing"] < .05 and dict((w, g) for g, w, _ in verdicts(good))["Good timing or luck"] is True
    shares = [try_out(code(body), {"A": walk(300, seed=n)}, 1000, FREE, None)["timing"] for n in range(12)]
    assert .25 < sum(shares) / 12 < .75  # luck is spread evenly


def test_unseen_days_are_never_learned_from():
    # The first setting earns until day 150, the second from then on. Only the past can be known.
    c = code("return 1 if (day.change(1) > 0) == (s.up == 1) else 0", "{'up': [1, 0]}")
    prices = [100.0]
    for i in range(1, 300):
        same = i < 150  # rises follow rises, then rises follow falls
        prices.append(prices[-1] * (1.01 if (i // 5 % 2 if same else i % 2) else .99))
    result = try_out(c, {"A": days(prices)}, 1000, FREE, None)
    blocks = result["unseen"]["blocks"]
    assert len(blocks) == 4 and all(a["to"] < b["from"] for a, b in zip(blocks, blocks[1:])) and blocks[-1]["to"] == result["days"][-1]
    total = math.prod(1 + b["growth"] for b in blocks)
    assert total == pytest.approx(1 + result["unseen"]["growth"]) and math.prod(1 + b["hold"] for b in blocks) == pytest.approx(1 + result["unseen"]["hold"])
    changed = [Day(d.day, d.open * 2, d.high * 2, d.low * 2, d.close * 2, 1) if d.day.isoformat() >= blocks[1]["from"] else d for d in days(prices)]
    again = try_out(c, {"A": changed}, 1000, FREE, None)["unseen"]["blocks"]
    assert again[0] == blocks[0] and again[1]["choice"] == blocks[1]["choice"]


def test_every_example_works():
    for name, _, text in EXAMPLES.values():
        result = try_out(Code(text), {"A": walk(400, .0004), "B": walk(400, seed=8)}, 10_000, REAL, None)
        assert result["trades"] and result["unseen"] and len(verdicts(result)) == 6, name
        assert result["year"]["low"] <= result["year"]["middle"] <= result["year"]["high"]


def test_practice_uses_only_days_after_it_began():
    series, c = {"A": walk(80)}, code("return 1 if day.average(20) else 0")
    result = practise(c, series, 1000, FREE, series["A"][60].day)
    assert len(result["days"]) == 20 and result["trades"][0]["bought"] == result["days"][0]
    waiting = practise(c, series, 1000, FREE, series["A"][-1].day + timedelta(days=1))
    assert waiting["days"] == [] and waiting["pots"][0] == {"ticker": "A", "value": 1000, "holds": 0, "wants": 1, "shares": 0, "need": 0}
    # What it wanted then is what it does once the next day has come.
    then = practise(c, {"A": walk(81)}, 1000, FREE, series["A"][-1].day + timedelta(days=1))
    assert then["pots"][0]["holds"] == 1 and len(then["trades"]) == 1


# --- missing prices


def test_missing_prices_stop_a_test():
    a = walk(100)
    with pytest.raises(StrategyError, match="no stored prices of B"):
        prepare({"A": a, "B": []}, None)
    with pytest.raises(StrategyError, match="missing between"):
        prepare({"A": a[:40] + a[50:]}, START)
    series, notes = prepare({"A": a[:40] + a[50:]}, None)
    assert series["A"] == a[50:] and "weren't used" in notes[0]
    with pytest.raises(StrategyError, match="Prices of B are missing on 9 days"):
        prepare({"A": a, "B": [d for i, d in enumerate(a) if i % 11 != 5]}, None)
    with pytest.raises(StrategyError, match="B end on"):
        prepare({"A": a, "B": a[:80]}, None)
    split = a[:50] + [Day(d.day, d.open / 10, d.high / 10, d.low / 10, d.close / 10, 1) for d in a[50:]]
    assert "stock split" in prepare({"A": split}, None)[1][0]


# --- the separate process


def job(text, seconds=20):
    return {"kind": "test", "code": text, "money": 1000, "since": None, "seconds": seconds, "costs": {"slippage": 0, "per_share": 0, "least": 0},
            "series": {"A": [[d.day.isoformat(), d.open, d.high, d.low, d.close, d.volume] for d in walk(80)]}}


def test_the_process_gets_no_secrets(monkeypatch):
    monkeypatch.setenv("MASSIVE_API_KEY", "secret-key")
    monkeypatch.setenv("DATABASE_URL", "secret-address")
    answer = lab.run_apart(job("import os, sys\nprint(dict(os.environ), os.getcwd(), sys.path)\ndef decide(day, s):\n    return 1"), 30)
    printed = answer["result"]["printed"]
    assert "secret" not in printed and "LANG" in printed and "Market-analyzer'" not in printed


def test_a_process_that_misbehaves():
    with pytest.raises(StrategyError, match="longer than 3 seconds"):
        lab.run_apart(job("def decide(day, s):\n    while True: pass", 3), 3)
    with pytest.raises(StrategyError, match="before it was finished"):
        lab.run_apart(job("import os\nos._exit(0)"), 30)
    answer = lab.run_apart(job("def decide(day, s):\n    print('x' * 3000)\n    return 1 / 0"), 30)
    assert answer["error"].startswith("Line 3: ZeroDivisionError") and answer["printed"].startswith("xxx")


# --- the screens


@pytest.fixture
def desk(sessions, settings):
    demo.fill(sessions, settings, NOW)
    return main.Desk(sessions, settings, Env(_env_file=None))


@pytest.fixture
def app(desk):
    return TestClient(desk.app(), base_url="http://127.0.0.1", follow_redirects=False)


def press(app, path, **form):
    return app.post(path, headers=HERE, data=form)


GOOD = "def decide(day, s):\r\n    return 1 if day.change(5) > 0 else 0\r\n"


def test_write_test_and_practise(app, desk, sessions):
    page = press(app, "/strategies", name="Mine <b>", code=GOOD, tickers="alds, NGTX, ALDS", money="$5,000", period="182", do="test")
    where = page.headers["location"]
    assert re.fullmatch(r"/strategies/runs/\d+", where)
    desk.lab.thread.join(60)
    shown = app.get(where).text
    assert "Can you trust this result?" in shown and "Mine &lt;b&gt;" in shown and "tested on ALDS, NGTX" in shown and "data-live" not in shown
    with sessions() as s:
        run = s.get_one(StrategyRun, int(where.split("/")[-1]))
        assert run.status == "done" and run.money == 5000 and run.since and "\r" not in run.code and run.result["choice"] == {}
        before = s.scalar(select(func.count(AccountDay.id))), s.scalar(select(AccountDay.equity).order_by(AccountDay.day.desc()).limit(1))
    editor = app.get(f"/strategies/{run.strategy_id}").text
    assert 'value="ALDS, NGTX"' in editor and 'value="5000"' in editor and '<option value="182" selected>' in editor
    there = press(app, "/strategies/practice", id=run.id).headers["location"]
    desk.lab.thread.join(60)
    page = app.get(there).text
    assert "What it wants to hold" in page and "It can trade from the opening on" in page
    assert re.search("Buys at the next opening|Stays in cash", page)
    press(app, "/strategies/practice/stop", id=there.split("/")[-1])
    desk.lab.thread.join(60)
    assert "Stopped" in app.get(there).text
    with sessions() as s:  # the practice account of the research is another one
        assert before == (s.scalar(select(func.count(AccountDay.id))), s.scalar(select(AccountDay.equity).order_by(AccountDay.day.desc()).limit(1)))
    press(app, "/strategies/remove", id=run.strategy_id)
    assert app.get(where).status_code == app.get(there).status_code == 404


def test_nothing_typed_is_lost(app, sessions):
    with sessions() as s:
        count = s.scalar(select(func.count(Strategy.id)))
    for change in ({"tickers": "NOPE"}, {"tickers": ""}, {"money": "ten"}, {"money": "5"}, {"money": "nan"}, {"code": "x" * 13_000}, {"code": " "}):
        page = press(app, "/strategies", **{"name": "Mine", "code": GOOD, "tickers": "ALDS", "money": "1000", "do": "test"} | change)
        assert page.status_code == 400 and 'role="alert"' in page.text and 'value="Mine"' in page.text, change
        assert "code" in change or "day.change(5)" in page.text
    with sessions() as s:
        assert s.scalar(select(func.count(Strategy.id))) == count
    assert press(app, "/strategies", code="x" * 70_000).status_code == 413
    saved = press(app, "/strategies", name="", code="unfinished(", do="save").headers["location"]
    page = app.get(saved).text
    assert "Saved." in page and "My strategy" in page and "unfinished(" in page


def test_a_failed_test_says_why(app, desk):
    where = press(app, "/strategies", name="Bad", code="def decide(day, s):\n    return oops", tickers="ALDS", do="test").headers["location"]
    desk.lab.thread.join(60)
    page = app.get(where).text
    assert "Line 2: NameError" in page and "Start practice" not in page
    number = re.search(r'href="/strategies/(\d+)"', page)[1]
    assert "Line 2: NameError" in app.get(f"/strategies/{number}").text
    assert press(app, "/strategies/practice", id=where.split("/")[-1]).status_code == 409


def test_one_test_at_a_time(app, desk, sessions):
    desk.lab.current = 999
    page = press(app, "/strategies", name="Second", code=GOOD, tickers="ALDS", do="test")
    assert page.headers["location"].endswith("?busy=1") and "another test is still running" in app.get(page.headers["location"]).text
    desk.lab.current = None
    with sessions.begin() as s:
        strategy = s.scalar(select(Strategy).where(Strategy.name == "Second"))
        s.add(run := StrategyRun(strategy_id=strategy.id, code=GOOD, tickers=["ALDS"], money=1, started_at=NOW, status="working"))
        s.flush()
        run_id = run.id
    assert "cut off because the app was closed" in app.get(f"/strategies/runs/{run_id}").text


def test_new_prices_are_noticed(app, desk, sessions):
    with sessions.begin() as s:
        practice = s.scalar(select(StrategyPractice))
        path = f"/strategies/practice/{practice.id}"
        number = practice.id
        assert not queries.practice(s, practice.id, None, NOW).behind
        for t in practice.tickers:
            last = s.scalar(select(Bar).where(Bar.symbol == t).order_by(Bar.start.desc()).limit(1))
            s.add(Bar(symbol=t, timeframe="1Day", feed="US", start=last.start + timedelta(days=1), open=last.close, high=last.close, low=last.close,
                      close=last.close, volume=1, first_seen_at=NOW))
    assert "New prices have arrived" in app.get(path).text
    press(app, "/strategies/practice/update", id=number)
    desk.lab.thread.join(60)
    assert "Up to date" in app.get(path).text


def test_other_sites_cannot_press(app):
    for path in ("", "/remove", "/practice", "/practice/update", "/practice/stop"):
        assert app.post(f"/strategies{path}", headers={"origin": "https://example.com"}, data={"id": "1"}).status_code == 403
        if path:
            assert press(app, f"/strategies{path}", id="99999").status_code == press(app, f"/strategies{path}", id="x").status_code == 404
