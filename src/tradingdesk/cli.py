"""Command line: one command per job. Jobs take --as-of so a run can be replayed."""

import json
import traceback
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import anthropic
import typer
import yaml
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from . import practice, schedule
from .agents import AgentError, BudgetExceeded, Client, run_agent
from .alerts import alert_on_changes, send_alert
from .breaking import NotReady
from .budget import NEW_YORK, spent_today_usd
from .calendar import horizon_end, is_trading_day
from .chains import ChainError, check_chain, map_chains, rank_candidates
from .collectors import COLLECTORS
from .collectors.base import AlreadyRunning, run_collector
from .collectors.breaking import look_up_event
from .companies import read_reports
from .config import ROOT, Env, load_settings
from .daily import LIMIT, NEEDS_OWNER, STEPS, DailyError, daily, is_paused, set_paused
from .evidence import add_evidence, withdraw_posts
from .goals import current_goals, with_goals
from .health import check_health, coverage, due, erase_old_posts
from .http import SourceError
from .macro import MacroError, macro, outlets
from .monitor import MonitorBusy, monitor
from .paper import NeedsOwner, PaperError, only_one, open_halts, positions, pull_kill_switch, reset_kill_switch, settle
from .plan import PlanClaude, PlanUnavailable
from .records import SmokeReport
from .research import ResearchError, research, review_again
from .signals import SignalError, compute
from .tables import AccountDay, AgentRun, DailyRun, DailyStep, Evidence, Order, WorldEvent
from .trading import TradeError, trade
from .triage import TriageError, export_labels, score_labels, triage
from .watching import tell_reached
from .world_events import read_event

app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_show_locals=False)

AsOf = Annotated[str | None, typer.Option(
    "--as-of", help="Replay at this time, with its UTC offset, e.g. 2026-12-17T08:00-05:00")]


def parse_as_of(value: str | None) -> datetime:
    return parse_time(value) if value else datetime.now(UTC)


def parse_time(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    if moment.tzinfo is None:
        raise typer.BadParameter("include a UTC offset, such as -05:00")
    if moment > datetime.now(UTC):
        raise typer.BadParameter("that time is in the future")
    return moment


def open_database():
    return sessionmaker(create_engine(Env().database_url.get_secret_value()))


def open_claude() -> Client:
    env = Env()
    if env.claude_billing == "plan":
        client = PlanClaude(sec_user_agent=env.sec_user_agent)
        try:
            client.check()
        except PlanUnavailable as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from e
        return client
    if env.anthropic_api_key is None:
        typer.echo("CLAUDE_BILLING is api, so set ANTHROPIC_API_KEY in .env first.", err=True)
        raise typer.Exit(2)
    return anthropic.Anthropic(api_key=env.anthropic_api_key.get_secret_value())


def _code(e: Exception) -> int:
    """A limit gets its own exit code, so that the daily run waits instead of counting a failure."""
    return LIMIT if isinstance(e, BudgetExceeded) else NEEDS_OWNER if isinstance(e, NeedsOwner) else 1


@app.command("init-db")
def init_db():
    """Create or upgrade the database tables."""
    command.upgrade(Config(ROOT / "alembic.ini"), "head")
    typer.echo("Database is up to date.")


@app.command()
def smoke(as_of: AsOf = None):
    """Make one small Claude call and show the stored record. On the API it costs a few cents at most."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    with sessions.begin() as session:
        evidence_id, _ = add_evidence(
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
    """Show the trading mode, who pays for Claude, today's API spending and recent runs."""
    env, settings, sessions = Env(), load_settings(), open_database()
    typer.echo(f"Trading mode: {env.trading_mode}")
    with sessions() as session:
        typer.echo("Claude is paid for by: " + ("your Claude plan" if env.claude_billing == "plan" else "the API"))
        typer.echo(f"API spending today: ${spent_today_usd(session):.4f} "
                   f"of ${settings.budget.daily_cap_usd:.2f}")
        for run in session.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(10)):
            typer.echo(f"  #{run.id} {run.started_at.astimezone(UTC):%Y-%m-%d %H:%M}Z {run.agent} "
                       f"{run.status} {'plan' if run.billing == 'plan' else f'${run.cost_usd:.4f}'} {run.error or ''}".rstrip())


@app.command()
def collect(
    name: Annotated[str | None, typer.Argument(help="One collector. Omit to run all that are due.")] = None,
    since: Annotated[str | None, typer.Option(
        help="Load history from this time, with its UTC offset. Rows are marked as backfilled.")] = None,
):
    """Fetch new data. Schedule this every minute without arguments, and each source keeps its own pace."""
    env, settings, sessions = Env(), load_settings(), open_database()
    if name and name not in COLLECTORS:
        raise typer.BadParameter(f"choose from: {', '.join(sorted(COLLECTORS))}")
    if since and not name:
        raise typer.BadParameter("--since needs a collector name")
    if name and not settings.collectors[name].enabled:
        raise typer.BadParameter(f"{name} is turned off in config/settings.yaml")
    failed = False
    for each in [name] if name else due(sessions, settings, env):
        typer.echo(f"{each}: running")
        try:
            run = run_collector(sessions, settings, env, each, since=parse_time(since) if since else None)
        except AlreadyRunning:
            typer.echo(f"{each}: still running from before")
            continue
        except ValueError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from e
        typer.echo(f"{each}: {run.status}, {run.received} received, {run.added} new"
                   + (f". {run.error}" if run.error else ""))
        failed |= run.status == "failed"
    erase_old_posts(sessions, settings)
    if failed:
        raise typer.Exit(1)


@app.command()
def health(alert: Annotated[bool, typer.Option(help="Send changes to Telegram.")] = False):
    """Show whether each source is delivering. Exits with 1 if one is not."""
    env, settings, sessions = Env(), load_settings(), open_database()
    report = check_health(sessions, settings, env)
    for row in report:
        last = f"{row.last_success.astimezone(UTC):%Y-%m-%d %H:%M}Z" if row.last_success else "never"
        typer.echo(f"{row.name:22} {row.state:8} last success {last:18} {row.rows_24h:>7} new in 24 h  {row.detail}")
    if alert:
        alert_on_changes(sessions, env, report)
    if any(row.state == "problem" for row in report):
        raise typer.Exit(1)


@app.command("coverage")
def show_coverage(days: Annotated[int, typer.Option(min=1)] = 5):
    """Show new rows, repeats and gaps for each source over recent trading days."""
    sessions = open_database()
    dates, rows, summary = coverage(sessions, days)
    typer.echo(f"{'new rows by day':26}" + "".join(f"{d:%b %d}".rjust(9) for d in dates))
    for source, counts in rows.items():
        cells = "".join((str(counts[d]) if counts.get(d) else "-").rjust(9) for d in dates)
        typer.echo(f"{source:26}{cells}")
    typer.echo(f"\n{'runs':26}{'ok':>9}{'failed':>9}{'received':>10}{'repeats':>9}  longest gap")
    for r in summary:
        typer.echo(f"{r.collector:26}{r.ok:>9}{r.failed:>9}{r.received:>10}{r.received - r.added:>9}  "
                   f"{r.longest_gap or '-'}")


@app.command("triage")
def run_triage(
    as_of: AsOf = None,
    days: Annotated[int | None, typer.Option(min=1, help="How far back to look for untagged items.")] = None,
):
    """Tag new evidence by topic, company, type and relevance."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        result = triage(sessions, settings, client, as_of=parse_as_of(as_of), days=days)
    except (AgentError, TriageError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    typer.echo(f"{result.tagged} tagged, {len(result.failed)} without a usable answer, ${result.cost_usd:.4f}")


@app.command("signals")
def run_signals(as_of: AsOf = None,
                top: Annotated[int, typer.Option(min=1, help="How many to show of each.")] = 15):
    """Measure growth in attention, prices and crowding for each topic and ticker, and store it."""
    try:
        rows = compute(open_database(), load_settings(), parse_as_of(as_of))
    except SignalError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    for name in ("mention_z", "acceleration", "source_spread", "lead_gap", "volume_ratio", "return_5d",
                 "days_to_cover"):
        measured = sorted((r for r in rows if r.name == name and r.value is not None), key=lambda r: -r.value)
        missing = Counter((r.detail["missing"], r.source) for r in rows if r.name == name and r.value is None)
        typer.echo(f"\n{name}: {len(measured)} measured, {missing.total()} not measurable")
        for r in measured[:top]:
            typer.echo(f"  {r.value:>9.2f}  {r.entity_type} {r.entity} {r.source}".rstrip())
        for (why, source), count in missing.most_common(5):
            typer.echo(f"  {count:>9} x {f'{source}: ' if source else ''}{why}")


@app.command("macro")
def run_macro(as_of: AsOf = None):
    """Write the daily overview and choose themes. Searches the web, except with --as-of."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        result = macro(sessions, settings, client, as_of=parse_as_of(as_of) if as_of else None)
    except (AgentError, MacroError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    with sessions() as session:
        cited = {c.evidence_id for part in (result.report.overview, result.report.upcoming, result.report.themes)
                 for item in part for c in item.claims}
        evidence = {e.id: e for e in session.scalars(select(Evidence).where(Evidence.id.in_(cited)))}
        links = {i: e.url or e.source for i, e in evidence.items()}
        behind = {t.name: outlets([evidence[c.evidence_id] for c in t.claims]) for t in result.report.themes}

    def show(claims, indent="  "):
        for c in claims:
            typer.echo(f'{indent}- {c.statement}\n{indent}  [{c.evidence_id}] "{c.quote}" {links[c.evidence_id]}')

    typer.echo("OFFICIAL FIGURES (FRED)" + ("" if result.figures else ": none collected"))
    for f in result.figures:
        year = f", {f['percent_change_on_year']:+}% on the year" if "percent_change_on_year" in f else ""
        typer.echo(f"  {f['name']}: {f['value']:g} {f['unit']} for {f['date']}"
                   + (f", before that {f['previous']:g}" if "previous" in f else "") + year)
    for area in result.report.overview:
        typer.echo(f"\n{area.area.replace('_', ' ').upper()}" + ("" if area.claims else ": nothing sourced"))
        show(area.claims)
    typer.echo("\nCOMING UP" + ("" if result.calendar else ": nothing in the calendar"))
    for event in result.calendar:
        typer.echo(f"  {event['day']}  {event['event']}")
    for event in result.report.upcoming:
        typer.echo(f"  {event.day}  {event.event}")
        show(event.claims, "    ")
    typer.echo("\nTHEMES")
    for rank, (theme_id, new, theme) in enumerate(result.themes, 1):
        typer.echo(f"\n{rank}. {theme.name} (#{theme_id}, {'new' if new else 'continued'}, {theme.stage}, "
                   f"{theme.direction}, {theme.confidence:.0%} over {theme.horizon_days} days)\n"
                   f"  {theme.summary}\n  Gains: {', '.join(theme.gains) or 'none named'}. "
                   f"Loses: {', '.join(theme.loses) or 'none named'}.\n"
                   f"  Expect: {'; '.join(theme.expected_signs)}\n  Disproof: {theme.disproof}\n"
                   f"  Change: {theme.change}\n  Sources: {', '.join(behind[theme.name])}"
                   + (" (rests on one source)" if len(behind[theme.name]) == 1 else ""))
        show(theme.claims)
    for ended in result.report.ended:
        typer.echo(f"\nEnded #{ended.theme_id}: {ended.reason}")
    for name in result.unsupported_themes:
        typer.echo(f"\nDiscarded, no supported claim: {name}")
    typer.echo(f"\n{len(result.dropped_claims)} claims dropped"
               + "".join(f"\n  - {c['statement']} ({c['reason']})" for c in result.dropped_claims))
    typer.echo((f"{result.pages} web pages read" if result.searched else "Replay, so no web search")
               + f", ${result.cost_usd:.4f}")


@app.command("chain")
def run_chain(as_of: AsOf = None):
    """Trace themes that are new or have changed stage to the companies they affect."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        job = map_chains(sessions, settings, client, as_of=parse_as_of(as_of) if as_of else None)
    except (AgentError, ChainError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    for result in job.done:
        typer.echo(f"\n{result.theme} (#{result.theme_id})")
        for link in result.links:
            pad = "  " * link.hop
            exposure = "unknown" if link.revenue_exposure_pct is None else f"{link.revenue_exposure_pct:g}%"
            typer.echo(f"{pad}{link.hop}. {link.company} ({link.ticker or 'no US ticker'}, {link.direction}, "
                       f"{link.confidence:.0%} sure, exposure {exposure}): {link.product}\n{pad}   {link.mechanism}")
            for c in link.claims:
                typer.echo(f'{pad}   [{c.evidence_id}] "{c.quote}"')
        for name in result.unsupported:
            typer.echo(f"  Left out, no supported claim: {name}")
        for name in result.rejected_tickers:
            typer.echo(f"  Ticker rejected: {name}")
        typer.echo(f"  {result.ties} new ties in the company map, {len(result.dropped_claims)} claims dropped, "
                   f"{result.pages} web pages read, ${result.cost_usd:.4f}")
    for name in job.failed:
        typer.echo(f"No usable answer for {name}", err=True)
    if job.waiting:
        typer.echo(f"\nLeft for the next run: {'; '.join(job.waiting)}")
    if job.stopped_by:
        typer.echo(f"Stopped: {job.stopped_by}", err=True)
    if job.failed or job.stopped_by:
        raise typer.Exit(LIMIT if job.stopped_by else 1)
    if not job.done:
        typer.echo("No theme is new or has changed stage.")


@app.command("candidates")
def run_candidates(as_of: AsOf = None):
    """Rank the companies that the current themes lead to, by code, and select the best few."""
    rows = rank_candidates(open_database(), load_settings(), parse_as_of(as_of))

    def number(value, form: str) -> str:
        return "?" if value is None else format(value, form)

    if not rows:
        typer.echo("No listed companies yet: run `desk chain` first.")
    for c in rows:
        d = c.detail
        mark = "*" if c.selected else " "
        typer.echo(f"{mark} {c.rank or '-':>3} {c.ticker:6} {c.direction:8} score {number(c.score, '.3f'):>5}  "
                   f"${number(d['close'], '.2f')}  value ${number(d['market_value'], ',.0f')}  "
                   f"trades ${number(d['dollar_volume'], ',.0f')} a day  "
                   f"since theme {number(d.get('since_theme'), '+.1%')}  {d['hop']} out"
                   + (f"  small_risky: {', '.join(d['small_risky_because'])}" if c.small_risky else "")
                   + (f"  not ranked: {d['missing']}" if "missing" in d else "")
                   + (f"  has a forecast from {d['forecast_made'][:10]}" if "forecast_made" in d else "")
                   + (f"  check: {d['check']}" if "check" in d else ""))


@app.command("research")
def run_research(as_of: AsOf = None, review: Annotated[str | None, typer.Option(
        help="only review this company's latest forecast again, such as CRWV")] = None):
    """Write a forecast for each selected candidate and have a second agent argue against it."""
    if review and as_of:
        raise typer.BadParameter("--review works on the present, so it can't be used with --as-of")
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        job = (review_again(sessions, settings, client, review) if review else
               research(sessions, settings, client, as_of=parse_as_of(as_of) if as_of else None))
    except (AgentError, ResearchError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e

    def show(claims):
        for c in claims:
            typer.echo(f'    - {c["statement"]}\n      [{c["evidence_id"]}] "{c["quote"]}"')

    for forecast in job.done:
        t, v = forecast.thesis, forecast.verdict
        if t.stance == "no_view":
            typer.echo(f"\n{t.ticker}: no view\n  {t.summary}")
            show(t.claims)
            continue
        beats = "beats" if t.stance == "bullish" else "lags"
        typer.echo(f"\n{t.ticker}: {t.stance}, {t.trade_type}, {t.probability:.0%} that it {beats} {t.benchmark} "
                   f"over {t.horizon_days} trading days, to {horizon_end(settings, t.created_at, t.horizon_days)}\n  {t.summary}\n"
                   f"  Catalysts: {'; '.join(t.catalysts) or 'none named'}\n  Against: {t.counterargument}\n"
                   f"  Wrong if: {t.invalidation}\n  Crowding: {t.crowding_risk}")
        show(t.claims)
        if v is None:
            typer.echo("  Not reviewed yet. The next run does that first.")
            continue
        typer.echo(f"  SKEPTIC: {v.verdict}, {v.adjusted_probability:.0%}")
        for reason in v.reasons:
            typer.echo(f"    * {reason}")
        for statement in v.failed_claims:
            typer.echo(f"    Claim that failed: {statement}")
        show(v.claims)
    for name in job.failed:
        typer.echo(f"No usable answer for {name}", err=True)
    if job.waiting:
        typer.echo(f"\nLeft for the next run: {', '.join(job.waiting)}")
    typer.echo(f"\n${job.cost_usd:.4f}" if job.done or job.failed else "Every selected company has a recent forecast.")
    if job.stopped_by:
        typer.echo(f"Stopped: {job.stopped_by}", err=True)
    if job.failed or job.stopped_by:
        raise typer.Exit(LIMIT if job.stopped_by else 1)


def practice_round(sessions, settings):
    """What brings the practice account at Interactive Brokers up to date, or none if it isn't used."""
    with sessions() as session:
        if not practice.is_used(session, datetime.now(UTC)):
            return None

    def go() -> None:
        done = practice.run(sessions, settings, datetime.now(UTC))
        for line in [*done.notes, *(p["text"] for p in done.problems)]:
            typer.echo(line)
        if told := [*done.notes, *done.new_problems]:
            send_alert(Env(), "Practice account\n" + "\n".join(told))
    return go


def show_settled(settled) -> None:
    for line in settled.notes:
        typer.echo(line)
    if settled.alerts:
        send_alert(Env(), "Paper trading\n" + "\n".join(settled.alerts))


@app.command("trade")
def run_trade(as_of: AsOf = None):
    """Choose trades for the next trading day and place them as practice orders within the limits."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        result = trade(sessions, settings, client, Env().trading_mode, as_of=parse_as_of(as_of) if as_of else None,
                       practice_round=None if as_of else practice_round(sessions, settings))
    except (AgentError, PaperError, TradeError, ValueError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    show_settled(result.settled)
    typer.echo(f"\nFor {result.day}" + (f": {result.note}" if result.note else ""))
    for proposal, decision, order in result.decisions:
        typer.echo(f"\n{proposal.action.upper()} {proposal.ticker}\n  {proposal.rationale}")
        if order and order.kind == "entry":
            typer.echo(f"  APPROVED: {order.quantity:g} shares at up to ${order.limit_price:,.4g}, stop at "
                       f"${order.stop_price:,.4g}, sold after {order.max_days} trading days. "
                       f"Size set by the {decision.detail['decided_by']} limit")
        elif order:
            typer.echo(f"  APPROVED: sell all {order.quantity:g} shares at the opening")
        elif decision:
            typer.echo(f"  REFUSED: {'; '.join(decision.reasons)}")
    typer.echo(f"\n${result.cost_usd:.4f}")


@app.command("settle")
def run_settle():
    """Close the days whose prices have arrived: simulated orders and stops are filled. Makes no Claude call."""
    settings, sessions = load_settings(), open_database()
    try:
        with sessions() as session:
            settings = with_goals(settings, current_goals(session))
        with only_one(sessions):
            if go := practice_round(sessions, settings):
                go()
            settled = settle(sessions, settings, datetime.now(UTC))
            if go:
                go()
    except (PaperError, ValueError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    show_settled(settled)
    typer.echo(f"{len(settled.days)} trading days settled")


@app.command("portfolio")
def run_portfolio():
    """Show the paper account, its positions and open orders."""
    now = datetime.now(UTC)
    with open_database()() as session:
        days = session.scalars(select(AccountDay).order_by(AccountDay.day)).all()
        if not days:
            typer.echo("No paper account yet: run `desk settle` first.")
            return
        first, last = days[0], days[-1]
        typer.echo(f"{last.day}: equity ${last.equity:,.2f}, cash ${last.cash:,.2f}, "
                   f"{last.equity / first.equity - 1:+.2%} since {first.day}")
        for p in positions(session, last.day, now):
            typer.echo(f"  {p.entry.ticker:6} {p.quantity:g} at ${p.price:,.4g}  {p.price / p.paid - 1:+.1%}  "
                       f"stop ${p.stop:,.4g}  bought {p.bought_on}, sold after {p.entry.max_days} trading days"
                       + (f"  last price from {p.priced_on}" if p.priced_on != last.day else ""))
        for o in session.scalars(select(Order).where(Order.status == "open").order_by(Order.id)):
            typer.echo(f"  open order for {o.day}: {'buy' if o.kind == 'entry' else 'sell'} {o.quantity:g} {o.ticker}")
        for reason in open_halts(session):
            typer.echo(f"  {reason}")


@app.command("kill")
def run_kill(reason: str = "pulled by the owner"):
    """Pull the kill switch: no new trades, and open buys are cancelled. Positions keep their stops."""
    sessions = open_database()
    with sessions.begin() as session:
        cancelled = pull_kill_switch(session, reason, datetime.now(UTC))
    typer.echo(f"No new trades until you run `desk resume`. {cancelled} open buy orders cancelled.")
    if go := practice_round(sessions, load_settings()):
        try:
            with only_one(sessions):
                go()
        except PaperError as e:
            typer.echo(f"They may still be waiting at Interactive Brokers, and the background job tries again. {e}", err=True)
            raise typer.Exit(_code(e)) from e


@app.command("resume")
def run_resume():
    """Allow new trades again after the kill switch."""
    with open_database().begin() as session:
        count = reset_kill_switch(session, datetime.now(UTC))
    typer.echo("New trades are allowed again." if count else "The kill switch was not pulled.")


@app.command("practice-on")
def run_practice_on():
    """Send new practice orders to your practice account at Interactive Brokers, and have the daily run trade."""
    try:
        account = practice.turn_on(open_database(), load_settings().broker)
    except PaperError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    typer.echo(f"On. New practice orders go to your practice account ending in {account}. No order was sent yet. Keep Trader "
               "Workstation or IB Gateway open on trading days.")


@app.command("practice-off")
def run_practice_off():
    """Send no new orders to Interactive Brokers. Positions there keep their stops and are still looked after."""
    practice.turn_off(open_database())
    typer.echo("Off. What is held in the practice account keeps its stops and is still looked after.")


@app.command("practice-check")
def run_practice_check():
    """Look at the practice account now, book its trades, and send or repair orders that are due."""
    sessions = open_database()
    try:
        with only_one(sessions):
            done = practice.run(sessions, load_settings(), datetime.now(UTC))
    except PaperError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    for line in [*done.notes, *(p["text"] for p in done.problems)] or ["Everything matches."]:
        typer.echo(line)


@app.command("practice-record")
def run_practice_record(
        ticker: str, side: Annotated[str, typer.Argument(help="buy or sell")],
        shares: Annotated[float, typer.Option(min=0, help="0 if a buy wasn't filled")],
        price: Annotated[float, typer.Option(min=0, help="Of one share, in US dollars")] = 0,
        fee: Annotated[float, typer.Option(min=0)] = 0,
        day: Annotated[str | None, typer.Option(help="Such as 2027-01-15. Today if left out")] = None):
    """Book a trade of the practice account by hand, when `practice-check` asks for it. Sends nothing."""
    if side not in ("buy", "sell"):
        raise typer.BadParameter("say buy or sell")
    sessions = open_database()
    try:
        on = date.fromisoformat(day) if day else datetime.now(NEW_YORK).date()
        with only_one(sessions):
            typer.echo(practice.record_trade(sessions, ticker.upper(), side, shares, price, fee, on))
    except (PaperError, ValueError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e


@app.command("map-companies")
def run_map_companies(as_of: AsOf = None):
    """Read annual reports of companies in the chains, and add their named customers and suppliers."""
    settings, sessions, client = load_settings(), open_database(), open_claude()
    try:
        result = read_reports(sessions, settings, client, as_of=parse_as_of(as_of))
    except AgentError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(_code(e)) from e
    typer.echo(f"{result.read} reports read, {result.unusable} without a usable answer, {result.ties} new ties, "
               f"{result.dropped} claims dropped, ${result.cost_usd:.4f}")


@app.command("check-chains")
def run_check_chains(path: Path):
    """Test the chain mapper on supply chains you know. Costs about as much as `desk chain` per theme."""
    known = yaml.safe_load(path.read_text())
    if not isinstance(known, list) or not all(isinstance(k, dict) and k.get("theme") and k.get("expected") for k in known):
        raise typer.BadParameter("the file needs a list of entries, each with `theme` and `expected`")
    settings, sessions, client = load_settings(), open_database(), open_claude()
    for entry in known:
        try:
            check = check_chain(sessions, settings, client, entry["theme"], [str(e) for e in entry["expected"]])
        except AgentError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(1) from e
        typer.echo(f"\n{check.theme}: {len(check.found)} of {len(entry['expected'])} found, ${check.cost_usd:.4f}")
        for name in ("found", "missed", "unsupported", "others"):
            typer.echo(f"  {name}: {', '.join(getattr(check, name)) or 'none'}")


@app.command("export-labels")
def run_export(path: Path, count: Annotated[int, typer.Option(min=1)] = 200):
    """Write random tagged items to a CSV for you to label, without showing the tags."""
    with open_database()() as session:
        typer.echo(f"{export_labels(session, path, count)} items written to {path}")


@app.command("score-labels")
def run_score(path: Path):
    """Compare a filled-in sheet with the tags. Rows without a relevance are skipped."""
    with open_database()() as session:
        count, agreement = score_labels(session, path)
    typer.echo(f"{count} labelled items")
    for name, share in agreement.items():
        typer.echo(f"  {share:>5.0%}  {name}")


@app.command()
def withdraw(source: str, external_id: str):
    """Erase one stored social post, for example after a deletion request from X."""
    with open_database().begin() as session:
        count = withdraw_posts(session, Evidence.source == source, Evidence.external_id == external_id)
    typer.echo(f"{count} post(s) erased.")


# --- running by itself


@app.command("daily")
def run_daily(now: Annotated[bool, typer.Option(help="Do it now, whatever the hour, day or pause.")] = False):
    """Do the whole daily research in order, or carry on where it stopped. Does nothing when it isn't due."""
    env, settings = Env(), load_settings()
    url, local = env.database_url.get_secret_value(), datetime.now(NEW_YORK)
    expected = (is_trading_day(settings, local.date()) and settings.daily.start <= local.time() < settings.daily.until
                and schedule.finished_on() != local.date().isoformat())
    if not schedule.online():
        typer.echo("No internet connection.", err=True)
        raise typer.Exit(1 if now else 0)
    if not schedule.start_database(url, open_docker=now or expected):
        if now or expected:
            typer.echo("The database did not start. Open Docker Desktop and try again.", err=True)
        raise typer.Exit(1 if now else 0)

    def tell(message: str) -> None:
        try:
            send_alert(env, message)
        except SourceError as e:
            typer.echo(f"{message}\n{e}", err=True)

    if now or expected:
        init_db()  # after an update the tables may have changed
        schedule.stay_awake()
    try:
        result = daily(open_database(), settings, tell=tell, force=now)
    except DailyError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    if expected and (result is None or result.finished_at):
        schedule.finished_on(local.date())
    if result:
        typer.echo(f"{datetime.now(NEW_YORK):%b %d %H:%M} {result.day}: {result.status}"
                   + (f", {result.note}" if result.note else ""))
        if now and result.status == "waiting":
            typer.echo("The background job goes on with it later today. Without that, run this command again.")


@app.command("today")
def show_today(full: Annotated[bool, typer.Option(help="Also print what each step wrote.")] = False):
    """Show how far the latest daily run is."""
    with open_database()() as session:
        if is_paused(session):
            typer.echo("Paused. `desk schedule unpause` lets it go on.")
        latest = session.scalars(select(DailyRun).order_by(DailyRun.id.desc()).limit(1)).first()
        if latest is None:
            typer.echo("No daily run yet.")
            return
        typer.echo(f"{latest.day:%a %b %d}: {latest.status}" + (f", {latest.note}" if latest.note else ""))
        tries = session.scalars(select(DailyStep).where(DailyStep.daily_run_id == latest.id).order_by(DailyStep.id)).all()
        for step in STEPS:
            mine = [t for t in tries if t.step == step.name]
            line = f"  {step.name:17} "
            if not mine:
                typer.echo(line + "to do")
                continue
            last = mine[-1]
            took = f"{(last.finished_at - last.started_at).total_seconds() / 60:.0f} min" if last.finished_at else ""
            typer.echo(line + f"{last.status:10} {last.started_at.astimezone(NEW_YORK):%H:%M}  {took:>7}"
                       + (f"  try {len(mine)}" if len(mine) > 1 else "")
                       + (f"  again after {last.retry_at.astimezone(NEW_YORK):%H:%M}" if last.retry_at else ""))
            if full and last.output:
                typer.echo(last.output)


def watch_practice():
    """Runs first in each round, because the collectors can take many minutes."""
    env, sessions = Env(), open_database()
    try:
        with only_one(sessions):
            practice.watch(sessions, load_settings(), datetime.now(UTC), lambda message: send_alert(env, message))
    except PaperError as e:  # unreachable, or the daily run is trading right now
        typer.echo(str(e), err=True)
    except Exception:  # the owner was told, and the collectors still have to run
        traceback.print_exc()


def tell_price_alerts():
    env = Env()
    tell_reached(open_database(), lambda message: send_alert(env, message))


@app.command("tick")
def run_tick():
    """One round of the background job: fetch what is due, report sources that broke or recovered, and price alerts."""
    schedule.trim_logs()
    url = Env().database_url.get_secret_value()
    if not schedule.online() or not schedule.start_database(url, open_docker=False):
        return
    for part in (watch_practice, lambda: collect(name=None, since=None), lambda: health(alert=True), tell_price_alerts):
        try:
            part()
        except typer.Exit:
            pass  # already printed, and a failing source is no failure of this job


@app.command("monitor")
def run_monitor(minutes: Annotated[float, typer.Option(min=0, help="How long to watch. 0 looks at everything once.")] = 55):
    """Watch for breaking news and send alerts. It never trades. The background job starts it again and again."""
    env, settings = Env(), load_settings()
    if not settings.monitor.enabled:
        typer.echo("Turned off: monitor.enabled is false in config/settings.yaml.")
        return
    if not schedule.online() or not schedule.start_database(env.database_url.get_secret_value(), open_docker=False):
        typer.echo("No internet connection, or the database isn't running.", err=True)
        raise typer.Exit(1)
    if settings.monitor.keep_awake:
        schedule.stay_awake()
    try:
        monitor(open_database(), settings, env, open_claude=open_claude, send=lambda message: send_alert(env, message),
                minutes=minutes, say=lambda line: typer.echo(f"{datetime.now(NEW_YORK):%b %d %H:%M} {line}"))
    except MonitorBusy:
        if minutes == 0:
            typer.echo("The monitor is already running in the background.")


@app.command("event")
def run_event(subject: Annotated[str, typer.Argument(help="One word from the headlines, such as a country")],
              at: Annotated[str | None, typer.Option(help="Look at the hour before this time, with its UTC offset, e.g. 2026-12-28T04:00-05:00")] = None):
    """Have Claude say which companies a world event could help or hurt, without waiting for the monitor to notice it."""
    moment, sessions, settings = parse_as_of(at), open_database(), load_settings()
    try:
        event = look_up_event(sessions, settings, Env(), subject, moment)
        if event is None:
            typer.echo(f"No reports with {subject!r} and one of the words under monitor.world in the hour before {moment.astimezone(NEW_YORK):%b %d, %H:%M} New York time.")
            raise typer.Exit(1)
        read_event(sessions, settings, open_claude(), event, clock=lambda: moment)
    except (SourceError, NotReady) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    except BudgetExceeded as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(LIMIT) from e
    except AgentError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    with sessions() as session:
        found = session.get_one(WorldEvent, event)
        typer.echo(found.headline or f"Left out: {found.dropped}")
        for e in found.effects:
            typer.echo(f"  {e['direction']:8} {e['ticker']:6} {e['why']}")
        typer.echo("The companies are Claude's judgment and not from the news. Nothing was traded.")


@app.command("schedule")
def run_schedule(action: Annotated[str, typer.Argument(help="on, off, pause, unpause or status")] = "status"):
    """Turn the background jobs on or off, or pause only the daily research."""
    try:
        if action in ("on", "off"):
            typer.echo(schedule.turn_on() if action == "on" else schedule.turn_off())
        elif action in ("pause", "unpause"):
            set_paused(open_database(), action == "pause")
            typer.echo("Paused. Data is still collected." if action == "pause" else "The daily research goes on.")
        elif action == "status":
            typer.echo("The background jobs are " + ("on." if schedule.is_on() else "off."))
            if schedule.is_on() and not schedule.is_on(("monitor",)):
                typer.echo("The breaking-news monitor is not among them yet: run `desk schedule on` again.")
            show_today(full=False)
        else:
            raise typer.BadParameter("choose on, off, pause, unpause or status")
    except schedule.ScheduleError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
