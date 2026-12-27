"""Alerts to the owner's Telegram chat, or to the terminal and as a Mac notification if that isn't set up."""

import subprocess
import sys

import typer
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .config import Env
from .http import Http, SourceError
from .tables import CollectorState


def send_alert(env: Env, message: str, http: Http | None = None) -> None:
    if not (env.telegram_bot_token and env.telegram_chat_id):
        typer.echo(message, err=True)
        if sys.platform == "darwin":  # given as an argument, so nothing in the message is run as script
            subprocess.run(["osascript", "-e", "on run argv", "-e",
                            'display notification (item 1 of argv) with title "Market analyzer"', "-e", "end run",
                            message], capture_output=True)
        return
    # Telegram puts the token in the path, so its own error text must not get out.
    url = f"https://api.telegram.org/bot{env.telegram_bot_token.get_secret_value()}/sendMessage"
    try:
        (http or Http()).json(url, method="POST", json={"chat_id": env.telegram_chat_id, "text": message})
    except SourceError:
        raise SourceError("Telegram did not accept the alert; check the bot token and chat id") from None


def alert_on_changes(sessions: sessionmaker[Session], env: Env, report: list, http: Http | None = None) -> None:
    """Send one message when a source breaks and one when it recovers, not one per check. A source that
    failed once is not broken: it is when it has delivered nothing for twice its usual pace."""
    broken = {r.name: r.detail for r in report if r.overdue}
    with sessions.begin() as session:
        before = session.scalar(select(CollectorState.state).where(
            CollectorState.collector == "_alerts").with_for_update()) or {}
        lines = [f"{name}: {detail}" for name, detail in broken.items() if name not in before]
        lines += [f"{name}: working again" for name in before if name not in broken]
        if lines:
            # Sent before the state is saved, so a failed alert is tried again next time.
            send_alert(env, "Data collectors\n" + "\n".join(lines), http)
        session.execute(insert(CollectorState).values(collector="_alerts", state=broken)
                        .on_conflict_do_update(index_elements=["collector"], set_={"state": broken}))
