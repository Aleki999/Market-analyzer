"""Official announcements by RSS, from the addresses under `feeds` in the settings.

Only publishers that allow automated reading belong there: government bodies and central banks.
Newspapers and press-release wires mostly forbid it, or forbid use with AI. One dead feed must not
stop the others, so its failure is a warning unless all of them fail.
"""

from calendar import timegm
from datetime import UTC, datetime

import feedparser

from ..http import Http, SourceError
from .base import Context, collector, html_to_text

SHORTEST = 400  # characters. A feed that gives less only has a teaser, so the page is opened.
AGENT = {"User-Agent": "Mozilla/5.0 (compatible; personal-research-reader)"}


@collector("official_feeds")
def official_feeds(ctx: Context) -> None:
    http, failures = ctx.make_http(min_interval=1, headers=AGENT, attempts=2), []
    for source, url in ctx.settings.feeds.items():
        try:
            _read(ctx, http, source, url)
        except SourceError as e:
            failures.append(f"{source}: {e}")
            ctx.state.setdefault("read", {}).setdefault(source, ctx.since.isoformat())
    if failures and len(failures) == len(ctx.settings.feeds):
        raise SourceError("; ".join(failures))
    ctx.warning = "; ".join(failures) or None


def _read(ctx: Context, http: Http, source: str, url: str) -> None:
    feed = feedparser.parse(http.get(url).content)
    if not feed.entries:
        raise SourceError("the feed is empty or unreadable")
    # `since` belongs to the whole collector, so without this a feed that was down would lose items.
    good = ctx.state.setdefault("read", {})
    since = min(ctx.since, datetime.fromisoformat(good[source])) if source in good else ctx.since
    for entry in feed.entries:
        when = entry.get("published_parsed") or entry.get("updated_parsed")
        link = entry.get("link")
        if not when or not link:
            continue
        published = datetime.fromtimestamp(timegm(when), UTC)
        if published < since or ctx.has_evidence(link, source):
            continue
        full = max((c.get("value", "") for c in entry.get("content", ())), key=len, default="")
        text = html_to_text(full or entry.get("summary", ""))
        if len(text) < SHORTEST:
            try:
                text = max(text, html_to_text(http.get(link).text), key=len)
            except SourceError:
                pass  # the teaser is better than nothing
        ctx.save_evidence(source=source, kind="macro", external_id=link, url=link,
                          title=html_to_text(entry.get("title", "")), text=text,
                          published_at=published, public_at=published)
    good[source] = ctx.now.isoformat()
