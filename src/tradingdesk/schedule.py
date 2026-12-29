"""Puts the background jobs on this computer: launchd on a Mac, cron lines elsewhere."""

import os
import plistlib
import shutil
import socket
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from .config import ROOT

EVERY = {"tick": 300, "daily": 300, "monitor": 60}  # seconds between checks. launchd never runs a job twice at once
RESEARCH = ("tick", "daily")
LABEL = "local.market-analyzer.{}"
AGENTS = Path.home() / "Library/LaunchAgents"
LOGS = Path.home() / "Library/Logs/market-analyzer"
PROTECTED = ("Desktop", "Documents", "Downloads")  # macOS keeps background jobs out of these
LARGEST_LOG = 5_000_000


class ScheduleError(RuntimeError):
    pass


def on_mac() -> bool:
    return sys.platform == "darwin"


def job(name: str, uv: str, path: str) -> dict:
    return {
        "Label": LABEL.format(name), "ProgramArguments": [uv, "run", "desk", name], "WorkingDirectory": str(ROOT),
        "StartInterval": EVERY[name], "RunAtLoad": True, "EnvironmentVariables": {"PATH": path},
        "StandardOutPath": str(LOGS / f"{name}.log"), "StandardErrorPath": str(LOGS / f"{name}.log")}


def turn_on() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise ScheduleError("uv was not found")
    if not on_mac():
        lines = [f"{when} cd {ROOT} && {uv} run desk {name}" for name, when in (
            ("tick", "*/5 * * * *"), ("daily", "*/5 * * * *"), ("monitor", "* * * * *"))]
        return "This is not a Mac. Add these lines with `crontab -e`:\n" + "\n".join(lines)
    if any(ROOT.is_relative_to(Path.home() / folder) for folder in PROTECTED):
        raise ScheduleError(f"macOS keeps background jobs out of {', '.join(PROTECTED)}. Move the project folder "
                            f"from {ROOT} to your home folder, then run this again there")
    # launchd starts jobs with almost no PATH, so the places of uv, docker and claude are written down.
    found = [str(Path(p).parent) for name in ("uv", "docker", "claude") if (p := shutil.which(name))]
    path = ":".join(dict.fromkeys([*found, str(Path.home() / ".local/bin"), str(Path.home() / ".docker/bin"),
                                   "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    AGENTS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    turn_off()
    for name in EVERY:
        file = AGENTS / f"{LABEL.format(name)}.plist"
        file.write_bytes(plistlib.dumps(job(name, uv, path)))
        for wait in (0, 1, 2, 4, 8):  # the old job may still be stopping
            time.sleep(wait)
            done = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(file)],
                                  capture_output=True, text=True)
            if done.returncode == 0:
                break
        else:
            raise ScheduleError(f"macOS did not accept the {name} job: {done.stderr.strip()}")
    return f"On. The background jobs run while you are logged in. Logs: {LOGS}"


def turn_off() -> str:
    for name in EVERY:
        label = LABEL.format(name)
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
        (AGENTS / f"{label}.plist").unlink(missing_ok=True)
    return "Off. Nothing runs by itself any more."


def is_on(names: tuple[str, ...] = RESEARCH) -> bool:
    return on_mac() and all(subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL.format(name)}"],
                                           capture_output=True).returncode == 0 for name in names)


# --- what a background job needs before it can start


def online() -> bool:
    """False just after waking, before the network is back."""
    try:
        socket.getaddrinfo("api.anthropic.com", 443)
        return True
    except OSError:
        return False


def database_answers(url: str) -> bool:
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            connection.execute(text("select 1"))
        return True
    except OperationalError:
        return False
    finally:
        engine.dispose()


def _quiet(*command: str, seconds: int) -> bool:
    try:
        return subprocess.run(command, cwd=ROOT, capture_output=True, timeout=seconds).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def start_database(url: str, open_docker: bool) -> bool:
    """Start the database if Docker runs. Open Docker first only if asked, since its owner may have quit it."""
    if database_answers(url):
        return True
    if not _quiet("docker", "info", seconds=20):
        if not (open_docker and on_mac() and _quiet("open", "-g", "-a", "Docker", seconds=20)):
            return False
        for _ in range(36):
            time.sleep(5)
            if _quiet("docker", "info", seconds=20):
                break
        else:
            return False
    return _quiet("docker", "compose", "up", "-d", "--wait", seconds=180) and database_answers(url)


def stay_awake() -> None:
    """Keep a Mac from falling asleep on its own while this process works. Closing the lid still does it."""
    if on_mac():
        try:
            subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        except OSError:
            pass


# The day the research was last found finished. It tells a job whether opening Docker is worth it.
def finished_on(day: date | None = None) -> str:
    file = LOGS / "last-finished"
    if day:
        LOGS.mkdir(parents=True, exist_ok=True)
        file.write_text(day.isoformat())
    return file.read_text() if file.exists() else ""


def trim_logs() -> None:
    for name in EVERY:
        file = LOGS / f"{name}.log"
        if file.exists() and file.stat().st_size > LARGEST_LOG:
            os.truncate(file, 0)
