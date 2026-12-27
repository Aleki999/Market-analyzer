"""The one path through which any agent calls Claude."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from .budget import cost_usd, lock_budget, spent_today_usd, worst_case_usd, worst_case_web_usd
from .config import ROOT, Settings, WebLimits
from .evidence import drop_unsupported_claims, load_evidence
from .tables import AgentRun

MAX_RESUMES = 5


class AgentError(RuntimeError):
    def __init__(self, message: str, run_id: int):
        super().__init__(message)
        self.run_id = run_id


class BudgetExceeded(AgentError):
    pass


class AgentFailed(AgentError):
    pass


class BadReply(AgentFailed):
    """Claude answered, but the answer was refused, cut short or invalid."""

    def __init__(self, message: str, run_id: int, cost_usd: Decimal):
        super().__init__(message, run_id)
        self.cost_usd = cost_usd


@dataclass
class AgentResult[T: BaseModel]:
    run_id: int
    output: T
    dropped_claims: list[dict]
    cost_usd: Decimal
    pages: list["WebPage"] = field(default_factory=list)


@dataclass
class WebPage:
    """Text that Claude read on the web: a page it opened, or passages it cited from a search."""

    url: str
    title: str
    text: str


def load_prompt(name: str, prompts_dir: Path) -> tuple[str, str]:
    prompt = "\n\n".join((prompts_dir / f).read_text().strip() for f in ("_shared.md", f"{name}.md"))
    return prompt, hashlib.sha256(prompt.encode()).hexdigest()[:12]


def _web_tools(web: WebLimits) -> list[dict]:
    # Called directly, not from code that Claude writes, so that every page comes back to us in full
    # and the limits count across a resumed turn.
    direct = {"allowed_callers": ["direct"]}
    return [{"type": "web_search_20260318", "name": "web_search", "max_uses": web.searches, **direct},
            {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": web.pages,
             "max_content_tokens": web.page_tokens, **direct}]


def _pages(blocks: list) -> list[WebPage]:
    """Pages opened, then cited passages of pages that were only found. PDFs and errors have no text."""
    pages: dict[str, WebPage] = {}
    for block in blocks:
        if block.type == "web_fetch_tool_result" and block.content.type == "web_fetch_result":
            document = block.content.content
            if document.source.type == "text" and document.source.data.strip():
                pages[block.content.url] = WebPage(
                    block.content.url, document.title or "", document.source.data)
    cited: dict[str, WebPage] = {}
    for block in blocks:
        for c in (getattr(block, "citations", None) or ()) if block.type == "text" else ():
            if c.type == "web_search_result_location" and c.url not in pages:
                page = cited.setdefault(c.url, WebPage(c.url, c.title or "", ""))
                if c.cited_text not in page.text:
                    page.text = f"{page.text}\n{c.cited_text}".strip()
    return [*pages.values(), *cited.values()]


def _final_text(blocks: list) -> str:
    """What Claude wrote after its last search or page."""
    last = max((i for i, b in enumerate(blocks) if b.type.endswith("_tool_result")), default=-1)
    return "".join(b.text for b in blocks[last + 1:] if b.type == "text").strip()


def run_agent[T: BaseModel](
    sessions: sessionmaker[Session],
    settings: Settings,
    client: anthropic.Anthropic,
    name: str,
    output_model: type[T],
    *,
    inputs: dict,
    evidence_ids: list[int],
    as_of: datetime | None = None,
    prompts_dir: Path = ROOT / "prompts",
    text_chars: int | None = None,
    excerpts: dict[int, str] | None = None,
    check: Callable[[T], None] | None = None,
) -> AgentResult[T]:
    """Run one agent, record it, and return output whose every claim was found in the evidence.

    Raises BudgetExceeded without calling Claude if the call could pass the daily cap, and
    AgentFailed if the call fails, as BadReply if the reply is refused, cut short or invalid. `check`
    can raise ValueError to reject a reply. Partial output is never returned. `text_chars` cuts long
    items short, except web pages. `excerpts` replaces the text shown of an item with parts of it.

    An agent with `web` in its settings searches the web and answers in free text, so its output model
    has the one field `text`. Its result lists the pages it read, for the caller to save as evidence.
    """
    as_of = as_of or datetime.now(UTC)
    if as_of.tzinfo is None:
        raise ValueError("as_of needs a timezone")
    agent = settings.agents[name]
    price = settings.prices[agent.model]
    system, version = load_prompt(name, prompts_dir)
    web = agent.web
    schema = None if web else anthropic.transform_schema(output_model)

    with sessions.begin() as session:
        evidence = load_evidence(session, evidence_ids, as_of)
        session.expunge_all()
        content = json.dumps({
            "current_time": as_of.isoformat(),
            "inputs": inputs,
            "evidence": [{
                "id": e.id, "source": e.source, "kind": e.kind, "author": e.author,
                "published_at": e.published_at.isoformat() if e.published_at else None,
                "title": e.title,
                # Web pages were already cut to size when Claude opened them.
                "text": (excerpts or {}).get(e.id) or (e.text if e.kind == "web" else e.text[:text_chars]),
                **({"url": e.url} if e.kind == "web" else {}),
            } for e in evidence],
        }, ensure_ascii=False)

        lock_budget(session)
        prompt = system + json.dumps(schema) + content
        reserve = (worst_case_web_usd(price, prompt, agent.max_tokens, web, settings.web_search_usd)
                   if web else worst_case_usd(price, prompt, agent.max_tokens))
        spent = spent_today_usd(session)
        cap = Decimal(str(settings.budget.daily_cap_usd))
        blocked = spent + reserve > cap
        run = AgentRun(
            agent=name, prompt_version=version, model=agent.model, as_of=as_of, inputs=inputs,
            input_evidence_ids=[e.id for e in evidence],
            status="blocked" if blocked else "running", cost_usd=0 if blocked else reserve)
        if blocked:
            run.finished_at = datetime.now(UTC)
            run.error = f"daily cap ${cap}: ${spent} used, this call could cost up to ${reserve}"
        session.add(run)
        session.flush()
        run_id, error = run.id, run.error
    if blocked:
        raise BudgetExceeded(error, run_id)

    def finish(status: str, **fields) -> None:
        with sessions.begin() as session:
            row = session.get_one(AgentRun, run_id)
            row.status, row.finished_at = status, datetime.now(UTC)
            for key, value in fields.items():
                setattr(row, key, value)

    request = dict(
        model=agent.model, max_tokens=agent.max_tokens, thinking={"type": "adaptive"}, system=system,
        messages=[{"role": "user", "content": content}], output_config={"effort": agent.effort})
    if web:
        request["tools"] = _web_tools(web)
    else:
        request["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    counts = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"), 0)
    if web:
        counts["web_searches"] = 0
    cost, blocks = Decimal(0), []

    for resumes in range(MAX_RESUMES + 1):
        try:
            if web:  # searching can take minutes, and a silent connection may be dropped
                with client.messages.stream(**request) as stream:
                    reply = stream.get_final_message()
            else:
                reply = client.messages.create(**request)
        except anthropic.APIStatusError as e:
            # An error that arrives inside a stream has status 200, and that call may have been billed.
            finish("failed", error=f"API error {e.status_code}: {e.message}", tokens=counts,
                   cost_usd=cost if e.status_code >= 400 else reserve)
            raise AgentFailed(f"{name}: API error {e.status_code}", run_id) from e
        except Exception as e:
            # The call may have been billed, so the reserved amount stays counted.
            finish("failed", error=f"{type(e).__name__}: {e}")
            raise AgentFailed(f"{name}: {type(e).__name__}", run_id) from e
        usage = reply.usage
        used = {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_input_tokens or 0,
            "cache_write_tokens": usage.cache_creation_input_tokens or 0,
        }
        cost += cost_usd(price, **used)
        if web and usage.server_tool_use:
            used["web_searches"] = usage.server_tool_use.web_search_requests
            cost += Decimal(str(settings.web_search_usd)) * used["web_searches"]
        for key, value in used.items():
            counts[key] += value
        blocks += reply.content
        # A long search turn can pause. Sending it back unchanged continues it.
        if reply.stop_reason != "pause_turn" or resumes == MAX_RESUMES or cost >= reserve:
            break
        request["messages"] = [*request["messages"], {"role": "assistant", "content": reply.content}]

    if reply.stop_reason != "end_turn":
        finish("failed", error=f"stopped early: {reply.stop_reason}", tokens=counts, cost_usd=cost,
               bad_reply=True)
        raise BadReply(f"{name}: stopped early: {reply.stop_reason}", run_id, cost)
    try:
        if web:
            if not (body := _final_text(blocks)):
                raise ValueError("no text after the last search")
            output = output_model(text=body)
        else:
            output = output_model.model_validate_json(
                next(b.text for b in reversed(blocks) if b.type == "text"))
        if check:
            check(output)
    except (StopIteration, ValueError) as e:  # a pydantic ValidationError is a ValueError
        finish("failed", error=f"invalid output: {e}", tokens=counts, cost_usd=cost, bad_reply=True)
        raise BadReply(f"{name}: invalid output", run_id, cost) from e

    dropped = drop_unsupported_claims(output, evidence)
    finish("succeeded", output=output.model_dump(mode="json"), dropped_claims=dropped,
           tokens=counts, cost_usd=cost)
    return AgentResult(run_id, output, dropped, cost, _pages(blocks) if web else [])
