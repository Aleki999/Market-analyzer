"""What every collector shares: where to start, how to save, and a record of each run."""

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from bs4 import BeautifulSoup
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from ..budget import NEW_YORK
from ..config import Env, Settings
from ..evidence import add_evidence, find_near_duplicate, fingerprint
from ..http import Http
from ..tables import Bar, CalendarEvent, CollectorRun, CollectorState, Evidence, Observation

COMPARED_KINDS = ("news", "macro", "web")


@dataclass(frozen=True)
class Collector:
    name: str
    needs: tuple[str, ...]  # settings in .env that must be present
    collect: Callable[["Context"], None]


COLLECTORS: dict[str, Collector] = {}


def collector(name: str, *needs: str):
    def register(function):
        COLLECTORS[name] = Collector(name, needs, function)
        return function
    return register


def new_york(day: date, hour: int = 0, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NEW_YORK)


def html_to_text(html: str) -> str:
    """Readable text, from the main content if the page marks it."""
    soup = BeautifulSoup(html, "lxml")
    soup = soup.select_one("main, article, #article") or soup
    for tag in soup(["script", "style", "ix:header"]):
        tag.decompose()
    return re.sub(r"\n\s*\n+", "\n\n", soup.get_text("\n")).strip()


@dataclass
class Context:
    """Handed to a collector for one run.

    `since` is where to start. `rebuilding` is true when loading history, on a first run or with
    --since: rows are then dated by when they became public, and marked as backfilled. In every
    other run a row is dated now, even if it was published during an outage, because no agent
    could have seen it earlier.
    """

    name: str
    sessions: sessionmaker[Session]
    settings: Settings
    env: Env
    run_id: int
    now: datetime
    since: datetime
    rebuilding: bool
    state: dict
    make_http: Callable[..., Http] = Http
    received: int = 0
    added: int = 0
    warning: str | None = None  # something is incomplete, though the run itself worked
    _recent: dict[int, str] | None = field(default=None, repr=False)

    def seen(self, public_at: datetime) -> dict:
        if self.rebuilding and public_at < self.now:
            return {"first_seen_at": public_at, "backfilled": True}
        return {"first_seen_at": datetime.now(UTC), "backfilled": False}

    def save_evidence(self, *, public_at: datetime, source: str | None = None, **fields) -> int:
        """Returns the item's id, also if it was stored before."""
        self.received += 1
        fields = {"source": source or self.name, **self.seen(public_at), **fields}
        for key in ("title", "text"):
            fields[key] = fields[key].replace("\x00", "")  # Postgres cannot store it
        with self.sessions.begin() as session:
            compared = fields["kind"] in COMPARED_KINDS
            if compared:
                item = fingerprint(fields["title"], fields["text"])
                recent = self._recent_items(session, fields["first_seen_at"])
                fields["duplicate_of"] = find_near_duplicate(item, recent)
            row_id, new = add_evidence(session, **fields)
        self.added += new
        if compared and new:
            self._recent[row_id] = item
        return row_id

    def _recent_items(self, session: Session, moment: datetime) -> dict[int, str]:
        if self._recent is None:
            start = min(moment, self.since) - timedelta(days=2)
            self._recent = {r.id: fingerprint(r.title, r.head) for r in session.execute(
                select(Evidence.id, Evidence.title, func.left(Evidence.text, 600).label("head"))
                .where(Evidence.kind.in_(COMPARED_KINDS), Evidence.first_seen_at >= start,
                       Evidence.duplicate_of.is_(None)))}
        return self._recent

    def has_evidence(self, external_id: str, source: str | None = None) -> bool:
        with self.sessions() as session:
            return session.scalar(select(Evidence.id).where(
                Evidence.source == (source or self.name),
                Evidence.external_id == external_id).limit(1)) is not None

    def save_observations(self, rows: Iterable[dict]) -> None:
        """Each row holds the Observation columns plus public_at, when the figure came out."""
        self._insert(Observation, ({"source": self.name, "entity": "", "version": "",
                                    **{k: v for k, v in r.items() if k != "public_at"},
                                    **self.seen(r["public_at"])} for r in rows))

    def save_changed(self, rows: Iterable[dict]) -> None:
        """For sources that send everything each time without saying when a figure came out.

        A figure is kept if it is new or was corrected. It is dated by when we saw it, never earlier.
        """
        rows = [{"source": self.name, "entity": "", "version": "", **r, "first_seen_at": self.now, "backfilled": False} for r in rows]
        if not rows:
            return
        with self.sessions() as session:
            known = {(o.series, o.entity, o.period_end): o.value for o in session.execute(
                select(Observation.series, Observation.entity, Observation.period_end, Observation.value).where(
                    Observation.source == self.name, Observation.series.in_({r["series"] for r in rows}),
                    Observation.period_end >= min(r["period_end"] for r in rows)).order_by(Observation.first_seen_at, Observation.id))}
        for r in rows:
            r["version"] = self.now.isoformat() if (r["series"], r["entity"], r["period_end"]) in known else ""
        self.received += len(rows)
        new = [r for r in rows if known.get((r["series"], r["entity"], r["period_end"])) != r["value"]]
        self.received -= len(new)  # counted again when they are stored
        self._insert(Observation, new)

    def save_calendar(self, events: Iterable[tuple[date, str]]) -> None:
        """Replace this source's future events. A date that disappeared is marked, not deleted."""
        events, today = set(events), self.now.astimezone(NEW_YORK).date()
        self.received += len(events)
        with self.sessions.begin() as session:
            known = {(e.day, e.name): e for e in session.scalars(select(CalendarEvent).where(
                CalendarEvent.source == self.name, CalendarEvent.day >= today,
                CalendarEvent.withdrawn_at.is_(None)))}
            for key in known.keys() - events:
                known[key].withdrawn_at = self.now
            new = [e for e in events - known.keys() if e[0] >= today]
            session.add_all(CalendarEvent(source=self.name, day=day, name=name, first_seen_at=self.now)
                            for day, name in new)
        self.added += len(new)

    def save_bars(self, rows: Iterable[dict]) -> None:
        self._insert(Bar, ({**{k: v for k, v in r.items() if k != "public_at"},
                            **self.seen(r["public_at"])} for r in rows))

    def save_rows(self, table, rows: Iterable[dict]) -> None:
        """For tables of their own. The rows hold every column, and a repeat is left out."""
        self._insert(table, rows)

    def _insert(self, table, rows: Iterable[dict]) -> None:
        rows = list(rows)
        self.received += len(rows)
        with self.sessions.begin() as session:
            for i in range(0, len(rows), 1000):
                self.added += len(session.scalars(
                    insert(table).values(rows[i:i + 1000]).on_conflict_do_nothing()
                    .returning(table.id)).all())

    def bill(self, items: int) -> None:
        """Count paid items at once, so that a crash cannot lose them from the daily cap."""
        with self.sessions.begin() as session:
            session.execute(update(CollectorRun).where(CollectorRun.id == self.run_id)
                            .values(billed_items=CollectorRun.billed_items + items))

    def billed_today(self) -> int:
        midnight = self.now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.sessions() as session:
            return session.scalar(select(func.coalesce(func.sum(CollectorRun.billed_items), 0)).where(
                CollectorRun.collector == self.name, CollectorRun.started_at >= midnight))

    def pseudonym(self, account: str) -> str:
        """A stable stand-in for an account, so that authors can be counted but not identified."""
        with self.sessions.begin() as session:
            session.execute(insert(CollectorState).values(
                collector="_author_key", state={"key": secrets.token_hex(32)}).on_conflict_do_nothing())
            key = session.scalars(select(CollectorState.state).where(
                CollectorState.collector == "_author_key")).one()["key"]
        self.pseudonym = lambda a: hmac.new(  # look the key up once per run
            bytes.fromhex(key), f"{self.name}:{a}".encode(), hashlib.sha256).hexdigest()[:20]
        return self.pseudonym(account)


class AlreadyRunning(RuntimeError):
    pass


def missing_keys(name: str, env: Env) -> list[str]:
    return [k.upper() for k in COLLECTORS[name].needs if not getattr(env, k)]


def last_success(session: Session, name: str) -> CollectorRun | None:
    return session.scalars(select(CollectorRun).where(
        CollectorRun.collector == name, CollectorRun.status == "succeeded")
        .order_by(CollectorRun.started_at.desc()).limit(1)).first()


def run_collector(sessions: sessionmaker[Session], settings: Settings, env: Env, name: str, *,
                  since: datetime | None = None, make_http: Callable[..., Http] = Http) -> CollectorRun:
    """Run one collector and return its record. A failure is recorded, not raised."""
    config = settings.collectors[name]
    if missing := missing_keys(name, env):
        raise ValueError(f"{name} needs {', '.join(missing)}")
    with sessions() as lock:
        # Held until this session closes. It stops a slow run from overlapping the next one.
        if not lock.scalar(text("select pg_try_advisory_lock(hashtext(:n))"), {"n": f"collector:{name}"}):
            raise AlreadyRunning(name)
        try:
            return _run(sessions, settings, env, name, config, since, make_http)
        finally:
            lock.execute(text("select pg_advisory_unlock(hashtext(:n))"), {"n": f"collector:{name}"})


def _run(sessions, settings, env, name, config, since, make_http) -> CollectorRun:
    now = datetime.now(UTC)
    with sessions.begin() as session:
        previous = last_success(session, name)
        rebuilding = since is not None or previous is None
        if since is None:
            # Overlap the last run by an hour, since sources can publish late. Repeats are ignored.
            since = (previous.started_at - timedelta(hours=1) if previous
                     else now - timedelta(days=config.lookback_days))
        state = session.scalar(select(CollectorState.state).where(CollectorState.collector == name))
        run = CollectorRun(collector=name, since=since, started_at=now, status="running")
        session.add(run)
        session.flush()
        run_id = run.id
    ctx = Context(name, sessions, settings, env, run_id, now, since, rebuilding, dict(state or {}), make_http)
    error = None
    try:
        COLLECTORS[name].collect(ctx)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:1000]
    with sessions.begin() as session:
        session.expire_on_commit = False
        run = session.get_one(CollectorRun, run_id)
        run.status, run.error = ("failed", error) if error else ("succeeded", ctx.warning)
        run.finished_at, run.received, run.added = datetime.now(UTC), ctx.received, ctx.added
        if not error:
            session.execute(insert(CollectorState).values(collector=name, state=ctx.state)
                            .on_conflict_do_update(index_elements=["collector"], set_={"state": ctx.state}))
    return run
