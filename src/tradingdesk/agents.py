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

from .budget import lock_budget, spent_today_usd, worst_case_usd, worst_case_web_usd
from .calls import BadAnswer, CallFailed, PlanLimitReached, WebPage, call_api
from .config import ROOT, Settings
from .evidence import drop_unsupported_claims, load_evidence
from .plan import PlanClaude
from .tables import AgentRun

Client = anthropic.Anthropic | PlanClaude


class AgentError(RuntimeError):
    def __init__(self, message: str, run_id: int):
        super().__init__(message)
        self.run_id = run_id


class BudgetExceeded(AgentError):
    """No money or plan allowance is left for this call. The work can wait for a later run."""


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
    pages: list[WebPage] = field(default_factory=list)


def load_prompt(name: str, prompts_dir: Path) -> tuple[str, str]:
    prompt = "\n\n".join((prompts_dir / f).read_text().strip() for f in ("_shared.md", f"{name}.md"))
    return prompt, hashlib.sha256(prompt.encode()).hexdigest()[:12]


def run_agent[T: BaseModel](
    sessions: sessionmaker[Session],
    settings: Settings,
    client: Client,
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

    `client` decides who pays: the API, up to the daily cap, or the owner's Claude plan.

    Raises BudgetExceeded if the call could pass the daily cap or the plan's limit is reached, and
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
    on_plan = isinstance(client, PlanClaude)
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

        reserve, error = Decimal(0), None
        if not on_plan:
            lock_budget(session)
            prompt = system + json.dumps(schema) + content
            reserve = (worst_case_web_usd(price, prompt, agent.max_tokens, web, settings.web_search_usd)
                       if web else worst_case_usd(price, prompt, agent.max_tokens))
            spent = spent_today_usd(session)
            cap = Decimal(str(settings.budget.daily_cap_usd))
            if spent + reserve > cap:
                error = f"daily cap ${cap}: ${spent} used, this call could cost up to ${reserve}"
        run = AgentRun(
            agent=name, prompt_version=version, model=agent.model, as_of=as_of, inputs=inputs,
            input_evidence_ids=[e.id for e in evidence],
            billing="plan" if on_plan else "api", error=error,
            status="blocked" if error else "running", cost_usd=0 if error else reserve,
            finished_at=datetime.now(UTC) if error else None)
        session.add(run)
        session.flush()
        run_id = run.id
    if error:
        raise BudgetExceeded(error, run_id)

    def finish(status: str, **fields) -> None:
        with sessions.begin() as session:
            row = session.get_one(AgentRun, run_id)
            row.status, row.finished_at = status, datetime.now(UTC)
            for key, value in fields.items():
                setattr(row, key, value)

    try:
        if on_plan:
            answer = client.ask(agent, system=system, content=content, schema=schema)
        else:
            answer = call_api(client, agent, price, system=system, content=content, schema=schema,
                              web_search_usd=settings.web_search_usd, reserve=reserve)
    except CallFailed as e:
        # Without a known cost the call may have been billed, so the reserved amount stays counted.
        cost = Decimal(0) if on_plan else reserve if e.cost_usd is None else e.cost_usd
        limit, bad = isinstance(e, PlanLimitReached), isinstance(e, BadAnswer)
        finish("blocked" if limit else "failed", error=str(e), tokens=e.tokens, cost_usd=cost, bad_reply=bad)
        if limit:
            raise BudgetExceeded(str(e), run_id) from e
        if bad:
            raise BadReply(f"{name}: {e}", run_id, cost) from e
        raise AgentFailed(f"{name}: {e}", run_id) from e
    except Exception as e:
        finish("failed", error=f"{type(e).__name__}: {e}")
        raise AgentFailed(f"{name}: {type(e).__name__}", run_id) from e
    counts, cost = answer.tokens, answer.cost_usd
    try:
        output = output_model(text=answer.text) if web else output_model.model_validate_json(answer.text)
        if check:
            check(output)
    except ValueError as e:  # a pydantic ValidationError is a ValueError
        finish("failed", error=f"invalid output: {e}", tokens=counts, cost_usd=cost, bad_reply=True)
        raise BadReply(f"{name}: invalid output", run_id, cost) from e

    dropped = drop_unsupported_claims(output, evidence)
    finish("succeeded", output=output.model_dump(mode="json"), dropped_claims=dropped,
           tokens=counts, cost_usd=cost)
    return AgentResult(run_id, output, dropped, cost, answer.pages)
