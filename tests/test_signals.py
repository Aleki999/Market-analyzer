import json
from datetime import datetime, timedelta
from itertools import count

import pytest
from conftest import T0
from sqlalchemy import func, select

from tradingdesk.collectors.base import new_york
from tradingdesk.collectors.gdelt import query_version
from tradingdesk.evidence import add_evidence
from tradingdesk.signals import SignalError, compute
from tradingdesk.tables import AgentRun, Bar, Observation, Signal, Triage

numbers = count()


@pytest.fixture
def add(sessions):
    """Store one tagged item, `age` days before T0."""
    with sessions.begin() as s:
        run = AgentRun(agent="triage", prompt_version="x", model="m", as_of=T0, inputs={},
                       input_evidence_ids=[], cost_usd=0, status="succeeded")
        s.add(run)
        s.flush()
        run_id = run.id

    def store(age, topics=("copper",), tickers=(), relevance=2, copy_key=None, risk="low", seen_at=T0,
              hours=1, **fields):
        n = next(numbers)
        fields = dict(source="wire", kind="news", title=f"Item {n}", text="", external_id=str(n),
                      author="Wire", first_seen_at=T0 - timedelta(days=age, hours=hours)) | fields
        with sessions.begin() as s:
            s.add(Triage(run_id=run_id, evidence_id=add_evidence(s, **fields)[0], seen_at=seen_at,
                         topics=list(topics), tickers=list(tickers), rejected_tickers=[],
                         event_type="supply", real_world_action=True, relevance=relevance,
                         manipulation_risk=risk, copy_key=copy_key or str(n)))
    return store


def measure(sessions, settings, as_of=T0):
    rows = compute(sessions, settings, as_of)
    json.dumps([r.detail for r in rows], allow_nan=False)
    return {(r.entity, r.name, r.source): r for r in rows}


def history(add, days=20, **fields):
    for age in range(1, days + 1):
        add(age, **fields)


def test_a_burst_scores_high_and_a_normal_day_does_not(sessions, settings, add):
    history(add, 20)
    add(0)
    quiet = measure(sessions, settings)["copper", "mention_z", "wire"]
    assert quiet.value == pytest.approx(0) and quiet.detail["expected"] == 1
    for _ in range(8):
        add(0)
    found = measure(sessions, settings, T0 + timedelta(seconds=1))
    assert found["copper", "mention_z", "wire"].value == pytest.approx(8)
    assert found["copper", "acceleration", "wire"].value > 2


def test_too_little_history_gives_no_score(sessions, settings, add):
    history(add, 5)
    add(0)
    row = measure(sessions, settings)["copper", "mention_z", "wire"]
    assert row.value is None and row.detail["missing"] == "6 more days of data needed"  # the first is partial


def test_days_without_data_are_not_zeros(sessions, settings, add):
    for age in range(0, 30, 2):  # the source was down every other day
        add(age)
    row = measure(sessions, settings)["copper", "mention_z", "wire"]
    assert row.detail["expected"] == 1 and row.detail["baseline_days"] == 13
    add(1, source="other")
    add(2, source="other")
    found = measure(sessions, settings, T0 + timedelta(seconds=1))["copper", "mention_z", "other"]
    assert found.detail["missing"] == "no data for the latest day"


def test_copied_posts_and_repeat_posters_count_once(sessions, settings, add):
    social = dict(source="bluesky", kind="social")
    history(add, 20, **social)
    for n in range(6):
        add(0, author=f"bot{n}", copy_key="same words", **social)
    for _ in range(4):
        add(0, author="loud", **social)
    add(0, author="promoter", risk="high", **social)
    detail = measure(sessions, settings)["copper", "mention_z", "bluesky"].detail
    assert (detail["count"], detail["authors"]) == (2, 2)


def test_spread_counts_outlets_and_ignores_noise(sessions, settings, add):
    for author in ("Wire", "Wire", "Post"):
        add(0, author=author)
    add(1, source="bluesky", kind="social", author="a")
    add(1, source="bluesky", kind="social", author="b")
    add(0, author="Spam", relevance=0)
    row = measure(sessions, settings)["copper", "source_spread", ""]
    assert row.value == 3 and row.detail["items"] == 5


def test_nothing_later_than_as_of_is_used(sessions, settings, add):
    history(add, 20)
    add(0)
    add(0, hours=-1)                                    # seen an hour after as_of
    add(0, seen_at=T0 + timedelta(hours=1))             # tagged an hour after as_of
    assert measure(sessions, settings)["copper", "mention_z", "wire"].detail["count"] == 1


def test_untagged_evidence_stops_the_run(sessions, settings):
    with sessions.begin() as s:
        add_evidence(s, source="wire", kind="news", title="New", text="", first_seen_at=T0)
    with pytest.raises(SignalError, match="1 items are not tagged"):
        compute(sessions, settings, T0)


def gdelt(sessions, settings, day, articles, total, version=None):
    version = version or query_version(settings.topics["tariffs"].gdelt)
    with sessions.begin() as s:
        s.add_all(Observation(source="gdelt", series=series, entity="tariffs", period_start=day, period_end=day,
                              version=version, value=value, first_seen_at=new_york(day) + timedelta(hours=30))
                  for series, value in (("articles", articles), ("all_articles", total)))


def test_gdelt_compares_shares_not_counts(sessions, settings):
    last = T0.date() - timedelta(days=2)
    for n in range(1, 25):
        if n % 5:  # GDELT leaves out whole days
            total = 2000 + 500 * n
            gdelt(sessions, settings, last - timedelta(days=n), total / 100, total)
    gdelt(sessions, settings, last, 20, 2000)      # the same share on a quiet day
    row = measure(sessions, settings)["tariffs", "mention_z", "gdelt"]
    assert row.value == pytest.approx(0) and row.detail["baseline_days"] == 20
    gdelt(sessions, settings, last + timedelta(days=1), 80, 2000)
    row = measure(sessions, settings, T0 + timedelta(days=1))["tariffs", "mention_z", "gdelt"]
    assert row.value > 10
    late = measure(sessions, settings, T0 + timedelta(days=9))["tariffs", "mention_z", "gdelt"]
    assert late.value is None and "no recent data" in late.detail["missing"]


LAST = datetime(2026, 12, 16).date()  # the trading day before T0


def trade(sessions, symbol, closes, volumes=None, last=LAST):
    day, rows = last, []
    for i, close in enumerate(reversed(closes)):
        while day.weekday() > 4:
            day -= timedelta(days=1)
        volume = volumes[-1 - i] if volumes else 1000
        rows.append(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=close, high=close,
                        low=close, close=close, volume=volume, first_seen_at=new_york(day, 20, 15)))
        day -= timedelta(days=1)
    with sessions.begin() as s:
        s.add_all(rows)


def wave(n, step=0.01):
    """A price that alternates up and down."""
    return [100 * (1 + step * (i % 2)) for i in range(n)]


def test_topics_ruled_out_later_are_not_measured(sessions, settings, add):
    add(0, topics=["earnings", "copper_supply"])
    names = {name for name, _, _ in measure(sessions, settings)}
    assert "copper_supply" in names and "earnings" not in names


def test_returns_volume_and_sector(sessions, settings, add):
    add(0, tickers=["ACME"])
    trade(sessions, "SPY", [100.0] * 60)
    trade(sessions, "XLB", wave(60))
    trade(sessions, "XLE", [100 * (1 + 0.01 * (i % 3 == 0)) for i in range(60)])
    trade(sessions, "ACME", [2 * p for p in wave(59)] + [260.0], [1000] * 59 + [5000])
    found = measure(sessions, settings)
    week = found["ACME", "return_5d", ""]
    assert week.value == pytest.approx(0.3) and week.detail["vs_market"] == pytest.approx(0.3)
    assert week.detail["sector_fund"] == "XLB"
    assert found["ACME", "volume_ratio", ""].value == 5
    assert found["ACME", "volume_ratio", ""].detail["market_ratio"] == 1


def test_a_known_split_is_not_a_crash(sessions, settings, add):
    add(0, tickers=["ACME"])
    trade(sessions, "SPY", [100.0] * 40)
    trade(sessions, "ACME", [100.0] * 38 + [10.0] * 2, [100] * 38 + [1000] * 2)
    found = measure(sessions, settings)
    assert found["ACME", "return_5d", ""].value == pytest.approx(-0.9)
    assert "split" in found["ACME", "return_5d", ""].detail["check"]
    with sessions.begin() as s:
        for day, ratio in ((LAST - timedelta(days=1), 10), (LAST + timedelta(days=5), 3)):  # one lies ahead
            s.add(Observation(source="massive_splits", series="split", entity="ACME", period_start=day,
                              period_end=day, value=ratio, first_seen_at=T0))
    found = measure(sessions, settings, T0 + timedelta(seconds=1))
    assert found["ACME", "return_5d", ""].value == pytest.approx(0)
    assert found["ACME", "volume_ratio", ""].value == pytest.approx(1)


def test_a_halted_stock_or_old_prices_give_no_return(sessions, settings, add):
    add(0, tickers=["ACME"])
    trade(sessions, "SPY", [100.0] * 40)
    trade(sessions, "ACME", [100.0] * 39, last=LAST - timedelta(days=1))
    row = measure(sessions, settings)["ACME", "return_1d", ""]
    assert row.value is None and "latest trading day" in row.detail["missing"]
    settings.watchlist = ["ACME"]
    row = measure(sessions, settings, T0 + timedelta(days=8))["ACME", "return_1d", ""]
    assert row.detail["missing"] == "no recent market prices"


def test_lead_gap_needs_rising_attention_and_flat_stocks(sessions, settings, add):
    history(add, 20, tickers=["ACME"])
    for _ in range(9):
        add(0, tickers=["ACME"])
    trade(sessions, "SPY", [100.0] * 60)
    trade(sessions, "ACME", wave(60))
    found = measure(sessions, settings)
    assert found["ACME", "lead_gap", ""].value == found["copper", "lead_gap", ""].value == pytest.approx(8)
    with sessions.begin() as s:
        s.execute(Bar.__table__.update().where(Bar.symbol == "ACME", Bar.start == new_york(LAST)).values(close=140))
    found = measure(sessions, settings, T0 + timedelta(seconds=1))
    assert found["ACME", "lead_gap", ""].value == 0


def test_crowding_shows_the_report_date(sessions, settings, add):
    add(0, tickers=["ACME"])
    with sessions.begin() as s:
        for series, value, day in (("short_shares", 40, 13), ("short_shares", 60, 30), ("days_to_cover", 6.5, 30),
                                   ("EntityCommonStockSharesOutstanding:shares", 200, 30)):
            when = datetime(2026, 11, day).date()
            s.add(Observation(source="x", series=series, entity="ACME", period_start=when, period_end=when,
                              value=value, first_seen_at=T0 - timedelta(days=3)))
    found = measure(sessions, settings)
    cover = found["ACME", "days_to_cover", ""]
    assert cover.value == 6.5 and cover.detail["settled"] == "2026-11-30"
    assert cover.detail["change_since_last_report"] == pytest.approx(0.5)
    assert found["ACME", "short_pct_of_shares", ""].value == pytest.approx(30)


def test_signals_are_stored_once_per_time(sessions, settings, add):
    add(0)
    rows = measure(sessions, settings)
    measure(sessions, settings)
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(Signal)) == len(rows)
