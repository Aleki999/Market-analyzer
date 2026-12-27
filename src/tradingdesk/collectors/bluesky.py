"""Bluesky: posts that mention a topic keyword or a watched cashtag, from the public stream.

Docs: https://bsky.network/docs/jetstream
Each run picks up where the last one stopped, reads until it has caught up, and ends. When an
author deletes or edits a post, the stored text is erased.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from websockets.sync.client import connect

from ..evidence import withdraw_posts
from ..http import SourceError
from ..tables import Evidence
from .base import Context, collector
from .x import without_handles

URL = "wss://jetstream.us-east.bsky.network/xrpc/network.bsky.jetstream.subscribeEvents"
CAUGHT_UP = timedelta(seconds=5)
LONGEST_RUN = timedelta(minutes=8)
FIRST_REACH = timedelta(minutes=10)


def matcher(phrases: list[str]) -> re.Pattern:
    return re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, phrases)) + r")(?!\w)", re.I)


def stream(cursor: int):
    query = urlencode({"collections": "app.bsky.feed.post", "kinds": "commit", "cursor": cursor})
    with connect(f"{URL}?{query}", max_size=2**22, open_timeout=30) as socket:
        while True:
            yield json.loads(socket.recv(timeout=60))


@collector("bluesky")
def bluesky(ctx: Context) -> None:
    topics = {name: matcher(t.keywords) for name, t in ctx.settings.topics.items() if t.keywords}
    watched = {t: matcher([f"${t}"]) for t in ctx.settings.watchlist}
    started = datetime.now(UTC)
    # The cursor is an event number, or a time in microseconds on the first run.
    cursor = ctx.state.get("seq") or int((ctx.now - FIRST_REACH).timestamp() * 1_000_000)
    resumed_from = ctx.state.get("time")
    gap = None
    for message in stream(cursor):
        event = message.get("payload", {})
        if not event.get("$type", "").endswith("#commit"):
            raise SourceError(f"Bluesky sent {str(message)[:200]}")
        moment = datetime.fromisoformat(event["time"])
        if resumed_from and gap is None:
            gap = moment - datetime.fromisoformat(resumed_from)
        _handle(ctx, event, moment, topics, watched)
        ctx.state.update(seq=event["seq"], time=event["time"])
        now = datetime.now(UTC)
        if now - moment < CAUGHT_UP or now - started > LONGEST_RUN:
            break
    # The server only replays a limited window. Report what fell outside it.
    if gap and gap > timedelta(minutes=5):
        ctx.warning = f"no Bluesky data for {gap} from {resumed_from}"


def _handle(ctx: Context, event: dict, moment: datetime, topics: dict, watched: dict) -> None:
    post_id = f"{event['did']}/{event['rkey']}"
    if event["operation"] != "create":
        # Cheap enough per deletion: the lookup is indexed and nearly always finds nothing.
        with ctx.sessions.begin() as session:
            withdraw_posts(session, Evidence.source == ctx.name,
                           Evidence.external_id == ctx.pseudonym(post_id))
        return
    record = event["record"]
    text = record.get("text", "")
    if "en" not in [lang[:2] for lang in record.get("langs") or ["en"]]:
        return
    found = [name for name, pattern in topics.items() if pattern.search(text)]
    tickers = [ticker for ticker, pattern in watched.items() if pattern.search(text)]
    if found or tickers:
        # The account id is part of a post's address, so only a pseudonym of it is kept.
        ctx.save_evidence(kind="social", external_id=ctx.pseudonym(post_id),
                          author=ctx.pseudonym(event["did"]), title="",
                          text=without_handles(text), topics=found, tickers=tickers,
                          published_at=moment, public_at=moment)
