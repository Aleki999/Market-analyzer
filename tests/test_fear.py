"""The fear and volatility box on Home."""

from datetime import date, timedelta

import pytest

from deskapp import demo, fear, queries
from tradingdesk.tables import Observation

from test_app import NOW, TODAY, open_app

DAY = date(2026, 12, 24)


def series(values, end=DAY):
    return [(end - timedelta(days=len(values) - 1 - i), v) for i, v in enumerate(values)]


CALM, UP = series([20 + i % 5 for i in range(300)] + [10]), series([100 * 1.00001 ** (i * i) for i in range(400)])


def test_rank_is_the_place_in_the_past_year():
    assert fear.rank([*range(200), 500]) == 100 and fear.rank([*range(200), -1]) == 0
    assert fear.rank([*range(200), 50]) == pytest.approx(25.25)
    assert fear.rank([*range(100), 50]) is None  # too short a past
    assert fear.rank([1000] * 300 + [*range(252), 500]) == 100  # older days don't count


def test_calm_rising_market_is_greed_and_the_reverse_is_fear():
    down = series([100 * .99999 ** (i * i) for i in range(400)])
    calm = fear.reading(DAY, CALM, UP, CALM, [UP] * 11)
    assert calm.score > 75 and calm.word == "Extreme greed" and calm.vix == 10 and calm.vix_change == pytest.approx(-14)
    assert calm.daily == pytest.approx(10 / 252 ** .5) and "11 of 11" in calm.parts[3].text
    nervous = series([20 + i % 5 for i in range(300)] + [60])
    scared = fear.reading(DAY, nervous, down, nervous, [down] * 11)
    assert scared.score < 25 and scared.word == "Extreme fear" and "below" in scared.parts[1].text


def test_a_market_without_a_vix_is_read_from_prices():
    down = series([100 * .99999 ** (i * i) for i in range(400)])
    good, bad = fear.from_prices(DAY, UP, [UP] * 12, "Stocks"), fear.from_prices(DAY, down, [down] * 12, "Stocks")
    assert good.score > bad.score and "12 of 12" in good.parts[2].text and "below" in bad.parts[1].text and good.daily is not None
    assert fear.from_prices(DAY, UP, [UP] * 5, "Stocks").score is None and fear.from_prices(DAY + timedelta(days=8), UP, [UP] * 12, "Stocks") is None
    later = [*UP, (DAY + timedelta(days=1), 9999)]
    assert fear.price_parts(DAY, later, [later] * 12, "Stocks") == good.parts


def test_words_change_at_their_limits():
    assert [fear.word(n) for n in (0, 24, 25, 45, 55, 75, 100)] == [
        "Extreme fear", "Extreme fear", "Fear", "Neutral", "Greed", "Extreme greed", "Extreme greed"]


def test_missing_and_old_figures_are_never_filled_in():
    assert fear.reading(DAY, [], [], [], []) is None
    two = fear.reading(DAY, CALM, UP, [], [])
    assert two.score is None and two.word is None and two.parts[2].score is None and two.vix == 10
    assert fear.reading(DAY, CALM, UP, CALM, []).score is not None
    assert fear.reading(DAY + timedelta(days=8), CALM, UP, CALM, [UP] * 11) is None
    assert fear.reading(DAY, [], UP, CALM, [UP] * 11).vix is None


def test_later_figures_change_nothing_earlier():
    before = fear.parts(DAY, CALM, UP, CALM, [UP] * 11)
    later = [[*rows, (DAY + timedelta(days=1), 9999)] for rows in (CALM, UP)]
    assert fear.parts(DAY, later[0], later[1], later[0], [later[1]] * 11) == before


def test_actual_swings_match_the_scale_of_the_vix():
    closes = [100.0]
    for i in range(20):
        closes.append(closes[-1] * (1.01 if i % 2 else 1 / 1.01))
    assert fear.swings(series(closes)) == pytest.approx(100 * 252 ** .5 * .00995 * (20 / 19) ** .5, rel=1e-3)
    assert fear.swings(series(closes[:15])) is None


def test_home_shows_the_box_with_what_is_known(sessions, settings):
    app = open_app(sessions, settings)
    assert "Fear and greed" not in app.get("/").text
    with sessions.begin() as s:
        for version, value, seen in (("a", 99, NOW), ("b", 17.4, NOW), ("c", 55, NOW + timedelta(days=1))):
            s.add(Observation(source="fred", series="VIXCLS", period_start=TODAY, period_end=TODAY, version=version, value=value, first_seen_at=seen))
    page = app.get("/").text
    assert "Not enough recent data for a score yet" in page and ">17.4</b> VIX" in page
    with sessions.begin() as s:
        s.query(Observation).delete()
    demo.fill(sessions, settings, NOW)
    with sessions() as s:
        shown = queries.market_fear(s, NOW)
    assert all(p.score is not None for p in shown.parts) and shown.week_ago is not None
    assert "What is behind the score" in app.get("/").text


def test_the_agents_do_not_see_the_market_figures(settings):
    assert not {"VIXCLS", "SP500"} & set(settings.fred_series)
