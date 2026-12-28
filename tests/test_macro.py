import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import select

from tradingdesk.agents import AgentFailed, BudgetExceeded, run_agent
from tradingdesk.evidence import add_evidence
from tradingdesk.macro import MacroError, macro, outlets
from tradingdesk.records import ResearchNotes
from tradingdesk.tables import AgentRun, CalendarEvent, Evidence, Observation, Signal, Theme, ThemeUpdate, Triage

ORDER = "Example Utility said it ordered 40 transformers for delivery in 2028."
PAGE = "The agency said lead times for large transformers reached 140 weeks."
AREAS = ["growth_inflation_jobs_credit", "central_banks", "trade_and_foreign_affairs",
         "regulation_spending_courts", "technology_and_events", "industry_trends"]


def claim(evidence_id=1, quote="ordered 40 transformers"):
    return {"statement": "A utility ordered transformers.", "evidence_id": evidence_id, "quote": quote}


def theme(name="Utilities order transformers years ahead", theme_id=None, claims=None, **changes):
    return {"theme_id": theme_id, "name": name, "summary": "Power demand.", "stage": "emerging",
            "direction": "bullish", "gains": ["electrical equipment"], "loses": [], "horizon_days": 60,
            "expected_signs": ["more orders"], "disproof": "orders cancelled", "change": "new",
            "confidence": 0.6, "claims": [claim()] if claims is None else claims} | changes


def report(*themes, ended=(), upcoming=()):
    return json.dumps({"overview": [{"area": a, "claims": []} for a in AREAS], "themes": list(themes),
                       "upcoming": list(upcoming), "ended": list(ended)})


def fetched(url="https://agency.example/report", text=PAGE, kind="text"):
    return NS(type="web_fetch_tool_result", content=NS(type="web_fetch_result", url=url, content=NS(
        title="Report", source=NS(type=kind, data=text))))


def cited(url, passage):
    return NS(type="text", text="Found it. ", citations=[
        NS(type="web_search_result_location", url=url, title="Wire", cited_text=passage)])


class Claude(FakeClaude):
    """Answers the research call with `notes` and the write-up call with `written`."""

    def __init__(self, written, notes=None):
        super().__init__(lambda r: self.notes if "tools" in r else reply(self.written))
        self.written, self.notes = written, notes or reply("Notes.", searches=2, before=[fetched()])

    def shown(self, n=-1):
        return json.loads(self.requests[n]["messages"][0]["content"])


@pytest.fixture
def add(sessions):
    def store(at, relevance=2, risk="low", signals=True, **fields):
        with sessions.begin() as s:
            run = AgentRun(agent="triage", prompt_version="x", model="m", as_of=at, inputs={},
                           input_evidence_ids=[], cost_usd=0, status="succeeded", started_at=at)
            s.add(run)
            s.flush()
            eid, _ = add_evidence(s, **(dict(source="wire", kind="news", title=f"Order {at}", text=ORDER,
                                             external_id="1", first_seen_at=at) | fields))
            s.add(Triage(run_id=run.id, evidence_id=eid, seen_at=at, topics=["power_grid"], tickers=[],
                         rejected_tickers=[], event_type="demand", real_world_action=True,
                         relevance=relevance, manipulation_risk=risk))
            if signals:
                s.add_all([Signal(as_of=at, entity_type="topic", entity="power_grid", name="mention_z",
                                  value=4.0, detail={}),
                           Signal(as_of=at, entity_type="topic", entity="tariffs", name="mention_z",
                                  value=None, detail={"missing": "x"})])
        return eid
    return store


def all_rows(sessions, table):
    with sessions() as s:
        return s.scalars(select(table).order_by(table.id)).all()


def recent():
    return datetime.now(UTC) - timedelta(minutes=5)


def test_live_run_searches_saves_pages_and_writes_themes(sessions, settings, add):
    add(recent())
    client = Claude(report(theme(claims=[claim(), claim(2, "reached 140 weeks")])))
    result = macro(sessions, settings, client)
    assert result.pages == 1 and result.dropped_claims == []
    page = all_rows(sessions, Evidence)[1]
    assert (page.kind, page.url, page.author, page.text) == (
        "web", "https://agency.example/report", "agency.example", PAGE)
    research, written = client.requests
    assert [t["max_uses"] for t in research["tools"]] == [6, 8] and "format" not in research["output_config"]
    assert "tools" not in written and client.shown()["inputs"]["research_notes"] == "Notes."
    assert client.shown()["evidence"][1]["url"] == page.url
    signals = client.shown()["inputs"]["signals"]
    assert [s["about"] for s in signals["mention_z"]] == ["topic power_grid"] and signals["mention_z_missing"] == 1
    update, = all_rows(sessions, ThemeUpdate)
    assert (update.theme_id, update.rank, update.stage, len(update.claims)) == (1, 1, "emerging", 2)
    # Two calls at $0.008 each, and two searches at one cent.
    assert result.cost_usd == Decimal("0.036")
    runs = {r.agent: r for r in all_rows(sessions, AgentRun)}
    assert runs["macro_research"].cost_usd == Decimal("0.028")
    assert runs["macro_research"].tokens["web_searches"] == 2


def test_replay_never_searches_and_sees_only_its_past(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    late = add(T0 + timedelta(hours=1), text="Something from the future happened later.", signals=False)
    client = Claude(report(theme()))
    result = macro(sessions, settings, client, as_of=T0)
    assert not result.searched and len(client.requests) == 1 and "tools" not in client.requests[0]
    assert late not in [e["id"] for e in client.shown()["evidence"]]
    assert all_rows(sessions, Theme)[0].first_seen_at == T0


def test_replay_before_existing_themes_is_refused(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    client = Claude(report(theme()))
    macro(sessions, settings, client, as_of=T0)
    with pytest.raises(MacroError, match="separate database"):
        macro(sessions, settings, client, as_of=T0 - timedelta(minutes=1))
    assert len(client.requests) == 1


def test_a_theme_keeps_its_id_and_history(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    client = Claude(report(theme()))
    macro(sessions, settings, client, as_of=T0)
    day2, day3 = T0 + timedelta(days=1), T0 + timedelta(days=2)
    again = add(day2 - timedelta(hours=1))
    client.written = report(theme("Grid equipment runs short", theme_id=1, stage="building", claims=[claim(again)]),
                            theme("Copper smelters close", claims=[claim(again)]))
    result = macro(sessions, settings, client, as_of=day2)
    assert client.shown()["inputs"]["earlier_themes"][0]["theme_id"] == 1
    assert [(i, new) for i, new, _ in result.themes] == [(1, False), (2, True)]
    # Called new, but with nearly the same words as the latest name of theme 1.
    third = add(day3 - timedelta(hours=1))
    client.written = report(theme("Grid equipment runs short.", claims=[claim(third)]),
                            ended=[{"theme_id": 2, "reason": "reopened"}])
    assert [(i, new) for i, new, _ in macro(sessions, settings, client, as_of=day3).themes] == [(1, False)]
    assert [(u.theme_id, u.stage) for u in all_rows(sessions, ThemeUpdate)] == [
        (1, "emerging"), (1, "building"), (2, "emerging"), (1, "emerging")]
    assert all_rows(sessions, Theme)[0].name == "Utilities order transformers years ahead"


@pytest.mark.parametrize("written", [
    report(theme(theme_id=7)), report(ended=[{"theme_id": 7, "reason": ""}]),
    report(*[theme(f"Theme {i}") for i in range(9)])])
def test_an_impossible_reply_is_rejected(sessions, settings, add, written):
    add(T0 - timedelta(hours=1))
    with pytest.raises(AgentFailed):
        macro(sessions, settings, Claude(written), as_of=T0)
    assert all_rows(sessions, Theme) == []


def test_unsupported_themes_and_events_are_discarded(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    fake = claim(quote="ordered 900 transformers")
    client = Claude(report(theme(claims=[fake]), theme("Real"),
                           upcoming=[{"day": "2026-12-20", "event": "Vote", "claims": [fake]}]))
    result = macro(sessions, settings, client, as_of=T0)
    assert result.unsupported_themes == ["Utilities order transformers years ahead"]
    assert [t.name for t in all_rows(sessions, Theme)] == ["Real"]
    assert result.report.upcoming == [] and len(result.dropped_claims) == 2


def test_only_relevant_and_quotable_evidence_is_shown(sessions, settings, add):
    good = add(T0 - timedelta(hours=1))
    add(T0 - timedelta(hours=2), relevance=1, signals=False, text="Dull but true news of the day.")
    add(T0 - timedelta(hours=3), risk="high", signals=False, text="This stock will surely double.")
    add(T0 - timedelta(hours=4), kind="social", signals=False, text="posted by someone")
    add(T0 - timedelta(days=3), signals=False, text="Old news from before the last overview.")
    client = Claude(report())
    macro(sessions, settings, client, as_of=T0)
    assert [e["id"] for e in client.shown()["evidence"]] == [good]


def test_missing_or_old_inputs_stop_the_run(sessions, settings, add):
    client = Claude(report())
    with pytest.raises(MacroError, match="no signals"):
        macro(sessions, settings, client, as_of=T0)
    add(T0 - timedelta(hours=25))
    with pytest.raises(MacroError, match="no signals"):
        macro(sessions, settings, client, as_of=T0)
    add(T0 - timedelta(hours=1), relevance=0, text="Nothing of note took place.")
    with pytest.raises(MacroError, match="no relevant"):
        macro(sessions, settings, client, as_of=T0)
    assert client.requests == []


def test_calendar_is_as_it_was_known(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    day = date(2026, 12, 18)
    with sessions.begin() as s:
        for name, seen, gone in (("CPI", -5, None), ("Moved later", -5, 1), ("Moved before", -5, -1),
                                 ("Added later", 1, None)):
            s.add(CalendarEvent(source="x", name=name, day=day, first_seen_at=T0 + timedelta(days=seen),
                                withdrawn_at=None if gone is None else T0 + timedelta(days=gone)))
        s.add(CalendarEvent(source="x", name="Far off", day=day + timedelta(days=40), first_seen_at=T0))
    result = macro(sessions, settings, Claude(report()), as_of=T0)
    assert [e["event"] for e in result.calendar] == ["CPI", "Moved later"]


def test_official_figures_are_the_ones_known_then(sessions, settings, add):
    add(T0 - timedelta(hours=1))
    with sessions.begin() as s:
        for series, day, value, version, seen in (
                ("consumer_prices", date(2025, 11, 1), 300, "a", -300),
                ("consumer_prices", date(2026, 10, 1), 308, "a", -30),
                ("consumer_prices", date(2026, 11, 1), 312, "a", -3),
                ("consumer_prices", date(2026, 11, 1), 309, "b", -1),
                ("consumer_prices", date(2026, 11, 1), 330, "c", 1),
                ("treasury_10y", date(2026, 12, 11), 5.04, "a", -1)):
            s.add(Observation(source="bls" if series == "consumer_prices" else "fed", series=series,
                              period_start=day, period_end=day, value=value,
                              version=version, first_seen_at=T0 + timedelta(days=seen)))
    client = Claude(report())
    treasury, prices = macro(sessions, settings, client, as_of=T0).figures
    assert (prices["value"], prices["previous"], prices["percent_change_on_year"]) == (309, 308, 3.0)
    assert treasury["value"] == 5.04 and "previous" not in treasury
    assert client.shown()["inputs"]["official_figures"] == [treasury, prices]


def test_articles_from_one_site_are_one_source():
    same = [Evidence(source="wire", url=f"https://{host}/{n}") for n, host in enumerate(("www.fool.com", "fool.com"))]
    assert outlets(same) == ["fool.com"]
    assert outlets([*same, Evidence(source="sec_press")]) == ["fool.com", "sec_press"]


# --- web search in the runner


def research(sessions, settings, client):
    return run_agent(sessions, settings, client, "macro_research", ResearchNotes, inputs={}, evidence_ids=[])


def test_a_paused_turn_is_continued_and_fully_billed(sessions, settings):
    paused = reply("Searching.", "pause_turn", searches=1, before=[fetched()])
    done = reply("Final notes.", searches=2, before=[
        cited("https://wire.example/a", "a passage"), cited("https://wire.example/a", "another passage"),
        cited("https://agency.example/report", "already opened"), fetched(text="JVBERi0", kind="base64"),
        NS(type="web_fetch_tool_result", content=NS(type="web_fetch_tool_result_error"))])
    answers = [paused, done]
    client = FakeClaude(lambda r: answers.pop(0))
    result = research(sessions, settings, client)
    assert client.requests[1]["messages"][1] == {"role": "assistant", "content": paused.content}
    assert client.requests[1]["tools"] == client.requests[0]["tools"]
    assert result.output.text == "Final notes." and result.cost_usd == Decimal("0.046")
    assert [(p.url, p.text) for p in result.pages] == [
        ("https://agency.example/report", PAGE), ("https://wire.example/a", "a passage\nanother passage")]


def test_endless_pauses_stop(sessions, settings):
    client = FakeClaude(reply("...", "pause_turn"))
    with pytest.raises(AgentFailed, match="pause_turn"):
        research(sessions, settings, client)
    assert len(client.requests) == 6


def test_pausing_stops_once_the_reserve_is_spent(sessions, settings):
    client = FakeClaude(reply("...", "pause_turn", input_tokens=2_000_000))
    with pytest.raises(AgentFailed):
        research(sessions, settings, client)
    assert len(client.requests) == 1
    assert all_rows(sessions, AgentRun)[0].cost_usd > 8


def test_searching_reserves_for_repeated_reading(sessions, settings):
    settings.budget.daily_cap_usd = 1
    client = FakeClaude(reply("x"))
    with pytest.raises(BudgetExceeded):
        research(sessions, settings, client)
    assert client.requests == []
