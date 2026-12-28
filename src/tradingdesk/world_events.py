"""World events, such as a military strike or an earthquake, whose headlines name no company.

Code notices one when far more news sites than usual write about the same subject within an hour. Claude then says which
listed companies it could help or hurt. That link is Claude's own judgment and isn't in the news, so it is always shown
as such. Nothing here trades, and of the other agents only `ask` may read the results.
"""

import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .agents import BadReply, Client, run_agent
from .breaking import SAME_WORDS, Names, confirmed_by, headline_of, new_york_day, stocks, title_pattern, without_site
from .budget import NEW_YORK
from .companies import TickerCheck
from .config import Settings
from .records import WorldReport
from .tables import Evidence, WorldEvent
from .watching import followed

WINDOW = timedelta(hours=1)
USUAL = 24        # hours that today's coverage is compared with
ENOUGH_HOURS = 6  # with fewer, only the number of sites counts
SHOWN_FROM = 2    # importance
ALERT_FROM = 3
NAME = re.compile(r"\b[A-Z][a-z]{2,}\b")
KEPT_WORDS = 3    # sites. Rarer words aren't remembered


def story(title: str) -> str:
    return re.sub(r"\W+", " ", without_site(title).lower()).strip()


@dataclass(frozen=True)
class Report:
    site: str
    title: str
    url: str
    about: str
    at: datetime     # when it was published
    seen: datetime   # when the list had it


class Tally:
    """Who wrote about what in the past hour, and how much is usual. It lives in the state of the `headlines` collector."""

    def __init__(self, state: dict, settings: Settings):
        self.config = settings.monitor.world
        self._words, self._ignored = title_pattern(self.config.words), {w.lower() for w in self.config.ignore}
        self.hours: dict[str, dict] = state.get("hours", {})
        self.reports = [Report(r[0], r[1], r[2], r[3], datetime.fromisoformat(r[4]), datetime.fromisoformat(r[5])) for r in state.get("reports", ())]

    def add(self, article: dict, seen: datetime) -> None:
        title = article.get("title") or ""
        if article.get("lang") == "en" and article.get("domain") and self._words.search(without_site(title)):
            self.reports.append(Report(article["domain"], title, str(article.get("url", "")), article.get("desc") or "",
                                       datetime.fromisoformat(article["date"]), seen))

    def state(self, end: datetime) -> dict:
        """What to remember: the past hour's reports, and how many sites wrote about each subject in the hours before."""
        by_hour = defaultdict(list)
        for r in self.reports:
            by_hour[f"{r.seen:%Y%m%d%H}"].append(r)
        for hour, some in by_hour.items():
            # The window drops reports, so an hour is only ever counted up.
            before = self.hours.get(hour, {"sites": 0, "words": {}})
            words = {w: len(sites) for w, sites in self._subjects(some).items() if len(sites) >= KEPT_WORDS}
            self.hours[hour] = {"sites": max(before["sites"], len({r.site for r in some})),
                                "words": {w: max(words.get(w, 0), before["words"].get(w, 0)) for w in words.keys() | before["words"].keys()}}
        oldest = f"{end - timedelta(hours=USUAL + 1):%Y%m%d%H}"
        kept = [[r.site, r.title, r.url, r.about[:600], r.at.isoformat(), r.seen.isoformat()] for r in self.reports if r.seen > end - WINDOW]
        return {"hours": {h: v for h, v in self.hours.items() if h >= oldest}, "reports": kept}

    def _subjects(self, reports: Sequence[Report]) -> dict[str, set[str]]:
        found = defaultdict(set)
        for r in reports:
            for word in set(NAME.findall(without_site(r.title))):
                if word.lower() not in self._ignored and not self._words.fullmatch(word):
                    found[word].add(r.site)
        return found

    def usual(self, word: str, end: datetime) -> float | None:
        """The usual share of the sites that wrote about this, or None without enough history."""
        recent = f"{end - WINDOW:%Y%m%d%H}"
        past = [h for hour, h in self.hours.items() if hour < recent and h["sites"]]
        return sum(h["words"].get(word, 0) / h["sites"] for h in past) / len(past) if len(past) >= ENOUGH_HOURS else None

    def events(self, end: datetime) -> list[tuple[str, int, list[Report]]]:
        """Subjects that many more sites than usual write about, each with its number of sites and its main reports."""
        left, found = [r for r in self.reports if r.seen > end - WINDOW], []
        everyone = len({r.site for r in left})
        while True:
            busy = {w: len(sites) for w, sites in self._subjects(left).items() if len(sites) >= self.config.min_sites}
            busy = {w: n for w, n in busy.items() if (usual := self.usual(w, end)) is None or n / everyone >= self.config.times_usual * usual}
            if not busy:
                return found
            word = max(busy, key=lambda w: (busy[w], w))
            mine = [r for r in left if any(same_subject(word, w) for w in NAME.findall(without_site(r.title)))]
            found.append((word, *self._told(mine, end)))
            taken = set(mine)
            left = [r for r in left if r not in taken]  # "Havana" is mostly in the same reports as "Cuba"

    def about(self, subject: str, end: datetime) -> tuple[int, list[Report]]:
        """How many sites wrote about a subject, however few they are, and their main reports."""
        return self._told([r for r in self.reports if r.seen > end - WINDOW and re.search(rf"\b{re.escape(subject)}", r.title, re.I)], end)

    def _told(self, reports: Sequence[Report], end: datetime) -> tuple[int, list[Report]]:
        return len({r.site for r in reports}), main_reports(reports, self.config.headlines, end - timedelta(hours=self.config.max_age_hours))


def main_reports(reports: Sequence[Report], count: int, since: datetime) -> list[Report]:
    """The most widely carried reports, each in its own words and from its own site."""
    carried = defaultdict(list)
    for r in reports:
        if r.at > since and r.url.startswith("http"):
            carried[story(r.title)].append(r)
    chosen: list[Report] = []
    for title in sorted(carried, key=lambda t: (-len({r.site for r in carried[t]}), -max(r.at for r in carried[t]).timestamp(), t)):
        first = min(carried[title], key=lambda r: (r.at, r.url))
        if not any(r.site == first.site or fuzz.token_set_ratio(title, story(r.title)) >= SAME_WORDS for r in chosen):
            chosen.append(first)
        if len(chosen) == count:
            break
    return chosen


def same_subject(one: str, other: str) -> bool:
    """Cuba and Cuban, or Ukraine and Ukrainian."""
    short, long = sorted((one.lower(), other.lower()), key=len)
    return long.startswith(short[:max(4, len(short) - 2)])


def wanted(session: Session, settings: Settings, subject: str, now: datetime) -> bool:
    """Whether Claude should read about this: not if it did lately, or if the day's limit is reached."""
    config = settings.monitor.world
    found = session.execute(select(WorldEvent.subject, WorldEvent.found_at).where(
        WorldEvent.found_at <= now, WorldEvent.found_at > now - timedelta(days=1))).all()
    lately = any(same_subject(subject, s) and at > now - timedelta(hours=config.again_hours) for s, at in found)
    return not lately and sum(at >= new_york_day(now) for _, at in found) < config.per_day


# --- what Claude reads


def unread(sessions: sessionmaker[Session], settings: Settings, now: datetime) -> list[int]:
    with sessions() as session:
        return list(session.scalars(select(WorldEvent.id).where(
            WorldEvent.read_at.is_(None), WorldEvent.found_at > now - timedelta(hours=settings.monitor.world.max_age_hours),
            WorldEvent.found_at <= now).order_by(WorldEvent.id)))


def read_event(sessions: sessionmaker[Session], settings: Settings, client: Client, event_id: int, *, clock: Callable[[], datetime]) -> str | None:
    """Have Claude read one event. Returns why it was dropped, or None if it is shown. Raises on a budget stop or a failed call."""
    now = clock()
    with sessions() as session:
        event = session.get_one(WorldEvent, event_id)
        ids, subject, sites = event.evidence_ids, event.subject, event.sites
        earlier = session.execute(select(WorldEvent.found_at, WorldEvent.headline).where(
            WorldEvent.headline.is_not(None), WorldEvent.dropped.is_(None), WorldEvent.found_at < event.found_at,
            WorldEvent.found_at > event.found_at - timedelta(days=2)).order_by(WorldEvent.id)).all()
    try:
        reply = run_agent(sessions, settings, client, "world_event", WorldReport, evidence_ids=ids, as_of=now, inputs={
            "subject": subject, "news_sites_in_the_past_hour": sites, "funds": settings.benchmarks,
            "already_reported": [{"at": at.isoformat(), "headline": said} for at, said in earlier]})
    except BadReply as e:
        with sessions.begin() as session:
            event = session.get_one(WorldEvent, event_id)
            event.run_id, event.read_at, event.dropped = e.run_id, now, "Claude gave no usable answer"
        return event.dropped
    report, now = reply.output, clock()
    with sessions.begin() as session:
        event = session.get_one(WorldEvent, event_id)
        reports = session.scalars(select(Evidence).where(Evidence.id.in_(ids)).order_by(Evidence.id)).all()
        effects = _effects(session, settings, report, now)
        event.run_id, event.read_at, event.importance = reply.run_id, now, report.importance
        event.dropped = ("no quote held up" if not report.claims else "not new" if not report.is_new else
                         "not important for stocks" if report.importance < SHOWN_FROM else "no listed company" if not effects else None)
        if event.dropped is None:
            event.headline = headline_of(report.headline, report.claims, reports[0].title)
            event.claims, event.effects = [c.model_dump() for c in report.claims], effects
            event.confirmed_by = confirmed_by(reports)
            event.confirmed_at = now if event.confirmed_by else None
        return event.dropped


def _effects(session: Session, settings: Settings, report: WorldReport, now: datetime) -> list[dict]:
    """The companies that are really listed and trade enough, with their registered tickers."""
    check, known, found = TickerCheck(session, settings.known_as), stocks(session, settings, now), {}
    for e in report.effects[:settings.monitor.world.companies]:
        ticker = e.ticker.upper().lstrip("$")
        symbol = ticker if ticker in settings.benchmarks else check(e.ticker, e.company) or check.find(e.company)
        if symbol and (symbol in known or symbol in settings.benchmarks):
            found.setdefault(symbol, {"ticker": symbol, "company": e.company, "direction": e.direction, "why": e.why, "tie": e.tie})
    return list(found.values())


# --- telling the owner


def message(event: WorldEvent) -> str:
    def listed(direction: str) -> str:
        return ", ".join(f"{e['company']} ({e['ticker']})" for e in event.effects if e["direction"] == direction)
    lines = [f"World event: {event.headline}", *(f"{label}: {some}" for direction, label in (
        ("bearish", "Could hurt"), ("bullish", "Could help"), ("unclear", "Could go either way for")) if (some := listed(direction)))]
    return "\n".join([*lines, f"{event.sites} news sites wrote about it within an hour, seen at {event.found_at.astimezone(NEW_YORK):%H:%M} New York time.",
                      "The companies are Claude's judgment and not from the news. Prices may have moved already. This is no advice."])


def tell(sessions: sessionmaker[Session], settings: Settings, send: Callable[[str], None], now: datetime) -> int:
    """Send each confirmed event once if it matters, or if it touches a company that the owner follows."""
    told = 0
    with sessions() as session:
        mine = set(followed(session)) | set(settings.watchlist)
        ids = [e.id for e in session.scalars(select(WorldEvent).where(
            WorldEvent.confirmed_at > now - timedelta(hours=settings.monitor.world.max_age_hours), WorldEvent.told_at.is_(None)).order_by(WorldEvent.id))
            if e.importance >= ALERT_FROM or mine & {x["ticker"] for x in e.effects}]
    for event_id in ids:
        with sessions.begin() as session:
            event = session.get_one(WorldEvent, event_id, with_for_update=True)
            send(message(event))  # before the time is stored, so a failed message is tried again
            event.told_at = now
        told += 1
    return told


def confirmed(session: Session, since: datetime, now: datetime) -> list[WorldEvent]:
    return list(session.scalars(select(WorldEvent).where(WorldEvent.confirmed_at > since, WorldEvent.confirmed_at <= now)
                                .order_by(WorldEvent.confirmed_at.desc(), WorldEvent.id.desc())))

