"""Tests run against a real Postgres named by TEST_DATABASE_URL. Its tables are wiped each time."""

import os
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from tradingdesk import canada, regions
from tradingdesk.config import ROOT, load_settings

URL = os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://desk:desk@localhost:5432/desk_test")
T0 = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)


@pytest.fixture(scope="session")
def engine():
    assert make_url(URL).database.endswith("_test"), "refusing to wipe a database not named *_test"
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = URL
    engine = create_engine(URL)
    with engine.begin() as c:
        c.execute(text("drop schema public cascade; create schema public"))
    command.upgrade(Config(ROOT / "alembic.ini"), "head")
    yield engine
    engine.dispose()
    if previous is None:
        del os.environ["DATABASE_URL"]
    else:
        os.environ["DATABASE_URL"] = previous


@pytest.fixture
def sessions(engine):
    with engine.begin() as c:
        c.execute(text("truncate evidence, agent_runs, observations, bars, collector_runs, "
                       "collector_states, assets, signals, calendar_events, account_days, halts, daily_runs, "
                       "owner_goals, questions, broker_readings, watched, price_alerts, strategies, company_events, dividends, holdings_imports, notes, company_codes, deal_filings, breaking_events, world_events, trading_halts, x_posts, broker_checks restart identity cascade"))
    return sessionmaker(engine)


@pytest.fixture(autouse=True)
def real_canadian_stocks():
    """The sample data brings listings of its own."""
    yield
    canada.invent(None)
    regions.invent(None)


@pytest.fixture
def settings():
    return load_settings()


class FakeClaude:
    """Stands in for anthropic.Anthropic. Records requests and returns, calls or raises `reply`."""

    def __init__(self, reply):
        self.reply, self.requests = reply, []
        self.messages = SimpleNamespace(create=self._create, stream=self._stream)

    def _create(self, **request):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply(request) if callable(self.reply) else self.reply

    @contextmanager
    def _stream(self, **request):
        yield SimpleNamespace(get_final_message=lambda: self._create(**request))


def reply(text, stop_reason="end_turn", input_tokens=1000, output_tokens=200, searches=0, before=()):
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="thinking", thinking=""), *before,
                 SimpleNamespace(type="text", text=text, citations=None)],
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_read_input_tokens=0, cache_creation_input_tokens=0,
                              server_tool_use=SimpleNamespace(web_search_requests=searches)))
