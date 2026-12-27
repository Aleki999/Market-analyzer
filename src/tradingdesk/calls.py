"""What one call to Claude returns, whichever way it is paid for, and the call that goes through the API."""

from dataclasses import dataclass, field
from decimal import Decimal

import anthropic

from .budget import cost_usd
from .config import AgentConfig, ModelPrice, WebLimits

MAX_RESUMES = 5
COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class WebPage:
    """Text that Claude read on the web: a page it opened, or passages it cited from a search."""

    url: str
    title: str
    text: str
    published: str | None = None  # the ISO date that the page gives for itself


@dataclass
class Answer:
    text: str  # JSON, or free text from an agent that searches the web
    tokens: dict[str, int]
    cost_usd: Decimal = Decimal(0)
    pages: list[WebPage] = field(default_factory=list)


class CallFailed(RuntimeError):
    """No usable answer. `cost_usd` is None if the call may have been billed by an unknown amount."""

    def __init__(self, message: str, tokens: dict[str, int] | None = None, cost_usd: Decimal | None = None):
        super().__init__(message)
        self.tokens, self.cost_usd = tokens, cost_usd


class BadAnswer(CallFailed):
    """Claude answered, but the answer was refused, cut short or empty."""


class PlanLimitReached(CallFailed):
    """The Claude plan has no allowance left for now."""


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


def call_api(client: anthropic.Anthropic, agent: AgentConfig, price: ModelPrice, *, system: str, content: str,
             schema: dict | None, web_search_usd: float, reserve: Decimal) -> Answer:
    """Ask through the API, which bills per token."""
    web = agent.web
    request = dict(
        model=agent.model, max_tokens=agent.max_tokens, thinking={"type": "adaptive"}, system=system,
        messages=[{"role": "user", "content": content}], output_config={"effort": agent.effort})
    if web:
        request["tools"] = _web_tools(web)
    else:
        request["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    counts = dict.fromkeys((*COUNTS, "web_searches") if web else COUNTS, 0)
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
            raise CallFailed(f"API error {e.status_code}: {e.message}", counts,
                             cost if e.status_code >= 400 else reserve) from e
        except Exception as e:
            raise CallFailed(f"{type(e).__name__}: {e}") from e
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
            cost += Decimal(str(web_search_usd)) * used["web_searches"]
        for key, value in used.items():
            counts[key] += value
        blocks += reply.content
        # A long search turn can pause. Sending it back unchanged continues it.
        if reply.stop_reason != "pause_turn" or resumes == MAX_RESUMES or cost >= reserve:
            break
        request["messages"] = [*request["messages"], {"role": "assistant", "content": reply.content}]

    if reply.stop_reason != "end_turn":
        raise BadAnswer(f"stopped early: {reply.stop_reason}", counts, cost)
    if web:
        text = _final_text(blocks)
    else:
        text = next((b.text for b in reversed(blocks) if b.type == "text"), "")
    if not text:
        raise BadAnswer("invalid output: no text in the answer", counts, cost)
    return Answer(text, counts, cost, _pages(blocks) if web else [])
