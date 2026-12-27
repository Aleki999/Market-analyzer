"""Calls paid for by the Claude plan. A small script stands in for the Claude Code program."""

import json
import os
import subprocess
import sys
from datetime import timedelta

import httpx
import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import select
from test_foundations import BODY, answer, store
from typer.testing import CliRunner

from tradingdesk import cli
from tradingdesk.agents import AgentFailed, BadReply, BudgetExceeded, run_agent
from tradingdesk.calls import WebPage
from tradingdesk.pages import PageError, Reader, read_page
from tradingdesk.plan import PlanClaude, PlanUnavailable
from tradingdesk.records import ResearchNotes, SmokeReport
from tradingdesk.stages import research_and_write, save_pages
from tradingdesk.tables import AgentRun, Evidence

MODEL = "claude-opus-5-6"
STAND_IN = """#!{python}
import json, os, sys, time
folder = {folder!r}
given = "" if sys.argv[1] == "auth" else sys.stdin.read()
with open(folder + "/calls.jsonl", "a") as f:
    system = open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read() if given else ""
    f.write(json.dumps({{"args": sys.argv[1:], "env": dict(os.environ), "cwd": os.listdir("."),
                        "given": given, "system": system}}) + "\\n")
if sys.argv[1] == "auth":
    print(open(folder + "/auth").read())
    sys.exit()
if "--mcp-config" in sys.argv and os.path.exists(folder + "/pages"):
    config = json.load(open(sys.argv[sys.argv.index("--mcp-config") + 1]))["mcpServers"]["pages"]
    open(config["args"][config["args"].index("--saved") + 1], "w").write(open(folder + "/pages").read())
for line in open(folder + "/events"):
    print(line, end="", flush=True)
if os.path.exists(folder + "/hang"):
    time.sleep(60)
"""


def init(tools=("StructuredOutput",), key="none"):
    return {"type": "system", "subtype": "init", "apiKeySource": key, "tools": list(tools), "model": MODEL}


def said(*blocks, model=MODEL, **more):
    return {"type": "assistant", "message": {"model": model, "content": list(blocks)}, **more}


def result(output=None, text="", **changes):
    usage = {"inputTokens": 1000, "outputTokens": 200, "cacheReadInputTokens": 30, "cacheCreationInputTokens": 4}
    return {"type": "result", "subtype": "success", "is_error": False, "result": text,
            "stop_reason": "end_turn", "modelUsage": {MODEL: usage},
            **({"structured_output": output} if output is not None else {})} | changes


def limit(**info):
    return {"type": "rate_limit_event", "rate_limit_info": {"resetsAt": 1798430000, **info}}


@pytest.fixture
def program(tmp_path, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "MASSIVE_API_KEY",
                "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.setenv(key, "must-not-leak")

    class Program:
        path = tmp_path / "claude"

        def says(self, *events, pages=()):
            (tmp_path / "events").write_text("".join(json.dumps(e) + "\n" for e in events))
            if pages:
                (tmp_path / "pages").write_text("".join(json.dumps(p) + "\n" for p in pages))
            return PlanClaude(str(self.path), timeout=20, sec_user_agent="Jane Doe jane@example.com")

        def signed_in(self, method):
            (tmp_path / "auth").write_text(json.dumps({"loggedIn": method != "none", "authMethod": method}))

        def hangs(self):
            (tmp_path / "hang").touch()

        @property
        def calls(self):
            log = tmp_path / "calls.jsonl"
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    Program.path.write_text(STAND_IN.format(python=sys.executable, folder=str(tmp_path)))
    Program.path.chmod(0o755)
    return Program()


def run(sessions, settings, client, ids):
    return run_agent(sessions, settings, client, "smoke", SmokeReport, inputs={}, evidence_ids=ids, as_of=T0)


def last(sessions):
    with sessions() as s:
        return s.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(1)).one()


def test_a_plan_run_is_recorded_costs_nothing_and_ignores_the_cap(sessions, settings, program):
    settings.budget.daily_cap_usd = 0
    client = program.says(init(), said(), limit(status="allowed", isUsingOverage=False),
                          result(json.loads(answer("ordered 40 transformers", "ordered 90 transformers"))))
    outcome = run(sessions, settings, client, [store(sessions)])
    row = last(sessions)
    assert (row.status, row.billing, row.cost_usd, row.model) == ("succeeded", "plan", 0, MODEL)
    assert row.tokens == {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 30, "cache_write_tokens": 4}
    # Quotes are checked as on the API.
    assert len(outcome.output.claims) == 1 and "does not appear" in row.dropped_claims[0]["reason"]


def test_the_program_gets_only_the_prompt_and_no_keys(sessions, settings, program):
    client = program.says(init(), said(), result(json.loads(answer())))
    run(sessions, settings, client, [store(sessions)])
    call, = program.calls
    assert "must-not-leak" not in json.dumps(call["env"]) and "jane@example.com" not in json.dumps(call)
    assert call["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1" and call["cwd"] == []
    assert not os.path.exists(call["env"]["ANTHROPIC_CONFIG_DIR"])
    args = call["args"]
    assert args[args.index("--tools") + 1] == "" and args[args.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in args and args[args.index("--permission-mode") + 1] == "dontAsk"
    assert args[args.index("--model") + 1] == MODEL and args[args.index("--effort") + 1] == "low"
    assert json.loads(call["given"])["evidence"][0]["text"] == BODY
    assert call["system"].startswith("You are one part of a research system")


@pytest.mark.parametrize("events", [
    [init(key="ANTHROPIC_API_KEY")], [init(key="/login managed key")], [init(tools=["StructuredOutput", "Bash"])],
    [init(tools=[])], [init(), said(model="claude-haiku-5-5")]])
def test_it_stops_at_once_if_the_run_is_not_what_we_asked_for(sessions, settings, program, events):
    program.hangs()  # so only being stopped ends it in time
    client = program.says(*events, result(json.loads(answer())))
    with pytest.raises(AgentFailed):
        run(sessions, settings, client, [store(sessions)])
    row = last(sessions)
    assert (row.status, row.output, row.cost_usd) == ("failed", None, 0)


@pytest.mark.parametrize("events", [
    [limit(status="rejected"), said(model="<synthetic>", error="rate_limit"),
     result(text="You've hit your session limit", is_error=True, api_error_status=429)],
    [said(), limit(status="rejected", isUsingOverage=True), result(json.loads(answer()))]])
def test_the_plan_limit_stops_the_job_like_the_cap_does(sessions, settings, program, events):
    with pytest.raises(BudgetExceeded, match="resets Sun Dec 27, 22:53 New York"):
        run(sessions, settings, program.says(init(), *events), [store(sessions)])
    assert (last(sessions).status, last(sessions).cost_usd) == ("blocked", 0)


@pytest.mark.parametrize("final,error", [
    (result(subtype="error_max_structured_output_retries", is_error=True), BadReply),
    (result(stop_reason="refusal"), BadReply),
    (result(), BadReply),
    (result({"summary": "no claims field"}), BadReply),
    (result(is_error=True, api_error_status=401, text="Login expired"), AgentFailed),
    (result(is_error=True, api_error_status=500, text="Server error"), AgentFailed)])
def test_failures_are_told_apart(sessions, settings, program, final, error):
    with pytest.raises(AgentFailed) as caught:
        run(sessions, settings, program.says(init(), said(), final), [store(sessions)])
    assert type(caught.value) is error and last(sessions).bad_reply == (error is BadReply)


def test_a_run_that_never_answers_or_never_starts_is_a_failure(sessions, settings, program):
    eid = store(sessions)
    with pytest.raises(AgentFailed, match="without an answer"):
        run(sessions, settings, program.says(init()), [eid])
    program.hangs()
    client = program.says(init())
    client._timeout = 1
    with pytest.raises(AgentFailed, match="in time"):
        run(sessions, settings, client, [eid])
    with pytest.raises(AgentFailed, match="could not be started"):
        run(sessions, settings, PlanClaude("/nowhere/claude"), [eid])


@pytest.mark.parametrize("method,problem", [
    ("claude.ai", None), ("oauth_token", None), ("none", "not signed in"), ("api_key", "billed per use")])
def test_only_a_plan_sign_in_is_accepted(program, method, problem):
    program.signed_in(method)
    if problem is None:
        program.says().check()
    else:
        with pytest.raises(PlanUnavailable, match=problem):
            program.says().check()
    with pytest.raises(PlanUnavailable, match="not installed"):
        PlanClaude("/nowhere/claude").check()


def test_the_api_is_used_only_when_asked_for(monkeypatch, program):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nobody@localhost/unused_test")
    monkeypatch.setenv("CLAUDE_BILLING", "plan")
    monkeypatch.setattr(cli, "PlanClaude", lambda **_: program.says())
    program.signed_in("none")
    refused = CliRunner().invoke(cli.app, ["triage"])
    assert refused.exit_code == 2 and "not signed in" in refused.output
    program.signed_in("claude.ai")
    assert isinstance(cli.open_claude(), PlanClaude)
    monkeypatch.setenv("CLAUDE_BILLING", "api")
    assert cli.open_claude().api_key == "must-not-leak"


# --- searching the web

WEB = ["WebSearch", "mcp__pages__read_page"]
PAGE = {"url": "https://agency.example/rule", "title": "Rule", "text": "The agency said 40 transformers need a licence."}


def test_a_researcher_returns_the_exact_pages_it_was_shown(sessions, settings, program):
    search = {"type": "tool_use", "name": "WebSearch"}
    client = program.says(init([*WEB, "EndConversation"]), said(search), said(search), result(text="Notes."), pages=[PAGE, PAGE])
    outcome = run_agent(sessions, settings, client, "company_research", ResearchNotes,
                        inputs={}, evidence_ids=[store(sessions)], as_of=T0)
    assert outcome.output.text == "Notes." and outcome.pages == [WebPage(**PAGE)]
    assert last(sessions).tokens["web_searches"] == 2
    call, = program.calls
    assert call["args"][call["args"].index("--tools") + 1] == "WebSearch" and "--json-schema" not in call["args"]
    assert call["env"]["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] == "4"


def both(sessions, settings, client, **changes):
    fields = dict(researcher="company_research", writer="thesis", output_model=SmokeReport, inputs={"a": 1},
                  evidence_ids=[], now=T0, live=True, research_chars=100, write_up_chars=100,
                  check=lambda _: None)
    return research_and_write(sessions, settings, client, **fields | changes)


def test_notes_survive_a_stop_before_the_write_up(sessions, settings):
    def broke(request):
        if "tools" in request:
            return reply("Notes.")
        raise RuntimeError("stopped")

    first = FakeClaude(broke)
    with pytest.raises(AgentFailed):
        both(sessions, settings, first)
    page, = save_pages(sessions, [WebPage(**PAGE)], T0)
    with sessions.begin() as s:
        s.scalars(select(AgentRun).where(AgentRun.agent == "company_research")).one().page_ids = [page]

    second = FakeClaude(reply(answer("40 transformers need a licence", evidence_id=page)))
    written = both(sessions, settings, second)
    assert ["tools" in r for r in second.requests] == [False]
    shown = json.loads(second.requests[0]["messages"][0]["content"])
    assert shown["inputs"]["research_notes"] == "Notes." and shown["evidence"][0]["text"] == PAGE["text"]
    assert written.pages == 1 and len(written.output.claims) == 1

    def fresh(request):
        return reply("Notes." if "tools" in request else answer())

    for changes in ({}, {"inputs": {"a": 2}}):  # once written up, or for another question, it searches again
        third = FakeClaude(fresh)
        both(sessions, settings, third, **changes)
        assert ["tools" in r for r in third.requests] == [True, False]


# --- the page reader


def reader(handler, chars=20_000, resolve=lambda host, port: ["93.184.216.34"], **more):
    return lambda url: read_page(url, chars, transport=httpx.MockTransport(handler), resolve=resolve, **more)


def html(body, title="A rule"):
    return httpx.Response(200, html=f"<html><title>{title}</title><body><nav>Menu</nav>{body}</body></html>")


LONG = "The agency said on Monday that every transformer needs a licence. " * 10


def test_a_page_is_read_without_menus_and_cut_to_size():
    page = reader(lambda r: html(f"<p>{LONG}</p>"), chars=300)("https://agency.example/rule")
    assert page["title"] == "A rule" and "The agency said" in page["text"]
    assert len(page["text"]) == 300 and "Menu" not in page["text"]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://a.example/", "nonsense", "https://user:pw@a.example/"])
def test_only_plain_web_addresses_are_opened(url):
    with pytest.raises(PageError):
        reader(lambda r: pytest.fail("asked"))(url)


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.1", "10.0.0.5", "169.254.169.254", "::1", "fe80::1%en0"])
def test_nothing_on_the_home_network_is_opened_even_after_a_redirect(address):
    def resolve(host, port):
        return [address] if host == "inside.example" else ["93.184.216.34"]

    with pytest.raises(PageError, match="not public"):
        reader(lambda r: pytest.fail("asked"), resolve=resolve)("http://inside.example/")
    with pytest.raises(PageError, match="not public"):
        reader(lambda r: httpx.Response(302, headers={"location": "http://inside.example/"}),
               resolve=resolve)("https://a.example/")


def test_only_the_sec_is_told_who_asks():
    seen = {}

    def handler(request):
        seen[request.url.host] = request.headers["user-agent"]
        if request.url.host == "www.sec.gov":
            return httpx.Response(302, headers={"location": "https://notsec.gov.example/"})
        return html(LONG)

    reader(handler, sec_user_agent="Jane Doe jane@example.com")("https://www.sec.gov/x")
    assert "jane@" in seen["www.sec.gov"] and "jane@" not in seen["notsec.gov.example"]


@pytest.mark.parametrize("response", [
    httpx.Response(403), httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"}),
    httpx.Response(200, html="<p>Please turn on JavaScript</p>")])
def test_an_unreadable_page_is_an_error_not_evidence(tmp_path, response):
    tool = Reader(tmp_path / "saved", 1, reader(lambda r: response))
    message = {"id": 1, "method": "tools/call", "params": {"name": "read_page", "arguments": {"url": "https://a.example/"}}}
    assert tool.answer(message)["result"]["isError"] and not (tmp_path / "saved").exists()


def test_the_page_limit_holds_and_what_is_saved_is_what_was_shown(tmp_path):
    tool = Reader(tmp_path / "saved", 2, reader(lambda r: html(f"<p>{LONG}</p>")))
    message = {"id": 1, "method": "tools/call", "params": {"name": "read_page", "arguments": {"url": "https://a.example/"}}}
    replies = [tool.answer(message)["result"] for _ in range(3)]
    assert [r["isError"] for r in replies] == [False, False, True]
    saved = [json.loads(line) for line in (tmp_path / "saved").read_text().splitlines()]
    assert len(saved) == 2 and replies[0]["content"][0]["text"].endswith(saved[0]["text"])


def test_the_page_reader_speaks_the_protocol(tmp_path):
    sent = [{"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"}, {"id": 1, "method": "tools/list"}, {"id": 2, "method": "other"}]
    done = subprocess.run([sys.executable, "-m", "tradingdesk.pages", "--saved", str(tmp_path / "s"), "--limit", "1",
                           "--chars", "100"], input="".join(json.dumps(m) + "\n" for m in sent),
                          capture_output=True, text=True, check=True)
    hello, tools, unknown = map(json.loads, done.stdout.splitlines())
    assert hello["result"]["protocolVersion"] == "2025-06-18"
    assert tools["result"]["tools"][0]["name"] == "read_page" and unknown["error"]


@pytest.mark.parametrize("head, expected", [
    ('<meta property="article:published_time" content="2026-12-23T10:00:00-05:00">', "2026-12-23T10:00:00-05:00"),
    ('<script type="application/ld+json">{"datePublished": "2026-11-02"}</script>', "2026-11-02T00:00:00+00:00"),
    ('<meta name="date" content="last week">', None), ("", None)])
def test_a_page_keeps_the_date_it_gives_for_itself(head, expected):
    page = reader(lambda r: httpx.Response(200, html=f"<html><head>{head}</head><body><p>{LONG}</p></body></html>"))("https://a.example/")
    assert page["published"] == expected


def test_a_page_dated_in_the_future_is_undated(sessions):
    days = [T0 - timedelta(days=1), T0 + timedelta(days=1)]
    ids = save_pages(sessions, [WebPage(f"https://a.example/{d.day}", "", f"text {d}", d.isoformat()) for d in days], T0)
    with sessions() as s:
        assert [s.get_one(Evidence, i).published_at for i in ids] == [days[0], None]
