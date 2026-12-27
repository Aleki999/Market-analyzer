import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anthropic
import httpx2
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from conftest import T0, FakeClaude, reply
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tradingdesk.agents import AgentFailed, BudgetExceeded, run_agent
from tradingdesk.budget import cost_usd, spent_today_usd
from tradingdesk.config import Env, Limits
from tradingdesk.evidence import FutureEvidenceError, add_evidence
from tradingdesk.records import SmokeReport
from tradingdesk.tables import AgentRun, Base, Evidence

BODY = "Example Utility said it ordered 40 transformers for delivery in 2028."


def store(sessions, **changes):
    fields = dict(source="wire", kind="news", title="Order", text=BODY, first_seen_at=T0) | changes
    with sessions.begin() as s:
        return add_evidence(s, **fields)[0]


def answer(*quotes, evidence_id=1):
    return json.dumps({"summary": "An order.", "claims": [
        {"statement": "x", "evidence_id": evidence_id, "quote": q} for q in quotes]})


def run(sessions, settings, client, ids, as_of=T0):
    return run_agent(sessions, settings, client, "smoke", SmokeReport,
                     inputs={}, evidence_ids=ids, as_of=as_of)


def last_run(sessions):
    with sessions() as s:
        return s.query(AgentRun).order_by(AgentRun.id.desc()).first()


def test_migration_matches_the_models(engine):
    with engine.connect() as c:
        assert compare_metadata(MigrationContext.configure(c), Base.metadata) == []


def test_success_stores_output_tokens_and_cost(sessions, settings):
    client = FakeClaude(reply(answer("ordered 40 transformers")))
    result = run(sessions, settings, client, [store(sessions)])
    row = last_run(sessions)
    assert (row.id, row.status, row.model) == (result.run_id, "succeeded", "claude-opus-5-6")
    assert row.cost_usd == Decimal("0.008")  # 1000 x $4/M + 200 x $20/M
    assert row.tokens["input_tokens"] == 1000
    assert row.input_evidence_ids == [1] and len(row.prompt_version) == 12
    assert row.output["claims"][0]["quote"] == "ordered 40 transformers"
    assert json.loads(client.requests[0]["messages"][0]["content"])["evidence"][0]["text"] == BODY


@pytest.mark.parametrize("quote,evidence_id,reason", [
    ("ordered 90 transformers", 1, "does not appear"),
    ("ordered 40 transformers", 99, "not supplied"),
    ("40", 1, "too short"),
])
def test_unsupported_claims_are_dropped_and_logged(sessions, settings, quote, evidence_id, reason):
    client = FakeClaude(reply(answer(quote, evidence_id=evidence_id)))
    result = run(sessions, settings, client, [store(sessions)])
    assert result.output.claims == []
    assert reason in last_run(sessions).dropped_claims[0]["reason"]


def test_quote_check_ignores_only_spacing_and_typography(sessions, settings):
    eid = store(sessions, text="The chief executive said \u201cwe\u2019re   printing\nrecords\u201d today.")
    client = FakeClaude(reply(answer('said "we\'re printing records"', 'said "We\'re printing records"')))
    result = run(sessions, settings, client, [eid])
    assert len(result.output.claims) == 1 and len(result.dropped_claims) == 1


def test_agent_cannot_read_evidence_from_the_future(sessions, settings):
    client = FakeClaude(reply(answer()))
    eid = store(sessions, first_seen_at=T0 + timedelta(seconds=1), published_at=T0 - timedelta(days=1))
    with pytest.raises(FutureEvidenceError):
        run(sessions, settings, client, [eid])
    assert client.requests == []


def test_cap_blocks_before_calling_claude(sessions, settings):
    client = FakeClaude(reply(answer("ordered 40 transformers")))
    eid = store(sessions)
    run(sessions, settings, client, [eid])
    settings.budget.daily_cap_usd = 0.01
    with pytest.raises(BudgetExceeded):
        run(sessions, settings, client, [eid])
    assert len(client.requests) == 1
    row = last_run(sessions)
    assert (row.status, row.cost_usd) == ("blocked", 0)


def test_parallel_runs_cannot_share_the_last_of_the_budget(sessions, settings):
    eid = store(sessions)
    # Each call reserves about $0.09, and the reply costs exactly $0.08, so only one fits.
    client = FakeClaude(reply(answer(), input_tokens=0, output_tokens=4000))
    settings.budget.daily_cap_usd = 0.12

    def attempt(_):
        try:
            run(sessions, settings, client, [eid])
        except BudgetExceeded:
            pass

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(attempt, range(6)))
    assert len(client.requests) == 1


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "schema_enforcement_failed"])
def test_early_stop_is_a_failure_that_still_counts_its_cost(sessions, settings, stop):
    client = FakeClaude(reply(answer("ordered 40 transformers"), stop_reason=stop))
    with pytest.raises(AgentFailed):
        run(sessions, settings, client, [store(sessions)])
    row = last_run(sessions)
    assert (row.status, row.output, row.cost_usd) == ("failed", None, Decimal("0.008"))


@pytest.mark.parametrize("body", ["{", '{"summary": "no claims field"}'])
def test_invalid_output_is_a_failure(sessions, settings, body):
    with pytest.raises(AgentFailed):
        run(sessions, settings, FakeClaude(reply(body)), [store(sessions)])
    assert last_run(sessions).status == "failed"


def test_api_rejection_is_free_but_a_lost_connection_keeps_its_reserve(sessions, settings):
    request = httpx2.Request("POST", "https://example.test")
    eid = store(sessions)
    rejected = anthropic.BadRequestError("bad", response=httpx2.Response(400, request=request), body=None)
    with pytest.raises(AgentFailed):
        run(sessions, settings, FakeClaude(rejected), [eid])
    assert last_run(sessions).cost_usd == 0
    with pytest.raises(AgentFailed):
        run(sessions, settings, FakeClaude(anthropic.APIConnectionError(request=request)), [eid])
    assert last_run(sessions).cost_usd >= Decimal("0.08")


def test_spending_day_starts_at_midnight_in_new_york(sessions):
    with sessions.begin() as s:
        for hour, cost in ((4, 1), (6, 2)):  # 11 pm on the 16th and 1 am on the 17th, New York
            s.add(AgentRun(agent="a", prompt_version="v", model="m", as_of=T0, inputs={},
                           input_evidence_ids=[], cost_usd=cost, status="succeeded",
                           started_at=datetime(2026, 12, 17, hour, tzinfo=UTC)))
        s.flush()
        assert spent_today_usd(s, T0) == 2


def test_long_prompts_use_the_higher_haiku_price(settings):
    haiku = settings.prices["claude-haiku-5-5"]
    assert cost_usd(haiku, input_tokens=100_000, output_tokens=0) == Decimal("0.01")
    assert cost_usd(haiku, input_tokens=200_000, output_tokens=0) == Decimal("0.1")


def test_duplicate_evidence_keeps_the_first_sighting(sessions):
    first = store(sessions)
    assert store(sessions, first_seen_at=T0 + timedelta(hours=1)) == first
    assert store(sessions, source="other wire") != first
    with sessions() as s:
        assert s.get(Evidence, first).first_seen_at == T0


def test_evidence_content_is_frozen_but_tags_are_not(sessions):
    eid = store(sessions)
    with sessions.begin() as s:
        s.get(Evidence, eid).topics = ["grid"]
    for statement in ("update evidence set text = 'x'", "delete from evidence"):
        with pytest.raises(DBAPIError, match="cannot be changed"), sessions.begin() as s:
            s.execute(text(statement))


def test_forecasts_are_frozen(sessions):
    with sessions.begin() as s:
        s.execute(text("""
            insert into agent_runs (agent, prompt_version, model, as_of, inputs, input_evidence_ids,
                                    cost_usd, status)
                values ('a', 'v', 'm', now(), '{}', '{}', 0, 'succeeded');
            insert into themes (run_id, name, summary, stage, direction, horizon_days, confidence,
                                claims, first_seen_at)
                values (1, 'n', 's', 'emerging', 'bullish', 5, 0.5, '[]', now());
            insert into theses (run_id, theme_id, ticker, stance, trade_type, probability, benchmark,
                                horizon_days, catalysts, counterargument, invalidation,
                                crowding_risk, claims, created_at)
                values (1, 1, 'T', 'bullish', 'event', 0.6, 'SPY', 5, '{}', '', '', 'low', '[]', now());
        """))
    for statement in ("update theses set probability = 0.9", "delete from theses"):
        with pytest.raises(DBAPIError, match="cannot be changed"), sessions.begin() as s:
            s.execute(text(statement))


def test_trading_mode_defaults_to_paper_and_rejects_unknown_values(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "x")
    monkeypatch.delenv("TRADING_MODE", raising=False)
    assert Env(_env_file=None).trading_mode == "paper"
    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(ValidationError):
        Env(_env_file=None)


def test_config_rejects_borrowing(settings):
    with pytest.raises(ValidationError):
        Limits(**settings.limits.model_dump() | {"max_invested_pct": 150})
