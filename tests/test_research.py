import json
from datetime import timedelta

import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import select
from test_chains import claim, link, ranked, rows, shown, trade, wobble, world  # noqa: F401

from tradingdesk.evidence import add_evidence
from tradingdesk.research import ResearchError, research, review_again
from tradingdesk.tables import AgentRun, Observation, Thesis, Triage, Verdict


def thesis(**changes):
    return {"ticker": "COIL", "stance": "bullish", "trade_type": "fundamental", "probability": 0.63,
            "benchmark": "XLI", "horizon_days": 60, "summary": "Orders rise.", "catalysts": ["results"],
            "counterargument": "Steel costs rise too.", "invalidation": "orders fall", "crowding_risk": "low",
            "claims": [claim()]} | changes


def verdict(**changes):
    return {"verdict": "weaken", "adjusted_probability": 0.55, "reasons": ["One order is small."],
            "failed_claims": [], "claims": []} | changes


class Claude(FakeClaude):
    """Tells the three agents apart by the request."""

    def __init__(self, written=None, judged=None):
        super().__init__(self.answer)
        self.written, self.judged, self.roles = written or thesis(), judged or verdict(), []

    def answer(self, request):
        role = ("research" if "tools" in request else
                "skeptic" if "thesis" in json.loads(request["messages"][0]["content"])["inputs"] else "author")
        self.roles.append(role)
        return reply("Notes." if role == "research" else json.dumps(self.written if role == "author" else self.judged))


@pytest.fixture
def picked(world, settings):  # noqa: F811
    """COIL is selected for one theme."""
    trade(world, "SPY", [100.0] * 60)
    trade(world, "COIL", wobble(50), shares=100_000_000)
    assert ranked(world, settings, link("a"))["COIL"].selected
    return world


def test_a_candidate_gets_a_forecast_and_a_blind_review(picked, settings):
    client = Claude(judged=verdict(claims=[claim("earns 62% of its revenue")]))
    job = research(picked, settings, client, as_of=T0)
    assert client.roles == ["author", "skeptic"] and len(job.done) == 1
    saved, = rows(picked, Thesis)
    assert (saved.ticker, saved.probability, saved.link_id, saved.created_at) == ("COIL", 0.63, 1, T0)
    review, = rows(picked, Verdict)
    assert (review.thesis_id, review.adjusted_probability, len(review.claims)) == (saved.id, 0.55, 1)
    author, skeptic = shown(client, 0), shown(client, 1)
    assert skeptic["evidence"] == author["evidence"]
    seen = json.dumps(skeptic["inputs"])
    assert "0.63" not in seen and "Steel costs" not in seen and "probability" not in seen
    assert "confidence" not in json.dumps(author["inputs"]) and "confidence" not in seen
    assert skeptic["inputs"]["thesis"]["claims"][0]["number"] == 1
    # Done for a week, then a new row replaces it.
    assert research(picked, settings, client, as_of=T0 + timedelta(minutes=1)).done == []


def test_a_live_run_searches_first(picked, settings, monkeypatch):
    monkeypatch.setattr("tradingdesk.research.STALE", timedelta(days=5000))
    client = Claude()
    job = research(picked, settings, client)
    assert client.roles == ["research", "author", "skeptic"] and job.done[0].verdict.verdict == "weaken"
    assert shown(client, 1)["inputs"]["research_notes"] == "Notes."
    assert "research_notes" not in shown(client)["inputs"]


def test_no_view_is_stored_and_not_reviewed(picked, settings):
    client = Claude(thesis(stance="no_view", probability=0.5, claims=[]))
    job = research(picked, settings, client, as_of=T0)
    assert client.roles == ["author"] and job.done[0].verdict is None and len(rows(picked, Thesis)) == 1


@pytest.mark.parametrize("wrong", [
    {"ticker": "SHTM"}, {"benchmark": "DOGE"}, {"probability": 0.4}, {"trade_type": "sentiment"},
    {"horizon_days": 5}, {"trade_type": "event", "horizon_days": 200}, {"claims": [claim("not in the text at all")]}])
def test_an_impossible_or_unsupported_forecast_is_not_stored(picked, settings, wrong):
    job = research(picked, settings, Claude(thesis(**wrong)), as_of=T0)
    assert job.done == [] and len(job.failed) == 1 and job.cost_usd > 0
    assert rows(picked, Thesis) == []


def test_a_thesis_whose_claims_all_fail_is_rejected(picked, settings):
    verdict_, = [f.verdict for f in research(picked, settings, Claude(judged=verdict(
        verdict="pass", failed_claims=[1])), as_of=T0).done]
    assert verdict_.verdict == "reject" and verdict_.failed_claims == ["s"]


def test_an_unfinished_review_goes_first_next_time(picked, settings):
    client = Claude(judged=verdict(failed_claims=[9]))
    job = research(picked, settings, client, as_of=T0)
    assert job.done[0].verdict is None and "COIL" in job.failed[0] and rows(picked, Verdict) == []
    client.judged, client.roles = verdict(), []
    job = research(picked, settings, client, as_of=T0 + timedelta(minutes=1))
    assert client.roles == ["skeptic"] and job.done[0].verdict and len(rows(picked, Thesis)) == 1


def test_the_budget_stops_the_run(picked, settings):
    settings.budget.daily_cap_usd = 0
    job = research(picked, settings, Claude(), as_of=T0)
    assert job.waiting == ["COIL"] and "daily cap" in job.stopped_by and rows(picked, Thesis) == []


def test_old_candidates_and_rewritten_history_are_refused(picked, settings):
    with pytest.raises(ResearchError, match="desk candidates"):
        research(picked, settings, Claude(), as_of=T0 + timedelta(days=5))
    research(picked, settings, Claude(), as_of=T0 + timedelta(hours=1))
    with pytest.raises(ResearchError, match="separate database"):
        research(picked, settings, Claude(), as_of=T0)


def test_the_dossier_holds_accounts_and_reports_known_then(picked, settings):
    def fact(s, start, end, value, version, seen):
        s.add(Observation(source="sec_facts", series="Revenues:USD", entity="COIL", period_start=start, period_end=end,
                          value=value, version=version, first_seen_at=T0 + timedelta(days=seen)))
    quarter = (T0.date() - timedelta(days=168), T0.date() - timedelta(days=77))
    with picked.begin() as s:
        fact(s, *quarter, 100, "a", -40)
        fact(s, *quarter, 110, "b", -10)  # restated
        fact(s, *quarter, 999, "c", 1)
        fact(s, quarter[0] - timedelta(days=90), quarter[1], 210, "a", -40)  # half a year is left out
        body = "Intro. " * 2000 + "There is substantial doubt and going concern risk." + " Filler." * 2000
        filing, _ = add_evidence(s, source="sec_filings", kind="filing", title="COILWORKS INC: 10-Q", tickers=["COIL"],
                                 text=body, external_id="q", published_at=T0 - timedelta(days=40),
                                 first_seen_at=T0 - timedelta(days=39))
        for n, (kind, risk, seen) in enumerate((("social", "low", -1), ("news", "high", -1), ("news", "low", 1))):
            eid, _ = add_evidence(s, source="wire", kind=kind, title=f"Hidden {n}", text=f"Hidden item {n} " * 9,
                                  external_id=f"h{n}", first_seen_at=T0 + timedelta(days=seen))
            s.add(Triage(run_id=1, evidence_id=eid, seen_at=T0 - timedelta(hours=1), topics=[], tickers=["COIL"],
                         rejected_tickers=[], event_type="other", real_world_action=False, relevance=2,
                         manipulation_risk=risk))
    client = Claude()
    research(picked, settings, client, as_of=T0)
    seen = shown(client, 0)
    assert seen["inputs"]["accounts"] == {"Revenues:USD": {"quarters_ending": {quarter[1].isoformat(): 110}}}
    assert {e["id"] for e in seen["evidence"]} == {filing, 1}
    text, = [e["text"] for e in seen["evidence"] if e["id"] == filing]
    assert "going concern" in text and len(text) < 2000
    with picked() as s:
        assert set(s.scalars(select(AgentRun).where(AgentRun.agent == "skeptic")).one().input_evidence_ids) == {filing, 1}


def test_both_agents_are_given_the_end_date_in_trading_days(picked, settings):
    client = Claude()
    research(picked, settings, client, as_of=T0)
    author, skeptic = shown(client, 0)["inputs"], shown(client, 1)["inputs"]
    # Day 1 is 17 December 2026, since T0 is before the opening. Four holidays follow.
    assert author["horizon_ends"]["1"] == "2026-12-17" and author["horizon_ends"]["60"] == "2027-03-16"
    assert skeptic["thesis"]["horizon_ends_on"] == "2027-03-16" and "horizon_ends" not in skeptic


def test_newer_macro_facts_reach_both_agents(picked, settings):
    with picked.begin() as s:
        new, _ = add_evidence(s, source="web", kind="web", title="Truce", text="extended to July", url="https://a.example/",
                              published_at=T0 - timedelta(days=1), first_seen_at=T0)
        s.add(AgentRun(agent="macro_themes", prompt_version="x", model="m", as_of=T0, inputs={}, input_evidence_ids=[],
                       cost_usd=0, status="succeeded", output={"overview": [{"area": "central_banks", "claims": [
                           {"statement": "The truce now runs to July.", "evidence_id": new, "quote": "extended to July"}]}]}))
    client = Claude()
    research(picked, settings, client, as_of=T0)
    for seen in (shown(client, 0), shown(client, 1)):
        fact, = seen["inputs"]["latest_overview"]
        assert fact["fact"] == "The truce now runs to July." and fact["published_at"].startswith("2026-12-16")


def test_a_forecast_can_be_reviewed_again(picked, settings):
    client = Claude()
    research(picked, settings, client, as_of=T0)
    client.judged, client.roles = verdict(verdict="pass", adjusted_probability=0.6), []
    job = review_again(picked, settings, client, "coil")
    assert client.roles == ["skeptic"] and job.done[0].verdict.verdict == "pass"
    assert [v.verdict for v in rows(picked, Verdict)] == ["weaken", "pass"] and len(rows(picked, Thesis)) == 1
    with pytest.raises(ResearchError):
        review_again(picked, settings, client, "SHTM")
