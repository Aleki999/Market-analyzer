"""The breaking-news monitor: looks at fast sources all day, one after the other, and passes on what arrives.

It runs for about an hour and is started again by the background job, so that an update or a crash never lasts. How the
news is judged is in `breaking.py`.
"""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import typer
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from .agents import AgentError, BudgetExceeded, Client
from . import posts, world_events
from .breaking import NotReady, read, sift, tell
from .budget import NEW_YORK
from .collectors.base import AlreadyRunning, missing_keys, run_collector
from .config import Env, Settings
from .http import SourceError
from .tables import CollectorState

PAUSE = 10  # seconds between rounds
BUSY_HOURS = range(6, 22)  # New York time. The SEC takes filings then
AFTER_A_FAILURE = timedelta(minutes=5)
ALL_DAY = ("x_breaking",)  # coins trade day and night, and X bills posts, not looks
STATE = "_monitor"
SILENT_AFTER = timedelta(minutes=20)  # without a sign of life for this long it isn't running


class MonitorBusy(RuntimeError):
    pass


def sources(settings: Settings, env: Env) -> list[str]:
    return [name for name in settings.monitor.seconds if settings.collectors[name].enabled and not missing_keys(name, env)]


def pace(settings: Settings, name: str, now: datetime) -> timedelta:
    local = now.astimezone(NEW_YORK)
    busy = local.weekday() < 5 and local.hour in BUSY_HOURS
    return timedelta(seconds=settings.monitor.seconds[name] if busy or name in ALL_DAY else max(settings.monitor.quiet_seconds, settings.monitor.seconds[name]))


def last_sign(session: Session) -> dict | None:
    """When the monitor last finished a round, and what kept it from its work, if anything."""
    return session.scalar(select(CollectorState.state).where(CollectorState.collector == STATE))


def _sign(sessions: sessionmaker[Session], now: datetime, problem: str | None) -> None:
    state = {"at": now.isoformat(), "problem": problem}
    with sessions.begin() as session:
        session.execute(insert(CollectorState).values(collector=STATE, state=state)
                        .on_conflict_do_update(index_elements=["collector"], set_={"state": state}))


def monitor(sessions: sessionmaker[Session], settings: Settings, env: Env, *, open_claude: Callable[[], Client],
            send: Callable[[str], None], minutes: float, say: Callable[[str], None], collect: Callable = run_collector,
            clock: Callable[[], datetime] = lambda: datetime.now(UTC), sleep: Callable[[float], None] = time.sleep) -> None:
    """Watch for this many minutes. A failing source or call is written down and tried again later."""
    # Its own connection, since the lock lasts as long as that does. See `daily`.
    with sessions.kw["bind"].connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        if not lock.scalar(text("select pg_try_advisory_lock(hashtext('monitor'))")):
            raise MonitorBusy
        try:
            _watch(sessions, settings, env, open_claude, send, clock() + timedelta(minutes=minutes), say, collect, clock, sleep)
        finally:
            try:
                lock.execute(text("select pg_advisory_unlock(hashtext('monitor'))"))
            except OperationalError:
                pass  # the database went away, and the lock with it


def _watch(sessions, settings: Settings, env: Env, open_claude, send, until: datetime, say, collect, clock, sleep) -> None:
    looked: dict[str, datetime] = {}
    client: Client | None = None
    ask_again, problem = clock(), None
    while True:
        for name in sources(settings, env):
            if name in looked and clock() - looked[name] < pace(settings, name, clock()):
                continue
            looked[name] = clock()
            try:
                run = collect(sessions, settings, env, name)
            except AlreadyRunning:
                continue
            if run.status == "failed":
                say(f"{name}: {run.error}")
            elif run.added:
                say(f"{name}: {run.added} new")
        try:
            # Always sifted, so that the rules and their counts go on while Claude can't be asked.
            left = sift(sessions, settings, clock())
            events = world_events.unread(sessions, settings, clock())
            if not left and not events:
                problem = problem if clock() < ask_again else None
            elif clock() >= ask_again:
                problem = None
                try:
                    client = client or open_claude()
                    for event in events:
                        reason = world_events.read_event(sessions, settings, client, event, clock=clock)
                        say(f"a world event read by Claude{f', left out: {reason}' if reason else ''}")
                    done = read(sessions, settings, client, left, clock=clock)
                    say(f"{done.read} read by Claude, {len(set(done.events))} pieces of news"
                        + (f", {done.over_limit} over the day's limit" if done.over_limit else ""))
                except BudgetExceeded as e:
                    problem, ask_again = str(e), clock() + timedelta(minutes=settings.daily.limit_retry_minutes)
                except AgentError as e:
                    problem, ask_again = str(e), clock() + AFTER_A_FAILURE
                except typer.Exit:  # `open_claude` said what the owner has to do
                    problem, ask_again = "Claude can't be used yet: run `desk smoke` to see why", clock() + AFTER_A_FAILURE
                if problem:
                    say(problem)
            posts.link(sessions, settings, clock())
            told = world_events.tell(sessions, settings, send, clock()) + tell(sessions, settings, send, clock()) + posts.tell(sessions, settings, send, clock())
            if told:
                say(f"{told} alerts sent")
        except NotReady as e:
            problem = str(e)
            say(problem)
        except SourceError as e:  # the message did not go out. It is tried again in the next round
            problem = str(e)
            say(problem)
        _sign(sessions, clock(), problem)
        if clock() >= until:
            return
        sleep(PAUSE)
