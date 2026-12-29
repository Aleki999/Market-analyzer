"""The app's screens and buttons, on sample data, on an empty database and with a stand-in for the daily run."""

import re
import sys
import time
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from deskapp import demo, main, queries
from deskapp.runner import Runner
from tradingdesk.budget import NEW_YORK
from tradingdesk.collectors.base import new_york
from tradingdesk.config import Env
from tradingdesk.daily import STEPS, is_paused
from tradingdesk.evidence import add_evidence
from tradingdesk.paper import open_halts
from tradingdesk.tables import Bar, DailyRun, DailyStep, Observation, Theme

NOW = datetime.now(UTC)
TODAY = NOW.astimezone(NEW_YORK).date()
SCREENS = ["/", "/themes", "/forecasts", "/portfolio", "/ask", "/goals", "/broker", "/watchlist", "/screener", "/screener?pe_max=30&sort=month&way=up", "/markets", "/news", "/news/breaking", "/news/x", "/news/x?market=options", "/news?kind=filing&only=important", "/?news=bearish",
           "/news?tone=bullish&industry=industrials", "/news?topic=grid_spending&before=9", "/news?industry=nonsense&tone=x",
           "/research", "/strategies", "/strategies/new?example=dip&ticker=QQQ", "/search?q=grid", "/holdings", "/holdings?in=USD", "/holdings/report", "/notes", "/world", "/map", "/map?company=NGTX", "/map?theme=2", "/takeovers", "/takeovers?price=48&offer=50&before=40&until=2999-01-01", "/other", "/predictions?topic=politics"]
SCREENS += [f"{path}{'&' if '?' in path else '?'}market=ca" for path in ("/", "/markets", "/watchlist", "/screener", "/screener?month_min=1&sort=month", "/news", "/forecasts", "/ask", "/search?q=bank")]
SCREENS += [f"/explore?market={m}&type={kind}" for m in ("ca", "asia", "emerging", "crypto") for kind in ("indices", "stocks", "funds")]
SCREENS += [f"/explore?type={kind}" for kind in ("indices", "stocks", "funds", "futures", "forex", "bonds", "crypto", "nonsense")]
SCREENS += ["/settings", "/quote/EURUSD", "/quote/vix?range=1y", "/quote/US10Y", "/watchlist?list=all&edit=1", "/watchlist?list=flagged", "/search?q=euro"]
SCREENS += ["/?market=us"]
HERE = {"origin": "http://127.0.0.1"}
WAIT = (sys.executable, "-c", "import time; time.sleep(60)")


class Press(Runner):
    """Counts the starts instead of starting anything."""

    def __init__(self):
        super().__init__()
        self.starts = 0

    def start(self):
        self.starts += 1


def open_app(sessions, settings, **options):
    desk = main.Desk(sessions, settings, Env(_env_file=None), **options)
    return TestClient(desk.app(), base_url="http://127.0.0.1", follow_redirects=False)


@pytest.fixture
def filled(sessions, settings):
    demo.fill(sessions, settings, NOW)
    return sessions


@pytest.fixture
def run_of(sessions):
    """Stores a daily run whose first steps ended as given."""
    def store(status, *steps, day=TODAY, note=None, finished=False):
        with sessions.begin() as s:
            run = DailyRun(day=day, trigger="schedule", status=status, started_at=NOW, note=note,
                           finished_at=NOW if finished else None)
            s.add(run)
            s.flush()
            for step, state in zip(STEPS, steps):
                s.add(DailyStep(daily_run_id=run.id, step=step.name, status=state, started_at=NOW, output="why\nlast line",
                                finished_at=None if state == "running" else NOW,
                                retry_at=NOW + timedelta(minutes=30) if state == "waiting" else None))
    return store


# --- screens


def test_every_screen_works_without_data(sessions, settings):
    app = open_app(sessions, settings)
    for path in SCREENS:
        assert app.get(path).status_code == 200, path
    assert "Practice trading hasn't started" in app.get("/").text
    for path in ("/themes/1", "/forecasts/1", "/company/NONE", "/nowhere"):
        assert app.get(path).status_code == 404, path


def test_every_screen_and_every_link_works_with_data(filled, settings):
    app, seen, todo = open_app(filled, settings, demo=True), set(), set(SCREENS)
    while todo:
        path = todo.pop()
        seen.add(path)
        page = app.get(path)
        assert page.status_code in (200, 303), path
        todo |= {link.replace("&amp;", "&") for link in re.findall(r'href="(/[^"]*)"', page.text)
                 if "before=" not in link} - seen
    assert {p.split("/")[1] for p in seen} >= {"company", "static"} and len(seen) > 40


def test_screens_cannot_write(sessions, settings):
    desk = main.Desk(sessions, settings, Env(_env_file=None))
    with pytest.raises(DBAPIError, match="read-only"), desk.read() as s:
        s.add(Theme(run_id=1, name="x", first_seen_at=NOW))
        s.flush()


def test_search(filled, settings):
    app = open_app(filled, settings)
    assert app.get("/search?q=ngtx").headers["location"].endswith("/company/NGTX")
    assert {"ticker": "NGTX", "name": "Northgrid Transformers"} in app.get("/search.json?q=northgr").json()
    assert app.get("/search.json?q=%25").json() == []  # a wildcard is an ordinary character


def test_text_from_outside_stays_text(filled, settings):
    with filled.begin() as s:
        add_evidence(s, source="test", kind="news", url="javascript:alert(1)", author="x", title="<script>alert(1)</script>",
                     text="x", published_at=NOW, first_seen_at=NOW, tickers=[])
    page = open_app(filled, settings).get("/news").text
    assert "&lt;script&gt;alert(1)" in page
    assert "<script>alert" not in page and "javascript:" not in page


def test_what_is_missing_is_explained(settings):
    nowhere = sessionmaker(create_engine("postgresql+psycopg://desk:desk@localhost:1/none"))
    page = open_app(nowhere, settings).get("/")
    assert page.status_code == 503 and "docker compose up" in page.text


def test_prices_before_a_split_are_restated(sessions):
    days = [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)]
    with sessions.begin() as s:
        for day, close in zip(days, (100, 102, 26)):
            s.add(Bar(symbol="AAA", timeframe="1Day", feed="US", start=new_york(day), open=close, high=close, low=close,
                      close=close, volume=1, first_seen_at=NOW))
        s.add(Observation(source="massive", series="split", entity="AAA", period_start=days[2], period_end=days[2],
                          value=4, first_seen_at=NOW))
    with sessions() as s:
        assert queries.history(s, ["AAA"], days[0], NOW)["AAA"] == list(zip(days, (25, 25.5, 26)))


def test_a_forecast_is_scored_from_the_close_before_it_until_its_horizon():
    days = [date(2026, 12, d) for d in (15, 16, 17, 18)]
    own, market = list(zip(days, (100, 110, 121, 50))), list(zip(days, (100, 100, 105, 105)))
    morning, evening = (datetime(2026, 12, 16, h, tzinfo=NEW_YORK) for h in (7, 17))
    assert queries._lead(own, market, morning, 2) == (pytest.approx(.16), 2)
    assert queries._lead(own, market, evening, 1) == (pytest.approx(.05), 1)
    assert queries._lead(own, market, datetime(2026, 12, 18, 17, tzinfo=NEW_YORK), 5) == (None, 0)


# --- buttons


@pytest.mark.parametrize("path", ["/trading/pause", "/trading/resume", "/research/run", "/research/pause", "/research/resume"])
def test_other_websites_cannot_press_a_button(sessions, settings, path):
    runner = Press()
    app = open_app(sessions, settings, runner=runner)
    for headers in ({}, {"origin": "https://example.com"}, {"origin": "null"}):
        assert app.post(path, headers=headers).status_code == 403
    assert app.post(path, headers={"host": "example.com", "origin": "http://example.com"}).status_code == 400
    assert app.get(path).status_code == 405
    assert runner.starts == 0


def test_trading_is_paused_and_resumed(filled, settings):
    app = open_app(filled, settings)
    assert app.post("/trading/pause", headers=HERE).status_code == 303
    app.post("/trading/pause", headers=HERE)  # twice makes no second halt
    with filled() as s:
        assert len(open_halts(s)) == 1
    assert "New trades are paused" in app.get("/portfolio").text
    app.post("/trading/resume", headers=HERE)
    with filled() as s:
        assert not open_halts(s)


def test_the_research_starts_and_a_second_run_asks_first(sessions, settings, run_of):
    runner = Press()
    app = open_app(sessions, settings, runner=runner)
    assert "Run now" in app.get("/research").text
    app.post("/research/run", headers=HERE)
    assert runner.starts == 1
    run_of("succeeded", *["succeeded"] * 12, finished=True)
    assert "Yes, run again" in app.get("/research").text
    app.post("/research/run", headers=HERE)  # from a page left open since the morning
    assert runner.starts == 1
    app.post("/research/run?again=yes", headers=HERE)
    assert runner.starts == 2


def test_sample_data_is_never_researched(sessions, settings):
    runner = Press()
    assert open_app(sessions, settings, demo=True, runner=runner).post("/research/run", headers=HERE).status_code == 409
    assert runner.starts == 0


def test_a_run_of_the_background_job_is_noticed(sessions, settings, run_of):
    run_of("running", "succeeded", "running")
    runner = Press()
    app = open_app(sessions, settings, runner=runner)
    assert "Stopped before the end" in app.get("/research").text  # cut off: nothing holds the lock
    with sessions.kw["bind"].connect() as c:
        c.execute(text("select pg_advisory_lock(hashtext('daily'))"))
        page = app.get("/research").text
        assert "Step 2 of 12" in page and "data-live" in page and "Pause after this step" in page
        app.post("/research/run?again=yes", headers=HERE)
        assert runner.starts == 0
        c.execute(text("select pg_advisory_unlock(hashtext('daily'))"))


@pytest.mark.parametrize("status, steps, day, finished, state, button", [
    ("waiting", ["succeeded", "waiting"], TODAY, False, "waiting", "Continue now"),
    ("waiting", ["succeeded", "waiting"], TODAY - timedelta(days=1), False, "stopped", "Run now"),
    ("succeeded", ["succeeded"], TODAY - timedelta(days=1), True, "done", "Run now"),
    ("failed", ["succeeded", "failed"], TODAY, True, "failed", "Yes, run again")])
def test_how_a_run_ended(sessions, settings, run_of, status, steps, day, finished, state, button):
    run_of(status, *steps, day=day, finished=finished, note="triage: last line")
    with sessions() as s:
        assert queries.daily(s, NOW).state == state
    app = open_app(sessions, settings)
    page = app.get("/research").text
    assert button in page and "triage: last" not in page and app.get("/").status_code == 200


def test_pausing_stops_only_a_run_the_app_started(sessions, settings):
    runner = Runner(WAIT)
    app = open_app(sessions, settings, runner=runner)
    app.post("/research/run", headers=HERE)
    process = runner._process
    assert runner.working() and "Working on it now" in app.get("/research").text
    app.post("/research/pause", headers=HERE)
    assert process.poll() is not None and not runner.working() and runner.problem() is None
    with sessions() as s:
        assert is_paused(s)
    app.post("/research/resume", headers=HERE)
    with sessions() as s:
        assert not is_paused(s)


def test_a_run_that_ignores_the_first_signal_is_stopped_too():
    runner = Runner((sys.executable, "-c", "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)"),
                    patience=1)
    runner.start()
    time.sleep(.5)
    runner.stop()
    assert not runner.working()


def test_a_start_that_fails_is_explained(sessions, settings):
    runner = Runner((sys.executable, "-c", "print('first'); print('No <internet>'); raise SystemExit(1)"))
    app = open_app(sessions, settings, runner=runner)
    app.post("/research/run", headers=HERE)
    for _ in range(100):
        if not runner.working():
            break
        time.sleep(.05)
    assert "No &lt;internet&gt;" in app.get("/research").text


def test_every_step_has_a_plain_name():
    assert set(queries.STEP_NAMES) == {step.name for step in STEPS}
