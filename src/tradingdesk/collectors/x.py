"""X: recent posts on each topic, within a hard daily cap on posts paid for.

Docs: https://docs.x.com/x-api/posts/search-recent-posts, https://docs.x.com/developer-terms/policy
X allows analysis only for a use you have described to it, and expects deleted posts to be deleted
here too. So this is off by default, stores no usernames or account ids, and keeps text briefly.
"""

import re
from datetime import datetime, timedelta

from ..http import SourceError
from .base import Context, collector

SMALLEST_PAGE = 10


def without_handles(text: str) -> str:
    return re.sub(r"(?<!\w)@\w{1,15}", "@user", text)


@collector("x", "x_bearer_token")
def x(ctx: Context) -> None:
    http = ctx.make_http(min_interval=1, headers={
        "Authorization": f"Bearer {ctx.env.x_bearer_token.get_secret_value()}"},
        attempts=1)  # a retry could be charged twice
    # Spread what is left of the cap over the runs left today, so mornings don't use it all.
    left = ctx.settings.x_daily_post_cap - ctx.billed_today()
    minutes_left = 24 * 60 - (ctx.now.hour * 60 + ctx.now.minute)
    runs_left = max(1, minutes_left // ctx.settings.collectors[ctx.name].interval_minutes)
    allowance = min(left, max(left // runs_left, SMALLEST_PAGE))
    newest = ctx.state.setdefault("newest", {})
    # Rotate which topic goes first, because the allowance may not reach them all.
    topics = list(ctx.settings.topics.items())
    turn = ctx.state["turn"] = (ctx.state.get("turn", -1) + 1) % len(topics)
    for topic, config in topics[turn:] + topics[:turn]:
        if allowance < SMALLEST_PAGE:
            break
        size = min(100, allowance)
        params = {"query": f"({config.x}) lang:en -is:retweet", "max_results": size,
                  "post.fields": "id,text,created_at,author_id"}
        # Ask by time, not since_id, because X rejects ids more than a week old.
        start = max(datetime.fromisoformat(newest[topic]) if topic in newest else ctx.since,
                    ctx.now - timedelta(days=6, hours=23))
        params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        ctx.bill(size)  # assume the most, then correct it once the reply is in
        page = http.json("https://api.x.com/2/tweets/search/recent", params=params)
        posts = page.get("data", [])
        ctx.bill(len(posts) - size)
        allowance -= len(posts)
        if not posts and page.get("errors"):
            raise SourceError(f"X: {page['errors'][0].get('title')}")
        for post in posts:
            created = datetime.fromisoformat(post["created_at"])
            ctx.save_evidence(kind="social", external_id=post["id"],
                              url=f"https://x.com/i/status/{post['id']}",
                              author=ctx.pseudonym(post["author_id"]), title="",
                              text=without_handles(post["text"]), topics=[topic],
                              published_at=created, public_at=created)
        if posts:
            newest[topic] = max(p["created_at"] for p in posts)
