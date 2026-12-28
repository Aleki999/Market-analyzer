"""Other economies, geopolitical risk, shipping lanes and the map of companies."""

from datetime import timedelta
from types import SimpleNamespace as Item

import pytest

from deskapp import companymap, queries
from tradingdesk.tables import Observation

from test_app import NOW, filled, open_app  # noqa: F401


@pytest.fixture
def figure(sessions):
    def store(source, series, entity, days_ago, value, seen=NOW, version=""):
        day = NOW.date() - timedelta(days=days_ago)
        with sessions.begin() as s:
            s.add(Observation(source=source, series=series, entity=entity, period_start=day, period_end=day, value=value, first_seen_at=seen, version=version))
    return store


def test_lanes_compare_a_week_with_the_same_week_a_year_before(sessions, figure):
    for i in range(7):
        figure("shipping_lanes", "ships", "chokepoint1", 10 + i, 30)
        figure("shipping_lanes", "ships", "chokepoint1", 374 + i, 40)
        figure("shipping_lanes", "ships", "chokepoint2", 10 + i, 5)
        figure("shipping_lanes", "ships", "chokepoint3", 40 + i, 5)  # too old
    figure("shipping_lanes", "ships", "chokepoint1", 10, 37, version="corrected", seen=NOW + timedelta(seconds=0))
    with sessions() as s:
        lanes = queries.world(s, NOW).lanes
    assert [(lane.name, lane.ships, lane.change) for lane in lanes] == [("Suez Canal", 31, pytest.approx(-.225)), ("Panama Canal", 5, None)]


def test_risk_is_left_out_when_it_is_old_or_short(sessions, figure):
    for i in range(59):
        figure("geopolitical_risk", "risk", "", 30 + i, 100 + i % 2)
    with sessions() as s:
        assert queries.world(s, NOW).risk is None
    figure("geopolitical_risk", "risk", "", 89, 100)
    with sessions() as s:
        assert queries.world(s, NOW).risk.level == pytest.approx(100.5, abs=.1)
        assert queries.world(s, NOW + timedelta(days=60)).risk is None


def test_a_currency_needs_a_recent_rate_and_one_from_a_year_ago(sessions, figure):
    for code in ("USA", "JPN", "GBR"):
        figure("world_bank", "growth", code, 360, 2)
    figure("bank_of_canada", "cad_per", "USD", 3, 1.5)
    figure("bank_of_canada", "cad_per", "USD", 370, 1.2)
    figure("bank_of_canada", "cad_per", "JPY", 3, .01)
    with sessions() as s:
        found = {c.name: c for c in queries.world(s, NOW).economies}
    assert found["United States"].move == pytest.approx(.25) and found["Japan"].move is None and found["United Kingdom"].move is None
    assert found["Japan"].inflation is None and found["Japan"].growth.value == 2


def test_the_map_keeps_groups_apart_and_inside_the_picture():
    nodes = {k: Item(name=k, kind="listed", href=None) for k in "abcdefg"}
    ties = [Item(a=a, b=b, kind="supplier") for a, b in ("ab", "bc", "de", "aa")]
    p = companymap.draw(nodes, ties)
    assert len(p.nodes) == 7 and len(p.lines) == 3
    assert all(0 < n.x < p.width and 0 < n.y < p.height for n in p.nodes)
    near = min((a.x - b.x) ** 2 + (a.y - b.y) ** 2 for a in p.nodes for b in p.nodes if a.key != b.key)
    assert near > 40 ** 2 and vars(p.nodes[0]) == vars(companymap.draw(nodes, ties).nodes[0])
    many = companymap.draw({str(i): Item(name=str(i), kind="other", href=None) for i in range(80)}, [Item(a=str(i), b="0", kind="supplier") for i in range(1, 30)])
    assert many.left_out == 20 and {str(i) for i in range(30)} <= {n.key for n in many.nodes}
    assert companymap.draw({}, []) is None


def test_the_map_of_one_company_and_one_theme(filled, settings):
    with filled() as s:
        everything, one = queries.company_map(s, NOW), queries.company_map(s, NOW, ticker="RURL")
        theme = next(i for i, name in everything.themes.items() if "lead pipes" in name)
        pipes = queries.company_map(s, NOW, theme_id=theme)
    assert {n.name for n in one.picture.nodes} == {"Ruralink Pharmacies", "Skyferry Drones"}
    assert "buys from Skyferry Drones" in {t.words for t in one.ties}
    assert {n.name for n in pipes.picture.nodes if n.kind == "listed"} == {"Clearpath Pipe", "Brasswell Valves", "Trenchline Equipment"}
    app = open_app(filled, settings, demo=True)
    assert "No ties of this company" in app.get("/map?company=SPY").text and app.get("/map?company=%3Cb%3E&theme=x").status_code == 200
    page = app.get("/world").text
    assert "Suez Canal" in page and "Figures of" in page and "Average of 1985 to 2019" in page
