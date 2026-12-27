"""Calls to Claude that are paid for by the owner's Claude plan, through the Claude Code program.

Claude Code is started once per call with nothing but our prompt: no settings, memory, plugins or
tools of its own, apart from web search for the agents that need it. It must never bill the API, so
it gets no API key, and a call is stopped if Claude Code reports that something other than the plan
would pay.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from .budget import NEW_YORK
from .calls import COUNTS, Answer, BadAnswer, CallFailed, PlanLimitReached, WebPage
from .config import AgentConfig

# Everything else in our environment, keys above all, stays out of the program.
PASSED_ON = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
             "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
             "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")
PLAN_SIGN_INS = ("claude.ai", "oauth_token")
READ_PAGE = "mcp__pages__read_page"
HARMLESS = {"EndConversation"}  # lets Claude leave an abusive chat; Claude Code adds it by itself
CHARS_PER_TOKEN = 4
SIGN_IN = "run `claude auth login` in Terminal and sign in with your Claude account"


class PlanUnavailable(RuntimeError):
    """The plan can't be used until the owner does something."""


class PlanClaude:
    def __init__(self, program: str | None = None, timeout: float = 1800, sec_user_agent: str | None = None,
                 extra_env: dict[str, str] | None = None):
        self._sec_user_agent = sec_user_agent  # for the page reader, which shows it to the SEC only
        self._program = program or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        self._timeout, self._extra_env = timeout, extra_env or {}

    def _env(self, folder: Path, **more: str) -> dict[str, str]:
        kept = {k: os.environ[k] for k in PASSED_ON if k in os.environ}
        # An empty folder in place of saved Claude Console profiles, which would bill the API.
        return kept | {"ANTHROPIC_CONFIG_DIR": str(folder / "no-profiles")} | more | self._extra_env

    def check(self) -> None:
        """Make sure Claude Code is installed and signed in with a plan. Uses none of the allowance."""
        with tempfile.TemporaryDirectory() as name:
            try:
                done = subprocess.run([self._program, "auth", "status"], cwd=name, env=self._env(Path(name)),
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                method = json.loads(done.stdout).get("authMethod")
            except FileNotFoundError as e:
                raise PlanUnavailable("Claude Code is not installed. The README says how to add it.") from e
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                raise PlanUnavailable(f"`claude auth status` did not work: {type(e).__name__}") from e
        if method == "none":
            raise PlanUnavailable(f"Claude Code is not signed in: {SIGN_IN}.")
        if method not in PLAN_SIGN_INS:
            raise PlanUnavailable(f"Claude Code is signed in with {method}, which is billed per use. To use your "
                                  f"plan, run `claude auth logout`, then {SIGN_IN}.")

    def ask(self, agent: AgentConfig, *, system: str, content: str, schema: dict | None) -> Answer:
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "empty").mkdir()
            (folder / "system.md").write_text(system, encoding="utf-8")
            (folder / "input.json").write_text(content, encoding="utf-8")
            command = [
                self._program, "-p", "--output-format", "stream-json", "--verbose",
                "--model", agent.model, "--effort", agent.effort, "--system-prompt-file", str(folder / "system.md"),
                "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
                "--no-session-persistence", "--permission-mode", "dontAsk"]
            env = {
                "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(agent.max_tokens),
                "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",  # or "@/some/file" in an article would add that file
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",  # the model we log must be the one that answers
                "DISABLE_AUTO_COMPACT": "1",
                "ENABLE_TOOL_SEARCH": "false",
                "ENABLE_CLAUDEAI_MCP_SERVERS": "false",  # the account's connectors, such as mail
                "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
                "MAX_STRUCTURED_OUTPUT_RETRIES": "3"}
            if web := agent.web:
                server = {"command": sys.executable, "args": [
                    "-m", "tradingdesk.pages", "--saved", str(folder / "pages.jsonl"),
                    "--limit", str(web.pages), "--chars", str(web.page_tokens * CHARS_PER_TOKEN)],
                    "env": {"SEC_USER_AGENT": self._sec_user_agent or ""}}
                (folder / "mcp.json").write_text(json.dumps({"mcpServers": {"pages": server}}))
                env["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] = str(web.searches)
                command += ["--tools", "WebSearch", "--allowedTools", f"WebSearch,{READ_PAGE}",
                            "--mcp-config", str(folder / "mcp.json")]
                tools = {"WebSearch", READ_PAGE}
            else:
                command += ["--tools", "", "--json-schema", json.dumps(schema)]
                tools = {"StructuredOutput"}
            run = _Run(agent, tools)
            run.read(command, folder, self._env(folder, **env), self._timeout)
            text = run.answer()
            pages: dict[str, WebPage] = {}
            if web and (folder / "pages.jsonl").exists():
                for line in (folder / "pages.jsonl").read_text(encoding="utf-8").splitlines():
                    page = WebPage(**json.loads(line))
                    pages[page.url] = page
        return Answer(text, run.tokens(), pages=list(pages.values()))


class _Run:
    """One run of the program: its messages, checked as they arrive."""

    def __init__(self, agent: AgentConfig, tools: set[str]):
        self.agent, self.tools = agent, tools
        self.result: dict | None = None
        self.started = self.timed_out = False
        self.searches, self.error, self.resets_at, self.stderr = 0, "", None, ""

    def read(self, command: list[str], folder: Path, env: dict[str, str], timeout: float) -> None:
        with (folder / "input.json").open("rb") as given, (folder / "stderr").open("wb+") as problems:
            try:
                process = subprocess.Popen(command, cwd=folder / "empty", env=env, stdin=given,
                                           stdout=subprocess.PIPE, stderr=problems, start_new_session=True)
            except OSError as e:
                raise CallFailed(f"Claude Code could not be started: {type(e).__name__}", {}) from e

            def stop() -> None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)  # with the page reader it started
                except (ProcessLookupError, PermissionError):  # macOS says the second for a finished group
                    pass

            def out_of_time() -> None:
                self.timed_out = True
                stop()

            timer = threading.Timer(timeout, out_of_time)
            timer.start()
            try:
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue  # a notice for people
                    if isinstance(event, dict):
                        self._see(event)
            finally:
                timer.cancel()
                stop()
                process.stdout.close()
                process.wait()
            problems.seek(0)
            self.stderr = problems.read(2000).decode(errors="replace").strip()

    def _see(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            if (key := event.get("apiKeySource")) != "none":
                raise CallFailed(f"stopped before asking: Claude Code would bill an API key ({key})", {})
            if extra := set(event.get("tools", ())) - self.tools - HARMLESS:
                raise CallFailed(f"stopped before asking: unexpected tools {sorted(extra)}", {})
            missing = self.tools - set(event.get("tools", ()))
            if missing:
                raise CallFailed(f"stopped before asking: missing tools {sorted(missing)}", {})
            self.started = True
        elif kind == "assistant":
            message = event.get("message") or {}
            self.error = event.get("error") or ""
            model = message.get("model", "")
            if not self.error and not model.startswith(self.agent.model):
                raise CallFailed(f"answered by {model} instead of {self.agent.model}", {})
            self.searches += sum(b.get("type") == "tool_use" and b.get("name") == "WebSearch"
                                 for b in message.get("content") or ())
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            self.resets_at = info.get("resetsAt") or self.resets_at
            if info.get("isUsingOverage"):
                raise PlanLimitReached("your Claude plan's limit is used up, and carrying on would be billed as "
                                       f"usage credits{self._resets()}", {})
        elif kind == "result":
            self.result = event

    def _resets(self) -> str:
        if not self.resets_at:
            return ""
        return f". It resets {datetime.fromtimestamp(self.resets_at, NEW_YORK):%a %b %d, %H:%M} New York time"

    def tokens(self) -> dict[str, int]:
        """All models together, because a search is read by a helper that also uses the plan."""
        names = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
        used = ((self.result or {}).get("modelUsage") or {}).values()
        counts = {ours: sum(u.get(theirs) or 0 for u in used) for ours, theirs in zip(COUNTS, names)}
        return counts | ({"web_searches": self.searches} if self.agent.web else {})

    def answer(self) -> str:
        result, tokens = self.result, self.tokens()
        if result is None:
            why = "no answer in time" if self.timed_out else f"Claude Code stopped without an answer: {self.stderr}"
            raise CallFailed(why, tokens)
        status, said = result.get("api_error_status"), str(result.get("result") or "")[:300]
        if status == 429 or self.error in ("rate_limit", "billing_error"):
            raise PlanLimitReached(f"your Claude plan's limit is reached{self._resets()} ({said})", tokens)
        if status in (401, 403) or self.error in ("authentication_failed", "oauth_org_not_allowed"):
            raise CallFailed(f"Claude Code's sign-in did not work: {SIGN_IN} ({said})", tokens)
        if result.get("subtype") == "error_max_structured_output_retries" or self.error == "max_output_tokens" \
                or result.get("stop_reason") in ("refusal", "max_tokens"):
            raise BadAnswer(f"stopped early: {self.error or result.get('stop_reason') or result['subtype']}", tokens)
        if result.get("is_error") or result.get("subtype") != "success":
            raise CallFailed(f"Claude Code error: {said or result.get('errors') or result.get('subtype')}", tokens)
        if not self.started:
            raise CallFailed("Claude Code did not say how the call was paid for", tokens)
        if self.agent.web:
            text = str(result.get("result") or "").strip()
        else:
            text = json.dumps(result["structured_output"]) if result.get("structured_output") is not None else ""
        if not text:
            raise BadAnswer("invalid output: no usable answer", tokens)
        return text
