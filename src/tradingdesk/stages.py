"""Two-stage agents: one searches the web, then a second without tools writes the records."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlsplit

import anthropic
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from .agents import WebPage, run_agent
from .config import Settings
from .evidence import add_evidence
from .records import ResearchNotes


@dataclass
class Written[T: BaseModel]:
    output: T
    run_id: int
    moment: datetime  # when the write-up ran, which is after the pages were saved
    pages: int
    dropped_claims: list[dict]
    cost_usd: Decimal


def save_pages(sessions: sessionmaker[Session], pages: Sequence[WebPage], moment: datetime) -> list[int]:
    with sessions.begin() as session:
        return [add_evidence(session, source="web", kind="web", external_id=p.url, url=p.url,
                             author=urlsplit(p.url).hostname, title=p.title.replace("\x00", ""),
                             text=p.text.replace("\x00", ""), first_seen_at=moment)[0] for p in pages]


def research_and_write[T: BaseModel](
    sessions: sessionmaker[Session], settings: Settings, client: anthropic.Anthropic, *,
    researcher: str, writer: str, output_model: type[T], inputs: dict, evidence_ids: list[int],
    now: datetime, live: bool, research_chars: int, write_up_chars: int,
    check: Callable[[T], None], excerpts: dict[int, str] | None = None,
) -> Written[T]:
    """Run both stages. A replay (live=False) skips the first, since the web shows the present."""
    ids, pages, cost, moment = list(evidence_ids), [], Decimal(0), now
    if live:
        notes = run_agent(sessions, settings, client, researcher, ResearchNotes, inputs=inputs,
                          evidence_ids=ids, as_of=now, text_chars=research_chars)
        pages, cost, moment = notes.pages, notes.cost_usd, datetime.now(UTC)
        ids += [i for i in dict.fromkeys(save_pages(sessions, pages, moment)) if i not in ids]
        inputs = inputs | {"research_notes": notes.output.text}
    reply = run_agent(sessions, settings, client, writer, output_model, inputs=inputs, evidence_ids=ids,
                      as_of=moment, text_chars=write_up_chars, check=check, excerpts=excerpts)
    return Written(reply.output, reply.run_id, moment, len(pages), reply.dropped_claims, cost + reply.cost_usd)
