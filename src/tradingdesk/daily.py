"""The daily research run: every step in order, each in its own process, picked up again after a break.

The scheduler calls this every few minutes. Most calls find nothing to do. A step that failed, or
met the Claude plan's limit, waits in the database for its next try, so sleep, a restart or a crash
only delays the day.
"""

import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .budget import NEW_YORK
from .calendar import is_trading_day
from .config import ROOT, Settings
from .practice import is_on
from .tables import CollectorState, DailyRun, DailyStep, Theme, Thesis, Verdict

LIMIT = 75         # a command's exit code at a spending or plan limit
NEEDS_OWNER = 2    # and when the owner has to do something first, such as signing in
LONGEST = 3 * 3600  # seconds one step may take
KEPT_OUTPUT = 200_000
TOO_LATE_TO_TRADE = time(9, 20)  # orders are for the opening at 09:30


@dataclass(frozen=True)
class Step:
    name: str
    command: tuple[str, ...]
    tries: int = 3
    required: bool = False  # without it the later steps have nothing to work on
    minor: bool = False     # its failure is not worth mentioning


STEPS = (
    Step("collect", ("collect",), tries=1, minor=True),  # catches up. `desk health` reports failures
    Step("triage", ("triage", "--days", "5")),
    Step("signals", ("signals",), required=True),
    Step("macro", ("macro",), required=True),
    Step("chain", ("chain",), tries=2),
    Step("company accounts", ("collect", "sec_facts"), tries=2),
    Step("share counts", ("collect", "massive_shares"), tries=2),
    Step("candidates", ("candidates",), required=True),
    Step("annual reports", ("collect", "sec_annual"), tries=2),
    Step("company map", ("map-companies",), tries=2),
    Step("research", ("research",)),
    Step("trade", ("trade",)),
)


class DailyError(RuntimeError):
    pass


def run_command(command: tuple[str, ...]) -> tuple[int, str]:
    """Run one `desk` command and return its exit code and what it printed."""
    process = subprocess.Popen([sys.executable, "-m", "tradingdesk", *command], cwd=ROOT, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    try:
        output, _ = process.communicate(timeout=LONGEST)
        return process.returncode, output
    except BaseException as e:
        process.send_signal(signal.SIGINT)  # lets it stop the Claude program it started
        try:
            output, _ = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
        if isinstance(e, subprocess.TimeoutExpired):
            return 1, f"{output}\nStopped after {LONGEST // 3600} hours."
        raise


# --- pausing


def set_paused(sessions: sessionmaker[Session], paused: bool) -> None:
    with sessions.begin() as session:
        state = {"paused": paused}
        session.execute(insert(CollectorState).values(collector="_daily", state=state)
                        .on_conflict_do_update(index_elements=["collector"], set_={"state": state}))


def is_paused(session: Session) -> bool:
    state = session.scalar(select(CollectorState.state).where(CollectorState.collector == "_daily"))
    return bool(state and state.get("paused"))


# --- the run


def daily(sessions: sessionmaker[Session], settings: Settings, *, tell: Callable[[str], None],
          force: bool = False, run: Callable[[tuple[str, ...]], tuple[int, str]] = run_command,
          clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> DailyRun | None:
    """Do what is due now. Returns the run it worked on, or None if there was nothing to do.

    `force` is the owner asking: it ignores the hours, weekends, a pause and waiting times.
    """
    # Its own connection, since the lock lasts as long as that does. Autocommit, so that no transaction
    # stays open for hours.
    with sessions.kw["bind"].connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        if not lock.scalar(text("select pg_try_advisory_lock(hashtext('daily'))")):
            if force:
                raise DailyError("the daily run is already going")
            return None
        try:
            _heal(sessions, clock())
            day_run = _current(sessions, settings, clock(), force, tell)
            return _work(sessions, settings, day_run, tell, force, run, clock) if day_run else None
        finally:
            lock.execute(text("select pg_advisory_unlock(hashtext('daily'))"))


def _heal(sessions, now: datetime) -> None:
    """We hold the lock, so a step still marked as running was cut off by a crash or a restart."""
    with sessions.begin() as session:
        for step in session.scalars(select(DailyStep).where(DailyStep.status == "running")):
            step.status, step.finished_at, step.retry_at = "waiting", now, now
            step.output += "\nCut off, for example by a restart."


def _current(sessions, settings: Settings, now: datetime, force: bool, tell) -> DailyRun | None:
    local, rules = now.astimezone(NEW_YORK), settings.daily
    today, late = local.date(), local.time() >= rules.until
    with sessions() as session:
        session.expire_on_commit = False
        paused = is_paused(session)
        last = session.scalars(select(DailyRun).order_by(DailyRun.id.desc()).limit(1)).first()
        if last and last.finished_at is None:
            if last.day == today and (force or last.trigger == "owner" or not late):
                if force:
                    last.trigger = "owner"  # so it may also go on after hours
                    session.commit()
                return last if force or not paused else None
            _close(session, last, "failed", now, "out of time" + (f": {last.note}" if last.note else ""))
            session.commit()
            tell(f"The research of {last.day:%a %b %d} was not finished: {last.note}")
        if not force:
            if (paused or late or local.time() < rules.start or not is_trading_day(settings, today)
                    or session.scalar(select(DailyRun.id).where(DailyRun.day == today).limit(1))):
                return None
        new = DailyRun(day=today, trigger="owner" if force else "schedule", status="running", started_at=now)
        session.add(new)
        session.commit()
        return new


def _close(session: Session, day_run: DailyRun, status: str, now: datetime, note: str | None) -> None:
    day_run.status, day_run.finished_at, day_run.note = status, now, note


def _work(sessions, settings: Settings, day_run: DailyRun, tell, force: bool, run, clock) -> DailyRun:
    given_up = []

    def update(status: str, note: str | None = None, *, end: bool = False) -> DailyRun:
        with sessions.begin() as session:
            session.expire_on_commit = False
            row = session.get_one(DailyRun, day_run.id)
            row.status, row.note = status, note
            row.finished_at = clock() if end else None
        return row

    for step in STEPS:
        while True:
            with sessions() as session:
                tries = session.scalars(select(DailyStep).where(
                    DailyStep.daily_run_id == day_run.id, DailyStep.step == step.name).order_by(DailyStep.id)).all()
                paused = is_paused(session)
            last = tries[-1] if tries else None
            if last and last.status in ("succeeded", "skipped"):
                break
            if sum(t.status == "failed" for t in tries) >= step.tries:
                if not step.minor:
                    given_up.append(step.name)
                if step.required:
                    note = f"{step.name} failed {step.tries} times: {_last_line(last.output)}"
                    failed = update("failed", note, end=True)
                    tell(f"The research of {day_run.day:%a %b %d} stopped. {note}")
                    return failed
                break
            if paused and not force:
                return update("waiting", "paused")
            if last and last.retry_at and last.retry_at > clock() and not force:
                return update("waiting", f"{step.name}: {_last_line(last.output)}")
            if step.name == "trade" and (why := _no_trading(sessions, settings, clock())):
                _record(sessions, day_run, step, "skipped", clock(), output=why)
                break
            update("running", step.name)
            step_id = _record(sessions, day_run, step, "running", clock())
            code, output = run(step.command)
            status = {0: "succeeded", LIMIT: "waiting", NEEDS_OWNER: "waiting"}.get(code, "failed")
            minutes = settings.daily.limit_retry_minutes if status == "waiting" else settings.daily.retry_minutes
            with sessions.begin() as session:
                row = session.get_one(DailyStep, step_id)
                row.status, row.finished_at = status, clock()
                row.output = output.replace("\x00", "")[-KEPT_OUTPUT:]
                if status != "succeeded":
                    row.retry_at = clock() + timedelta(minutes=minutes)
            if status == "succeeded":
                break
            if code == NEEDS_OWNER and not any(t.status == "waiting" for t in tries):
                tell(f"The daily research is waiting for you. {_last_line(output)}")
            if status == "waiting" or sum(t.status == "failed" for t in tries) + 1 < step.tries:
                return update("waiting", f"{step.name}: {_last_line(output)}")
    note = f"without {', '.join(given_up)}" if given_up else None
    done = update("succeeded", note, end=True)
    tell(summary(sessions, done))
    return done


def _record(sessions, day_run: DailyRun, step: Step, status: str, now: datetime, output: str = "") -> int:
    with sessions.begin() as session:
        row = DailyStep(daily_run_id=day_run.id, step=step.name, status=status, started_at=now, output=output,
                        finished_at=None if status == "running" else now)
        session.add(row)
        session.flush()
        return row.id


def trades_daily(session: Session, settings: Settings) -> bool:
    """The owner turns it on in the settings, or by choosing the practice account at the broker."""
    return settings.daily.trade or is_on(session)


def _no_trading(sessions, settings: Settings, now: datetime) -> str | None:
    with sessions() as session:
        on = trades_daily(session, settings)
    if not on:
        return "Turned off: daily.trade is false in config/settings.yaml."
    local = now.astimezone(NEW_YORK)
    if is_trading_day(settings, local.date()) and local.time() >= TOO_LATE_TO_TRADE:
        return "Too late for today's opening. The forecasts stay usable tomorrow."
    return None


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "no message"


def summary(sessions: sessionmaker[Session], day_run: DailyRun) -> str:
    """A few lines for the owner's phone."""
    lines = [f"The research of {day_run.day:%a %b %d} is done" + (f", {day_run.note}." if day_run.note else ".")]
    with sessions() as session:
        if themes := session.scalars(select(Theme.name).where(Theme.first_seen_at >= day_run.started_at)
                                     .order_by(Theme.id)).all():
            lines.append("New themes: " + "; ".join(themes))
        for t in session.scalars(select(Thesis).where(Thesis.created_at >= day_run.started_at).order_by(Thesis.id)):
            if t.stance == "no_view":
                lines.append(f"{t.ticker}: no view")
                continue
            v = session.scalars(select(Verdict).where(Verdict.thesis_id == t.id).order_by(Verdict.id.desc())
                                .limit(1)).first()
            lines.append(f"{t.ticker}: {t.stance}, {t.probability:.0%}. Skeptic: "
                         + (f"{v.verdict}, {v.adjusted_probability:.0%}" if v else "not reviewed yet"))
    return "\n".join(lines)
