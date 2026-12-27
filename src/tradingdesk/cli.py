"""Command line: one command per job. Jobs take --as-of so a run can be replayed."""

import json
from datetime import UTC, datetime
from typing import Annotated

import anthropic
import typer
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from .agents import AgentError, run_agent
from .budget import spent_today_usd
from .config import ROOT, Env, load_settings
from .evidence import add_evidence
from .records import SmokeReport
from .tables import AgentRun

app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_show_locals=False)

AsOf = Annotated[str | None, typer.Option(
    "--as-of", help="Replay at this time, with its UTC offset, e.g. 2026-12-17T08:00-05:00")]


def parse_as_of(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    if moment.tzinfo is None:
        raise typer.BadParameter("include a UTC offset, such as -05:00")
    if moment > datetime.now(UTC):
        raise typer.BadParameter("--as-of is in the future")
    return moment


def open_database():
    return sessionmaker(create_engine(Env().database_url.get_secret_value()))


@app.command("init-db")
def init_db():
    """Create or upgrade the database tables."""
    command.upgrade(Config(ROOT / "alembic.ini"), "head")
    typer.echo("Database is up to date.")


@app.command()
def smoke(as_of: AsOf = None):
    """Make one small Claude call and show the stored record. Costs a few cents at most."""
    env, settings, sessions = Env(), load_settings(), open_database()
    if env.anthropic_api_key is None:
        typer.echo("Set ANTHROPIC_API_KEY in .env first.", err=True)
        raise typer.Exit(2)
    client = anthropic.Anthropic(api_key=env.anthropic_api_key.get_secret_value())
    with sessions.begin() as session:
        evidence_id = add_evidence(
            session, source="smoke-test", kind="test", title="Transformer order",
            text="Example Utility said on Monday it ordered 40 transformers for delivery in 2028. "
                 "It did not name the supplier.",
            published_at=datetime(2026, 1, 5, tzinfo=UTC),
            first_seen_at=datetime(2026, 1, 5, tzinfo=UTC))
    failure = None
    try:
        run_id = run_agent(sessions, settings, client, "smoke", SmokeReport,
                           inputs={}, evidence_ids=[evidence_id], as_of=parse_as_of(as_of)).run_id
    except AgentError as e:
        failure, run_id = str(e), e.run_id
    with sessions() as session:
        run = session.get_one(AgentRun, run_id)
        typer.echo(json.dumps({c.key: getattr(run, c.key) for c in AgentRun.__table__.columns},
                              indent=2, default=str, ensure_ascii=False))
    if failure:
        typer.echo(failure, err=True)
        raise typer.Exit(1)


@app.command()
def status():
    """Show the trading mode, today's Claude spending and recent runs."""
    env, settings, sessions = Env(), load_settings(), open_database()
    typer.echo(f"Trading mode: {env.trading_mode}")
    with sessions() as session:
        typer.echo(f"Claude today: ${spent_today_usd(session):.4f} "
                   f"of ${settings.budget.daily_cap_usd:.2f}")
        for run in session.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(10)):
            typer.echo(f"  #{run.id} {run.started_at.astimezone(UTC):%Y-%m-%d %H:%M}Z {run.agent} "
                       f"{run.status} ${run.cost_usd:.4f} {run.error or ''}".rstrip())
