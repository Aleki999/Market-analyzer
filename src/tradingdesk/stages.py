"""Two-stage agents: one searches the web, then a second without tools writes the records."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .agents import Client, WebPage, run_agent
from .config import Settings
from .evidence import add_evidence
from .records import ResearchNotes
from .tables import AgentRun

REUSE = timedelta(hours=12)
MOVING = "previous_overview_covers_until"  # an input that follows the clock


@dataclass
class Written[T: BaseModel]:
    output: T
    run_id: int
    moment: datetime  # when the write-up ran, which is after the pages were saved
    pages: int
    dropped_claims: list[dict]
    cost_usd: Decimal


def _published(page: WebPage, moment: datetime) -> datetime | None:
    """A date in the future is a mistake on the page, so it counts as unknown."""
    at = datetime.fromisoformat(page.published) if page.published else None
    return at if at and at <= moment else None


def save_pages(sessions: sessionmaker[Session], pages: Sequence[WebPage], moment: datetime) -> list[int]:
    with sessions.begin() as session:
        return [add_evidence(session, source="web", kind="web", external_id=p.url, url=p.url,
                             author=urlsplit(p.url).hostname, title=p.title.replace("\x00", ""),
                             text=p.text.replace("\x00", ""), published_at=_published(p, moment),
                             first_seen_at=moment)[0] for p in pages]


def unused_research(sessions: sessionmaker[Session], researcher: str, writer: str, inputs: dict,
                    now: datetime) -> AgentRun | None:
    """Notes on the same inputs that a run left behind when it stopped before writing them up."""
    def comparable(values: dict) -> dict:
        return {k: v for k, v in json.loads(json.dumps(values)).items() if k != MOVING}

    with sessions() as session:
        written = session.scalar(select(AgentRun.started_at).where(
            AgentRun.agent == writer, AgentRun.status == "succeeded")
            .order_by(AgentRun.started_at.desc()).limit(1))
        for run in session.scalars(select(AgentRun).where(
                AgentRun.agent == researcher, AgentRun.status == "succeeded",
                AgentRun.finished_at > now - REUSE).order_by(AgentRun.started_at.desc())):
            if written and run.started_at < written:
                return None
            if comparable(run.inputs) == comparable(inputs):
                session.expunge(run)
                return run
    return None


def research_and_write[T: BaseModel](
    sessions: sessionmaker[Session], settings: Settings, client: Client, *,
    researcher: str, writer: str, output_model: type[T], inputs: dict, evidence_ids: list[int],
    now: datetime, live: bool, research_chars: int, write_up_chars: int,
    check: Callable[[T], None], excerpts: dict[int, str] | None = None,
) -> Written[T]:
    """Run both stages. A replay (live=False) skips the first, since the web shows the present.

    Searching is the expensive part, so when a run stops between the stages, at a spending or plan limit
    for example, the next one picks up the notes instead of searching again."""
    ids, found, cost, moment = list(evidence_ids), [], Decimal(0), now
    if live:
        if earlier := unused_research(sessions, researcher, writer, inputs, now):
            found, text = earlier.page_ids, earlier.output["text"]
        else:
            notes = run_agent(sessions, settings, client, researcher, ResearchNotes, inputs=inputs,
                              evidence_ids=ids, as_of=now, text_chars=research_chars)
            found, text = list(dict.fromkeys(save_pages(sessions, notes.pages, datetime.now(UTC)))), notes.output.text
            cost = notes.cost_usd
            with sessions.begin() as session:
                session.get_one(AgentRun, notes.run_id).page_ids = found
        moment = datetime.now(UTC)
        ids += [i for i in found if i not in ids]
        inputs = inputs | {"research_notes": text}
    reply = run_agent(sessions, settings, client, writer, output_model, inputs=inputs, evidence_ids=ids,
                      as_of=moment, text_chars=write_up_chars, check=check, excerpts=excerpts)
    return Written(reply.output, reply.run_id, moment, len(found), reply.dropped_claims, cost + reply.cost_usd)
