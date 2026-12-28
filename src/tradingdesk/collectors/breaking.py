"""Fast sources for the breaking-news monitor: new 8-K filings, headlines, trading halts and chosen X accounts.

They can run every minute because each look is small. What they find is judged in `breaking.py`.
"""

import time
from datetime import UTC, datetime, timedelta

import feedparser
from sqlalchemy.dialects.postgresql import insert

from .. import world_events
from ..breaking import Names, stocks, title_pattern, without_site
from ..budget import NEW_YORK
from ..evidence import add_evidence
from ..http import Http, SourceError
from ..tables import TradingHalt, WorldEvent
from .base import Context, collector
from .sec import _http, _latest, _save_filing, _tickers
from .world_news import FILES, _articles, file_times, story
from .x import SMALLEST_PAGE, without_handles

HALTS = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
ARRIVES = timedelta(minutes=3)      # GDELT's files come about two minutes after the time in their name
STILL_COMING = timedelta(minutes=20)  # a file that is missing may only be late
REACH = timedelta(hours=2)
TICKERS_KEPT = 6 * 3600  # seconds
USER_COST = 2  # looking up an account costs as much as two posts
LIMIT_REACHED = "today's limit of paid posts is reached"
_kept: dict[str, tuple[float, dict]] = {}


def _known_tickers(http: Http) -> dict[int, list[str]]:
    """The SEC's list is a megabyte and rarely changes, so a monitor that stays running fetches it once."""
    at, found = _kept.get("tickers", (0.0, {}))
    if not found or time.monotonic() - at > TICKERS_KEPT:
        found = _tickers(http)
        _kept["tickers"] = (time.monotonic(), found)
    return found


@collector("sec_breaking", "sec_user_agent")
def sec_breaking(ctx: Context) -> None:
    """8-K filings, in which companies must report important events. Saved exactly as `sec_filings` saves them."""
    http = _http(ctx)
    for accession, cik in dict(_latest(ctx, http, ("8-K",))).items():
        if not ctx.has_evidence(accession, "sec_filings"):
            _save_filing(ctx, http, accession, cik, _known_tickers(http))


@collector("headlines")
def headlines(ctx: Context) -> None:
    """Stories from GDELT's list whose title names a listed company and has one of the monitor's words.

    The same files show which subject is suddenly everywhere, for `world_events`.
    """
    config = ctx.settings.monitor
    with ctx.sessions() as session:
        names = Names(session, ctx.settings, stocks(session, ctx.settings, ctx.now))
    words, http = title_pattern(config.words), ctx.make_http(min_interval=0.2)
    end = ctx.now - ARRIVES
    start = max(datetime.fromisoformat(ctx.state["read_to"]) if "read_to" in ctx.state else end - REACH, end - REACH)
    late = [t for text in ctx.state.get("late", ()) if (t := datetime.fromisoformat(text)) > end - STILL_COMING]
    missing, found, tally = [], {}, world_events.Tally(ctx.state.get("world", {}), ctx.settings)
    for moment in [*late, *file_times(start, end)]:
        try:
            body = http.get(f"{FILES}/{moment:%Y%m%d%H%M}00.gal.json.gz").content
        except SourceError as e:
            if "status 404" not in str(e):
                raise
            missing.append(moment.isoformat())  # not every minute has a file
            continue
        for article in _articles(body):
            tally.add(article, moment)
            title, url = without_site(article.get("title") or ""), str(article.get("url", ""))
            if article.get("lang") != "en" or not url.startswith("http") or not words.search(title):
                continue
            published = datetime.fromisoformat(article["date"])
            if not ctx.now - timedelta(hours=config.max_age_hours) < published <= ctx.now:
                continue
            if tickers := names.find(title):
                # One agency report on many sites counts once, under the site that had it first.
                seen = found.setdefault(story(title), {"article": article, "at": published, "tickers": tickers, "sites": set()})
                seen["sites"].add(article.get("domain"))
    ctx.state.update(read_to=end.isoformat(), late=missing)
    keep = max(1, round(config.headlines_per_hour * max(0.25, (end - start) / timedelta(hours=1))))
    for subject, sites, reports in tally.events(end):
        if not names.find(subject):  # a company's own news goes the usual way
            save_event(ctx, subject, sites, reports)
    ctx.state["world"] = tally.state(end)
    ranked = sorted(found.values(), key=lambda f: (-len(f["sites"]), f["at"], f["article"]["url"]))
    for item in ranked[:keep]:
        article = item["article"]
        ctx.save_evidence(kind="news", external_id=article["url"], url=article["url"], author=article.get("domain"),
                          title=article["title"], text=article.get("desc") or "", tickers=item["tickers"],
                          published_at=item["at"], public_at=item["at"])


def save_event(ctx: Context, subject: str, sites: int, reports: list[world_events.Report]) -> None:
    with ctx.sessions() as session:
        if not reports or not world_events.wanted(session, ctx.settings, subject, ctx.now):
            return
    ids = [ctx.save_evidence(source="world_events", kind="news", external_id=r.url, url=r.url, author=r.site, title=r.title, text=r.about,
                             published_at=r.at, public_at=r.at) for r in reports]
    with ctx.sessions.begin() as session:
        session.add(WorldEvent(subject=subject, sites=sites, evidence_ids=list(dict.fromkeys(ids)), found_at=ctx.now))


def look_up_event(sessions, settings, env, subject: str, at: datetime, make_http=Http) -> int | None:
    """Store what the hour before `at` said about a subject the owner names, and return the event's id."""
    http, tally, end = make_http(min_interval=0.2), world_events.Tally({}, settings), at - ARRIVES
    for moment in file_times(end - world_events.WINDOW, end):
        try:
            for article in _articles(http.get(f"{FILES}/{moment:%Y%m%d%H%M}00.gal.json.gz").content):
                tally.add(article, moment)
        except SourceError as e:
            if "status 404" not in str(e):
                raise
    sites, reports = tally.about(subject, end)
    if not reports:
        return None
    with sessions.begin() as session:
        ids = [add_evidence(session, source="world_events", kind="news", external_id=r.url, url=r.url, author=r.site, title=r.title, text=r.about,
                            published_at=r.at, first_seen_at=min(r.seen, at), backfilled=True)[0] for r in reports]
        event = WorldEvent(subject=subject, sites=sites, evidence_ids=list(dict.fromkeys(ids)), found_at=at)
        session.add(event)
        session.flush()
        return event.id


@collector("trading_halts")
def trading_halts(ctx: Context) -> None:
    """Stocks whose trading was stopped, on any US exchange: for news, or after a sharp move.

    Nasdaq asks for at most one look a minute: https://www.nasdaqtrader.com/Trader.aspx?id=TradeHaltRSS
    """
    feed = feedparser.parse(ctx.make_http(attempts=1).get(HALTS).content)
    if feed.bozo and not feed.entries:
        raise SourceError("Nasdaq's list of halts could not be read")
    rows = {}
    for entry in feed.entries:
        symbol, reason = entry.get("ndaq_issuesymbol", "").strip(), entry.get("ndaq_reasoncode", "").strip()
        try:
            clock = entry.get("ndaq_halttime", "").strip().split(".")[0]
            halted = datetime.strptime(f"{entry.get('ndaq_haltdate', '').strip()} {clock}", "%m/%d/%Y %H:%M:%S").replace(tzinfo=NEW_YORK)
        except ValueError as e:
            raise SourceError("Nasdaq changed the form of its list of halts") from e
        if symbol and reason:
            rows[symbol, halted, reason] = dict(symbol=symbol, reason=reason, halted_at=halted, first_seen_at=datetime.now(UTC))
    ctx.received += len(rows)
    if rows:
        with ctx.sessions.begin() as session:
            ctx.added += len(session.scalars(insert(TradingHalt).values(list(rows.values())).on_conflict_do_nothing()
                                             .returning(TradingHalt.id)).all())


@collector("x_breaking", "x_bearer_token")
def x_breaking(ctx: Context) -> None:
    """New posts of the accounts under `monitor.x_accounts`, within a hard daily cap on posts paid for.

    X's live stream bills whatever it delivers, so its cost can't be limited beforehand. This asks every minute
    instead, and each question names the most posts it accepts, so the cap can't be passed.
    Docs: https://docs.x.com/x-api/posts/search-recent-posts
    """
    config = ctx.settings.monitor
    accounts = [a for group in config.x_accounts.values() for a in group]
    if not accounts:
        ctx.warning = "no accounts under monitor.x_accounts in config/settings.yaml"
        return
    http = ctx.make_http(min_interval=1, attempts=1,  # a retry could be charged twice
                         headers={"Authorization": f"Bearer {ctx.env.x_bearer_token.get_secret_value()}"})
    known = ctx.state.get("accounts", {})
    if new := [a for a in accounts if a.lower() not in {k.lower() for k in (*known.values(), *ctx.state.get("unknown", ()))}]:
        if _left_today(ctx) < USER_COST * len(new):
            ctx.warning = LIMIT_REACHED
            return
        _look_up(ctx, http, new)
        return  # what it found is kept even if the next question fails. The posts come with the next look
    if unknown := [a for a in ctx.state.get("unknown", ()) if a in accounts]:
        ctx.warning = f"X doesn't know these accounts: {', '.join(unknown)}"
    size = min(100, _left_today(ctx))
    if size < SMALLEST_PAGE:
        ctx.warning = LIMIT_REACHED
        return
    wanted = {a.lower() for a in accounts}
    asked = [a for a in known.values() if a.lower() in wanted]
    if not asked:
        return
    params = {"query": f"({' OR '.join(f'from:{a}' for a in asked)}) -is:retweet -is:reply", "max_results": size,
              "post.fields": "id,text,created_at,author_id"}
    newest = datetime.fromisoformat(ctx.state["newest"]) if "newest" in ctx.state else ctx.now - timedelta(minutes=30)
    # One second later, so that the last post isn't paid for again.
    start = max(newest + timedelta(seconds=1), ctx.now - timedelta(hours=config.max_age_hours))
    if start > ctx.now - timedelta(seconds=30):  # X refuses a time this close to now
        return
    params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    ctx.bill(size)  # assume the most, then correct it once the reply is in
    page = http.json("https://api.x.com/2/tweets/search/recent", params=params)
    posts = page.get("data", [])
    ctx.bill(len(posts) - size)
    if not posts and page.get("errors"):
        raise SourceError(f"X: {page['errors'][0].get('title')}")
    for post in posts:
        created = datetime.fromisoformat(post["created_at"])
        ctx.save_evidence(kind="social", external_id=post["id"], url=f"https://x.com/i/status/{post['id']}",
                          author=ctx.pseudonym(post["author_id"]), title="", text=without_handles(post["text"]),
                          tickers=[], published_at=created, public_at=created)  # `posts.py` works out what it is about
    if posts:
        ctx.state["newest"] = max(p["created_at"] for p in posts)


def _left_today(ctx: Context) -> int:
    return ctx.settings.monitor.x_daily_post_cap - ctx.billed_today()


def _look_up(ctx: Context, http: Http, accounts: list[str]) -> None:
    """Keep which account stands behind which pseudonym, for the accounts the owner chose and no others."""
    ctx.bill(USER_COST * len(accounts))
    users = http.json("https://api.x.com/2/users/by", params={"usernames": ",".join(accounts)}).get("data", [])
    found = {ctx.pseudonym(u["id"]): u["username"] for u in users}
    missing = [a for a in accounts if a.lower() not in {name.lower() for name in found.values()}]
    ctx.state.update(accounts=ctx.state.get("accounts", {}) | found, unknown=[*ctx.state.get("unknown", ()), *missing])
