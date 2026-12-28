"""World events: noticing them, what Claude makes of them, alerts, and the names of news sites in titles."""

import gzip
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import FakeClaude, reply
from sqlalchemy import select
from test_breaking import NOW, every, go, market, store  # noqa: F401
from test_collectors import Web, env, web  # noqa: F401

from tradingdesk import world_events
from tradingdesk.breaking import Names, sift, stocks, without_site
from tradingdesk.collectors.breaking import look_up_event
from tradingdesk.tables import Asset, Evidence, Watched, WorldEvent
from tradingdesk.triage import waiting as waiting_for_triage
from tradingdesk.world_events import Tally, read_event, same_subject, tell, unread

QUAKE = ("Earthquake hits Ruritania's main port", "Ruritania port closed after strong earthquake", "Dozens hurt as earthquake shakes Ruritania")


def articles(count, titles=QUAKE, start=0, at=NOW - timedelta(minutes=30)):
    return [dict(title=f"{titles[i % len(titles)]} - Site {i} News", url=f"https://s{i}.test/a", domain=f"s{i}.test", lang="en", desc="The port is shut.",
                 date=at.isoformat()) for i in range(start, start + count)]


def filled(settings, items, state=None):
    tally = Tally(state or {}, settings)
    for a in items:
        tally.add(a, NOW - timedelta(minutes=10))
    return tally


# --- names of news sites


@pytest.mark.parametrize("title, left", [
    ("Trump says US launched strike | Cedar News", "Trump says US launched strike"),
    ("US launches strike on port, Trump says - Local News 8", "US launches strike on port, Trump says"),
    ("Railways bill passed today - Trak.in - Indian Business of Tech", "Railways bill passed today"),
    ("Acme - Bolt merger approved", "Acme - Bolt merger approved"),
    ("Shares fall as Acme cuts its outlook - and analysts warn that more bad news will come", "Shares fall as Acme cuts its outlook - and analysts warn that more bad news will come")])
def test_the_site_is_cut_off_a_title(title, left):
    assert without_site(title) == left


def test_a_site_is_not_taken_for_a_company(market, settings):  # noqa: F811
    with market.begin() as s:
        s.add(Asset(symbol="NWS", name="News Corporation", kind="CS", exchange="X", first_seen_at=NOW))
        s.add(Watched(ticker="NWS", added_at=NOW))
    item = store(market, "Crews order residents out after house fire | Cedar News", source="world_news")
    assert sift(market, settings, NOW) == []
    with market() as s:
        assert Names(s, settings, stocks(s, settings, NOW)).find("Murdoch's News Corp agrees to buy a smaller rival publisher") == ["NWS"]
        assert item


# --- noticing


def test_a_subject_that_is_suddenly_everywhere_is_an_event(settings):
    ((subject, sites, reports),) = filled(settings, articles(45)).events(NOW)
    assert (subject, sites) == ("Ruritania", 45)
    assert len(reports) == 3 and len({r.site for r in reports}) == 3  # one of each report, not 45 copies
    assert filled(settings, articles(39)).events(NOW) == []


def test_daily_coverage_of_a_long_war_is_no_event(settings):
    hours = {f"{NOW - timedelta(hours=h):%Y%m%d%H}": {"sites": 100, "words": {"Ruritania": 60}} for h in range(2, 14)}
    assert filled(settings, articles(45), {"hours": hours}).events(NOW) == []
    quiet = {h: {"sites": 100, "words": {"Ruritania": 5}} for h in hours}
    assert [e[0] for e in filled(settings, articles(45), {"hours": quiet}).events(NOW)] == ["Ruritania"]


def test_the_tally_survives_between_looks_and_forgets_old_reports(settings):
    first = filled(settings, articles(25)).state(NOW)
    second = filled(settings, articles(25, start=25), json.loads(json.dumps(first)))
    assert [e[1] for e in second.events(NOW)] == [50]
    later = second.state(NOW + timedelta(hours=2))
    assert later["reports"] == [] and sum(h["words"].get("Ruritania", 0) for h in later["hours"].values()) == 50


def test_country_and_people_are_one_subject():
    assert same_subject("Cuba", "Cuban") and same_subject("Ukrainian", "Ukraine") and not same_subject("Iran", "Iraq")


def load(web, items):  # noqa: F811
    web.add("gal.json.gz", httpx.Response(200, content=gzip.compress("\n".join(map(json.dumps, items)).encode())))


def test_the_collector_stores_an_event_once_and_only_for_the_monitor(market, settings, env, web):  # noqa: F811
    load(web, articles(45))
    go(market, settings, env, web, "headlines"), go(market, settings, env, web, "headlines")
    (event,) = every(market, WorldEvent)
    rows = every(market, Evidence)
    assert event.subject == "Ruritania" and event.evidence_ids == [r.id for r in rows] and {r.source for r in rows} == {"world_events"}
    now = datetime.now(UTC)
    assert sift(market, settings, now) == []
    with market() as s:
        assert waiting_for_triage(s, settings, now) == []


def test_the_owner_can_name_a_subject_himself(market, settings, env, web):  # noqa: F811
    load(web, articles(3))
    assert look_up_event(market, settings, env, "Atlantis", NOW, make_http=web) is None
    event = look_up_event(market, settings, env, "ruritania", NOW, make_http=web)
    assert every(market, WorldEvent)[0].id == event


# --- what Claude makes of it


def claude(**changes):
    def answer(request):
        sent = json.loads(request["messages"][0]["content"])
        return reply(json.dumps(dict(
            headline="A strong earthquake shut Ruritania's main port.", is_new=True, importance=3,
            effects=[{"company": "Acme", "ticker": "ACME", "direction": "bearish", "why": "It ships through the port.", "tie": "direct"},
                     {"company": "Zebra", "ticker": "ZZZZ", "direction": "bullish", "why": "Unlisted.", "tie": "direct"},
                     {"company": "Tiny Mines", "ticker": "TINY", "direction": "bullish", "why": "Hardly trades.", "tie": "direct"},
                     {"company": "Market fund", "ticker": "SPY", "direction": "bearish", "why": "Trade slows.", "tie": "indirect"}],
            claims=[{"statement": "The port is shut", "evidence_id": sent["evidence"][0]["id"], "quote": "The port is shut"}]) | changes))
    return FakeClaude(answer)


def event(sessions, titles=QUAKE, **changes):
    ids = [store(sessions, t, source="world_events", text="The port is shut.", author=f"s{i}.test", url=f"https://s{i}.test/1") for i, t in enumerate(titles)]
    with sessions.begin() as s:
        row = WorldEvent(**dict(subject="Ruritania", sites=50, evidence_ids=ids, found_at=NOW) | changes)
        s.add(row)
        s.flush()
        return row.id


def test_an_event_names_real_companies_and_is_told_once(market, settings):  # noqa: F811
    item, sent = event(market), []
    assert unread(market, settings, NOW) == [item]
    assert read_event(market, settings, claude(), item, clock=lambda: NOW) is None and unread(market, settings, NOW) == []
    (row,) = every(market, WorldEvent)
    assert [e["ticker"] for e in row.effects] == ["ACME", "SPY"] and row.confirmed_by == "outlets"
    assert tell(market, settings, sent.append, NOW) == 1 and tell(market, settings, sent.append, NOW) == 0
    assert "Could hurt: Acme (ACME)" in sent[0] and "Claude's judgment" in sent[0] and "Could help" not in sent[0]


@pytest.mark.parametrize("changes, reason", [
    (dict(is_new=False), "not new"), (dict(importance=1), "not important for stocks"), (dict(effects=[]), "no listed company"),
    (dict(claims=[{"statement": "x", "evidence_id": 1, "quote": "nobody ever wrote this"}]), "no quote held up")])
def test_weak_answers_are_left_out(market, settings, changes, reason):  # noqa: F811
    assert read_event(market, settings, claude(**changes), event(market), clock=lambda: NOW) == reason
    assert tell(market, settings, pytest.fail, NOW) == 0


def test_smaller_events_are_told_only_about_followed_companies(market, settings):  # noqa: F811
    read_event(market, settings, claude(importance=2), event(market), clock=lambda: NOW)
    assert tell(market, settings, pytest.fail, NOW) == 0
    with market.begin() as s:
        s.add(Watched(ticker="ACME", added_at=NOW))
    assert tell(market, settings, lambda m: None, NOW) == 1


def test_one_outlet_does_not_confirm_an_event_and_claude_hears_what_was_told(market, settings):  # noqa: F811
    read_event(market, settings, claude(), event(market, QUAKE[:1], found_at=NOW - timedelta(hours=7)), clock=lambda: NOW)
    assert tell(market, settings, pytest.fail, NOW) == 0
    client = claude()
    read_event(market, settings, client, event(market, QUAKE[1:]), clock=lambda: NOW)
    sent = json.loads(client.requests[0]["messages"][0]["content"])
    assert sent["inputs"]["already_reported"][0]["headline"] == "A strong earthquake shut Ruritania's main port."


def test_the_same_subject_waits_and_the_day_has_a_limit(market, settings):  # noqa: F811
    def wanted(subject):
        with market() as s:
            return world_events.wanted(s, settings, subject, NOW)
    event(market, found_at=NOW - timedelta(minutes=1))
    assert not wanted("Ruritanian") and wanted("Atlantis")
    settings.monitor.world.per_day = 1
    assert not wanted("Atlantis")
