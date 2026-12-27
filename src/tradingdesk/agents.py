"""The one path through which any agent calls Claude."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from .budget import cost_usd, lock_budget, spent_today_usd, worst_case_usd
from .config import ROOT, Settings
from .evidence import drop_unsupported_claims, load_evidence
from .tables import AgentRun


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


def load_prompt(name: str, prompts_dir: Path) -> tuple[str, str]:
    prompt = "\n\n".join((prompts_dir / f).read_text().strip() for f in ("_shared.md", f"{name}.md"))
    return prompt, hashlib.sha256(prompt.encode()).hexdigest()[:12]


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
    check: Callable[[T], None] | None = None,
) -> AgentResult[T]:
    """Run one agent, record it, and return output whose every claim was found in the evidence.

    Raises BudgetExceeded without calling Claude if the call could pass the daily cap, and
    AgentFailed if the call fails, as BadReply if the reply is refused, cut short or invalid. `check`
    can raise ValueError to reject a reply. Partial output is never returned. `text_chars` cuts long
    items short.
    """
    as_of = as_of or datetime.now(UTC)
    if as_of.tzinfo is None:
        raise ValueError("as_of needs a timezone")
    agent = settings.agents[name]
    price = settings.prices[agent.model]
    system, version = load_prompt(name, prompts_dir)
    schema = anthropic.transform_schema(output_model)

    with sessions.begin() as session:
        evidence = load_evidence(session, evidence_ids, as_of)
        session.expunge_all()
        content = json.dumps({
            "current_time": as_of.isoformat(),
            "inputs": inputs,
            "evidence": [{
                "id": e.id, "source": e.source, "kind": e.kind, "author": e.author,
                "published_at": e.published_at.isoformat() if e.published_at else None,
                "title": e.title, "text": e.text[:text_chars],
            } for e in evidence],
        }, ensure_ascii=False)

        lock_budget(session)
        reserve = worst_case_usd(price, system + json.dumps(schema) + content, agent.max_tokens)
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

    try:
        reply = client.messages.create(
            model=agent.model,
            max_tokens=agent.max_tokens,
            thinking={"type": "adaptive"},
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": agent.effort,
                           "format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.APIStatusError as e:
        finish("failed", error=f"API error {e.status_code}: {e.message}", cost_usd=0)
        raise AgentFailed(f"{name}: API error {e.status_code}", run_id) from e
    except Exception as e:
        # The call may have been billed, so the reserved amount stays counted.
        finish("failed", error=f"{type(e).__name__}: {e}")
        raise AgentFailed(f"{name}: {type(e).__name__}", run_id) from e

    usage = reply.usage
    counts = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_input_tokens or 0,
        "cache_write_tokens": usage.cache_creation_input_tokens or 0,
    }
    cost = cost_usd(price, **counts)

    if reply.stop_reason != "end_turn":
        finish("failed", error=f"stopped early: {reply.stop_reason}", tokens=counts, cost_usd=cost,
               bad_reply=True)
        raise BadReply(f"{name}: stopped early: {reply.stop_reason}", run_id, cost)
    try:
        body = next(b.text for b in reversed(reply.content) if b.type == "text")
        output = output_model.model_validate_json(body)
        if check:
            check(output)
    except (StopIteration, ValueError) as e:  # a pydantic ValidationError is a ValueError
        finish("failed", error=f"invalid output: {e}", tokens=counts, cost_usd=cost, bad_reply=True)
        raise BadReply(f"{name}: invalid output", run_id, cost) from e

    dropped = drop_unsupported_claims(output, evidence)
    finish("succeeded", output=output.model_dump(mode="json"), dropped_claims=dropped,
           tokens=counts, cost_usd=cost)
    return AgentResult(run_id, output, dropped, cost)
