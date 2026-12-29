"""Starts strategy tests in the background, one at a time, and stores what they find."""

import json
import logging
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from datetime import UTC, date, datetime

from sqlalchemy.orm import Session, sessionmaker

from tradingdesk.config import Settings
from tradingdesk.tables import StrategyPractice, StrategyRun

from . import queries as q
from .stockchart import Day
from .strategy import StrategyError

log = logging.getLogger("deskapp")
LONGEST_CODE, MOST_TICKERS = 12_000, 10
LONGEST_GAP = 7  # calendar days between two trading days, more than any holiday takes
SECONDS = 180

EXAMPLES = {
    "trend": ("Follow the trend", "Own it while its recent average price is above its longer one.", '''# The first number of each setting is used. The others are tried too, to see how much it matters.
settings = {"short": [20, 10, 30], "long": [50, 80, 100]}


def decide(day, s):
    if day.average(s.short) > day.average(s.long):
        return 1  # hold as much as the money buys
    return 0  # hold nothing
'''),
    "dip": ("Buy the dip", "Buy after a fast fall, and sell once it has recovered.", '''settings = {"low": [30, 25, 35], "high": [55, 50, 60]}


def decide(day, s):
    if day.momentum(14) < s.low:
        return 1
    if day.momentum(14) > s.high:
        return 0
    return None  # keep what it holds
'''),
    "breakout": ("Buy new highs", "Buy when it closes above its earlier high, and sell when it falls too far.", '''settings = {"high": [40, 20, 60], "low": [20, 10, 30], "stop": [0.08, 0.05, 0.12]}


def decide(day, s):
    if day.held and (day.gain < -s.stop or day.close < day.lowest(s.low)):
        return 0
    if day.close > day.highest(s.high):
        return 1
    return None  # keep what it holds
'''),
    "calm": ("Hold less when it is rough", "Always own some, but less while the price swings a lot.", '''# "calm" is the size of a day's move that you are comfortable with.
settings = {"calm": [0.01, 0.0075, 0.0125], "days": [20, 40]}


def decide(day, s):
    part = min(1, s.calm / day.swing(s.days))
    if abs(part - day.held) < 0.2:
        return None  # too small a change to pay for a trade
    return part
''')}


def prepare(found: dict[str, Sequence[Day]], since: date | None) -> tuple[dict[str, list[Day]], list[str]]:
    """The days that all companies share, and remarks for the owner. Raises when prices are missing."""
    notes, series = [], {}
    for ticker, days in found.items():
        if len(days) < 2:
            raise StrategyError(f"There are no stored prices of {ticker}.")
        gap = max((i for i, (a, b) in enumerate(zip(days, days[1:]), 1) if (b.day - a.day).days > LONGEST_GAP), default=0)
        if gap:
            if since and since <= days[gap - 1].day:
                raise StrategyError(f"Prices of {ticker} are missing between {q.day_text(days[gap - 1].day)} and {q.day_text(days[gap].day)}. "
                                    "Load them, or test a later time.")
            notes.append(f"Prices of {ticker} before {q.day_text(days[gap].day)} weren't used, because some after them are missing.")
        series[ticker] = days = list(days[gap:])
        for a, b in zip(days, days[1:]):
            if not .25 < b.open / a.close < 4:
                notes.append(f"{ticker} opened at {b.open / a.close:.2g} times its last price on {q.day_text(b.day)}. "
                             "If that was a stock split nobody recorded, this result is wrong.")
    first, last = max(d[0].day for d in series.values()), min(d[-1].day for d in series.values())
    newest = max(d[-1].day for d in series.values())
    for ticker, days in series.items():
        if len(series) > 1 and (newest - days[-1].day).days > LONGEST_GAP:
            raise StrategyError(f"Prices of {ticker} end on {q.day_text(days[-1].day)}, but others go on. Test it by itself.")
    inside = {t: {d.day for d in days if first <= d.day <= last} for t, days in series.items()}
    every, shared = set().union(*inside.values()), set.intersection(*inside.values())
    if len(every) - len(shared) > 5:
        fewest = min(inside, key=lambda t: len(inside[t]))
        raise StrategyError(f"Prices of {fewest} are missing on {len(every - inside[fewest])} days on which others have one.")
    return {t: [d for d in days if d.day in shared] for t, days in series.items()}, notes


class Lab:
    def __init__(self, sessions: sessionmaker[Session], settings: Settings, seconds: int = SECONDS):
        self.sessions, self.settings, self.seconds = sessions, settings, seconds
        self._lock, self.current, self.thread = threading.Lock(), None, None

    def start(self, run: StrategyRun) -> int | None:
        """Store the run and begin it. None if another is still working."""
        with self._lock:
            if self.current is not None:
                return None
            with self.sessions.begin() as s:
                s.add(run)
                s.flush()
                self.current = run_id = run.id
        self.thread = threading.Thread(target=self._work, args=(run_id,), daemon=True)
        self.thread.start()
        return run_id

    def _work(self, run_id: int) -> None:
        done = {"status": "failed", "error": "Something went wrong. The app's window in Terminal shows the details."}
        try:
            with self.sessions() as s:
                job, notes = task(s, self.settings, s.get_one(StrategyRun, run_id), datetime.now(UTC), self.seconds)
            answer = run_apart(job, self.seconds)
            if "result" in answer:
                done = {"status": "done", "error": None, "result": answer["result"] | {"notes": notes}}
            else:
                done = {"status": "failed", "error": answer["error"], "result": {"printed": answer.get("printed", "")}}
        except StrategyError as e:
            done["error"] = str(e)
        except Exception:
            log.exception("strategy run %s", run_id)
        finally:
            try:
                with self.sessions.begin() as s:
                    if row := s.get(StrategyRun, run_id):
                        row.finished_at = datetime.now(UTC)
                        for name, value in done.items():
                            setattr(row, name, value)
            finally:
                self.current = None


def task(s: Session, settings: Settings, run: StrategyRun, now: datetime, seconds: int = SECONDS) -> tuple[dict, list[str]]:
    """What the strategy's own process is told."""
    practice = s.get_one(StrategyPractice, run.practice_id) if run.practice_id else None
    found = {t: q.price_days(s, t, now) for t in run.tickers}
    if practice and practice.ended_on:
        found = {t: [d for d in days if d.day <= practice.ended_on] for t, days in found.items()}
    series, notes = prepare(found, practice.begins if practice else run.since)
    rules, since = settings.trading, practice.begins if practice else run.since
    return {"kind": "practice" if practice else "test", "code": run.code, "money": run.money, "since": since and since.isoformat(),
            "seconds": seconds, "costs": {"slippage": rules.slippage_pct / 100, "per_share": rules.commission_per_share_usd,
                                          "least": rules.commission_min_usd},
            "series": {t: [[d.day.isoformat(), d.open, d.high, d.low, d.close, d.volume] for d in days] for t, days in series.items()}}, notes


def run_apart(job: dict, seconds: int) -> dict:
    """Run the owner's code in a new process without the app's keys, database address or working folder."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            done = subprocess.run([sys.executable, "-I", "-m", "deskapp.strategy_run"], input=json.dumps(job), text=True, capture_output=True,
                                  timeout=seconds, cwd=folder, env={"LANG": "C.UTF-8"})
        except subprocess.TimeoutExpired:
            raise StrategyError(f"It took longer than {seconds} seconds and was stopped. Look for an endless loop, or try fewer settings or companies.") from None
    try:
        answer = json.loads(done.stdout.rsplit("\n", 2)[-2])
        if "result" in answer or "error" in answer:
            return answer
    except (ValueError, IndexError, TypeError):
        pass
    log.error("a strategy's process ended with %s: %s", done.returncode, done.stderr[-2000:])
    raise StrategyError("The code ended the test before it was finished.")
