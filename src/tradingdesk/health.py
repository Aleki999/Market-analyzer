"""Which collectors are due, which have gone quiet, and what has been collected."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import Date, Row, cast, func, literal_column, select, text
from sqlalchemy.orm import Session, sessionmaker

from .collectors import COLLECTORS
from .collectors.base import NEW_YORK, last_success, missing_keys, new_york
from .config import Env, Settings
from .evidence import withdraw_posts
from .tables import Bar, CollectorRun, Evidence, Observation


@dataclass
class Health:
    name: str
    state: Literal["ok", "problem", "not set"]
    detail: str
    last_success: datetime | None
    rows_24h: int
    overdue: bool = False  # worth an alert, while one failed try is not


def _latest(session: Session, name: str) -> CollectorRun | None:
    return session.scalars(select(CollectorRun).where(CollectorRun.collector == name)
                           .order_by(CollectorRun.started_at.desc()).limit(1)).first()


def due(sessions: sessionmaker[Session], settings: Settings, env: Env) -> list[str]:
    """Collectors whose interval has passed. After a failure, wait a tenth of it, or 5 minutes."""
    ready = []
    with sessions() as session:
        for name, config in settings.collectors.items():
            if not config.enabled or missing_keys(name, env):
                continue
            latest = _latest(session, name)
            wait = timedelta(minutes=config.interval_minutes)
            if latest and latest.status != "succeeded":
                wait = min(wait, max(wait / 10, timedelta(minutes=5)))
            if latest is None or datetime.now(UTC) - latest.started_at >= wait:
                ready.append(name)
    return ready


def check_health(sessions: sessionmaker[Session], settings: Settings, env: Env) -> list[Health]:
    now = datetime.now(UTC)
    report = []
    with sessions() as session:
        for name in COLLECTORS:
            config = settings.collectors[name]
            good, latest = last_success(session, name), _latest(session, name)
            rows, newest = session.execute(select(
                func.coalesce(func.sum(CollectorRun.added).filter(
                    CollectorRun.started_at >= now - timedelta(days=1)), 0),
                func.max(CollectorRun.finished_at).filter(CollectorRun.added > 0),
            ).where(CollectorRun.collector == name)).one()
            problems = []
            if not good or now - good.started_at > 2 * timedelta(minutes=config.interval_minutes):
                problems.append("no recent success" if good else "has never succeeded")
            elif config.quiet_hours and (not newest or now - newest > timedelta(hours=config.quiet_hours)):
                problems.append(f"nothing new for over {config.quiet_hours} hours")
            overdue = bool(problems)
            if latest and latest.error:
                problems.append(latest.error)
            if not config.enabled:
                state, problems = "not set", ["turned off in config/settings.yaml"]
            elif missing := missing_keys(name, env):
                state, problems = "not set", [f"needs {', '.join(missing)}"]
            else:
                state = "problem" if problems else "ok"
            report.append(Health(name, state, "; ".join(problems), good and good.started_at, rows,
                                 overdue and state == "problem"))
    return report


def coverage(sessions: sessionmaker[Session], days: int
             ) -> tuple[list[date], dict[str, dict[date, int]], Sequence[Row]]:
    """Rows first seen on each recent trading day (New York), and totals of the runs behind them."""
    def day(column):
        # Written into the SQL, because Postgres won't match GROUP BY across two bound parameters.
        return cast(func.timezone(literal_column("'America/New_York'"), column), Date)

    with sessions() as session:
        # SPY trades on every trading day, so its bars are the calendar. Without them, use weekdays.
        dates = sorted(start.astimezone(NEW_YORK).date() for start in session.scalars(
            select(Bar.start).where(Bar.symbol == "SPY", Bar.timeframe == "1Day")
            .order_by(Bar.start.desc()).limit(days)))
        if not dates:
            today = datetime.now(UTC).date()
            weekdays = (d for i in range(days * 2 + 3) if (d := today - timedelta(days=i)).weekday() < 5)
            dates = sorted(next(weekdays) for _ in range(days))
        start = new_york(dates[0])
        rows: dict[str, dict[date, int]] = defaultdict(dict)
        for table, label in ((Evidence, Evidence.source), (Observation, Observation.source),
                             (Bar, "bars " + Bar.timeframe)):
            for source, when, count in session.execute(
                    select(label, day(table.first_seen_at), func.count())
                    .where(table.first_seen_at >= start).group_by(label, day(table.first_seen_at))):
                rows[source][when] = count
        for source, when, count in session.execute(
                select(Evidence.source, day(Evidence.first_seen_at), func.count())
                .where(Evidence.first_seen_at >= start, Evidence.duplicate_of.is_not(None))
                .group_by(Evidence.source, day(Evidence.first_seen_at))):
            rows[f"  {source} near-copies"][when] = count
        summary = session.execute(text("""
            with runs as (
                select *, started_at - lag(started_at) over (
                    partition by collector, status order by started_at) as gap
                from collector_runs where started_at >= :start)
            select collector, count(*) filter (where status = 'succeeded') as ok,
                   count(*) filter (where status = 'failed') as failed,
                   sum(received) as received, sum(added) as added,
                   date_trunc('second', max(gap) filter (where status = 'succeeded')) as longest_gap
            from runs group by collector order by collector"""), {"start": start}).all()
    return dates, dict(sorted(rows.items(), key=lambda kv: kv[0].strip())), summary


def erase_old_posts(sessions: sessionmaker[Session], settings: Settings) -> int:
    oldest = datetime.now(UTC) - timedelta(days=settings.social_text_days)
    with sessions.begin() as session:
        return withdraw_posts(session, Evidence.published_at < oldest)
