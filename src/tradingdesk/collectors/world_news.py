"""Headlines from news sites worldwide, from GDELT's article list, and from Hacker News.

GDELT allows any use without a fee, if it is cited: https://www.gdeltproject.org/about.html
Format: https://blog.gdeltproject.org/announcing-the-gdelt-article-list-rss-feed/
A file lists the title, address and short description of each article, never its text. The files come
in the minutes after each quarter of an hour, about 120 MB a day in all, and are read and thrown away.
"""

import gzip
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from ..http import SourceError
from .base import Context, collector

# The same files as data.gdeltproject.org, whose certificate is not made out to that name.
FILES = "https://storage.googleapis.com/data.gdeltproject.org/gdeltv3/gal"
MINUTES = (1, 2, 16, 17, 31, 32, 46, 47)
SETTLED = timedelta(minutes=20)  # files arrive late
LONGEST = timedelta(hours=24)    # after a longer break, only the last day is read
OLD = timedelta(days=2)          # the list also repeats old articles


def story(title: str) -> str:
    """The same for one agency report on many sites, which each add their own name to the title."""
    return re.sub(r"\W+", " ", re.split(r"\s[|–—-]\s", title)[0].lower()).strip()


def file_times(start: datetime, end: datetime) -> Iterator[datetime]:
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour <= end:
        yield from (t for m in MINUTES if start < (t := hour + timedelta(minutes=m)) <= end)
        hour += timedelta(hours=1)


@collector("world_news")
def world_news(ctx: Context) -> None:
    http = ctx.make_http(min_interval=0.2)
    words = {w.lower() for t in ctx.settings.topics.values() for w in t.keywords} | set(ctx.settings.news.words)
    pattern = re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")\b", re.I)
    end = ctx.now - SETTLED
    start = datetime.fromisoformat(ctx.state["read_to"]) if "read_to" in ctx.state and not ctx.rebuilding else ctx.since
    start = max(start, end - LONGEST) if not ctx.rebuilding else start
    stories: dict[str, dict] = {}
    found = 0
    for moment in file_times(start, end):
        try:
            body = http.get(f"{FILES}/{moment:%Y%m%d%H%M}00.gal.json.gz").content
        except SourceError as e:
            if "status 404" in str(e):
                continue  # not every minute has a file
            raise
        found += 1
        for article in _articles(body):
            if article.get("lang") != "en" or not pattern.search(article.get("title") or ""):
                continue
            published = datetime.fromisoformat(article["date"])
            if not moment - OLD < published <= ctx.now or not str(article.get("url", "")).startswith("http"):
                continue
            seen = stories.setdefault(story(article["title"]), {"first": article, "at": published, "sites": set()})
            seen["sites"].add(article.get("domain"))
    if not found and end - start > timedelta(hours=2):
        raise SourceError("GDELT's article list has no files for this period")
    # A story on many sites is known already, and one on a single site may be early. Keep some of each.
    ranked = sorted(stories.values(), key=lambda s: (-len(s["sites"]), s["first"]["url"]))
    hours = max(1.0, (end - start) / timedelta(hours=1))
    keep = round(ctx.settings.news.stories_per_hour * hours)
    if len(ranked) > keep:
        rest = ranked[keep // 2:]
        step = len(rest) / (keep - keep // 2)
        ranked = ranked[:keep // 2] + [rest[int(i * step)] for i in range(keep - keep // 2)]
    for item in ranked:
        article = item["first"]
        ctx.save_evidence(kind="news", external_id=article["url"], url=article["url"],
                          author=article.get("domain"), title=article["title"], text=article.get("desc") or "",
                          published_at=item["at"], public_at=item["at"])
    ctx.state["read_to"] = end.isoformat()


def _articles(body: bytes) -> Iterator[dict]:
    try:
        lines = gzip.decompress(body).decode("utf-8", errors="replace").splitlines()
    except (OSError, EOFError) as e:
        raise SourceError("GDELT sent a damaged file") from e
    for line in lines:
        try:
            article = json.loads(line)
        except ValueError:
            continue
        if isinstance(article, dict) and article.get("date"):
            yield article


@collector("hacker_news")
def hacker_news(ctx: Context) -> None:
    """Stories that many programmers voted for, often the first sign of a change in technology.
    Docs: https://hn.algolia.com/api"""
    start = min(ctx.since, ctx.now - timedelta(days=1))  # votes take a while to come in
    page = ctx.make_http(min_interval=1).json("https://hn.algolia.com/api/v1/search_by_date", params={
        "tags": "story", "hitsPerPage": 200,
        "numericFilters": f"points>={ctx.settings.news.hacker_news_points},created_at_i>{int(start.timestamp())}"})
    if "hits" not in page:
        raise SourceError("Hacker News returned no list of stories")
    for hit in page["hits"]:
        talk = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        if ctx.has_evidence(hit["objectID"]):
            continue
        created = datetime.fromtimestamp(hit["created_at_i"], UTC)
        ctx.save_evidence(kind="news", external_id=hit["objectID"], url=hit.get("url") or talk,
                          title=hit["title"], text="", published_at=created, public_at=created)
