"""The daily run, with a stand-in for the commands and for the clock."""

import plistlib
import sys
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from tradingdesk import cli, schedule
from tradingdesk.daily import LIMIT, NEEDS_OWNER, STEPS, DailyError, daily, is_paused, run_command, set_paused
from tradingdesk.tables import DailyRun, DailyStep

MONDAY = datetime(2026, 12, 28, 11, 30, tzinfo=UTC)  # 06:30 in New York


class Day:
    """Moves its own clock, and answers each command with the next of its planned exit codes, or 0."""

    def __init__(self, sessions, settings, now=MONDAY):
        self.sessions, self.settings, self.now = sessions, settings, now
        self.plan, self.ran, self.told, self.during = {}, [], [], lambda command: None

    def command(self, command):
        self.ran.append(command[-1] if command[0] == "collect" else command[0])
        self.during(command)
        self.now += timedelta(minutes=1)
        codes = self.plan.get(self.ran[-1], [])
        code = codes.pop(0) if codes else 0
        return code, f"line\n{self.ran[-1]} says {code}\n"

    def go(self, minutes=0, **options):
        self.now += timedelta(minutes=minutes)
        self.ran.clear()
        return daily(self.sessions, self.settings, tell=self.told.append, run=self.command,
                     clock=lambda: self.now, **options)


@pytest.fixture
def day(sessions, settings):
    return Day(sessions, settings)


def steps(sessions, name):
    with sessions() as s:
        return s.scalars(select(DailyStep).where(DailyStep.step == name).order_by(DailyStep.id)).all()


def test_a_day_runs_once_in_order(day, sessions):
    result = day.go()
    assert (result.status, result.day, result.note) == ("succeeded", date(2026, 12, 28), None)
    assert day.ran == ["collect", "triage", "signals", "macro", "chain", "sec_facts", "massive_shares", "candidates",
                       "sec_annual", "map-companies", "research"]
    assert steps(sessions, "trade")[0].status == "skipped"  # off until the owner turns it on
    assert len(day.told) == 1 and "Mon Dec 28 is done" in day.told[0]
    assert day.go(minutes=60) is None and day.ran == []


@pytest.mark.parametrize("now", [
    datetime(2026, 12, 28, 11, 29, tzinfo=UTC), datetime(2026, 12, 29, 2, 0, tzinfo=UTC),  # too early, too late
    datetime(2026, 12, 27, 15, 0, tzinfo=UTC), datetime(2027, 1, 1, 15, 0, tzinfo=UTC)])   # Sunday, holiday
def test_nothing_starts_outside_the_hours(sessions, settings, now):
    day = Day(sessions, settings, now)
    assert day.go() is None and day.ran == []
    assert day.go(force=True).trigger == "owner" and len(day.ran) == 11


def test_a_computer_that_wakes_late_still_does_the_day(sessions, settings):
    assert Day(sessions, settings, MONDAY + timedelta(hours=9)).go().status == "succeeded"


def test_at_the_plan_limit_it_waits_and_goes_on_from_there(day, sessions):
    day.plan = {"chain": [LIMIT] * 5}
    for i in range(5):  # a limit is not a failure, however often it is met
        result = day.go(minutes=31)
        assert (result.status, result.note) == ("waiting", f"chain: chain says {LIMIT}")
        assert day.ran[-1] == "chain" and (i == 0 or day.ran == ["chain"])
    assert day.go(minutes=5).status == "waiting" and day.ran == []  # not yet
    assert day.go(minutes=26).status == "succeeded" and day.ran[0] == "chain"
    assert day.told[0].endswith("is done.")


def test_a_failed_step_is_tried_again_then_left_out_or_ends_the_day(day):
    day.plan = {"chain": [1, 1]}
    assert day.go().status == "waiting"
    assert day.go(minutes=11).note == "without chain"
    assert "without chain" in day.told[0]


def test_without_a_required_step_the_day_ends(day):
    day.plan = {"macro": [1, 1, 1]}
    results = [day.go(minutes=11).status for _ in range(3)]
    assert results == ["waiting", "waiting", "failed"] and "macro says 1" in day.told[0]
    assert day.go(minutes=11) is None


def test_a_failing_source_is_not_mentioned(day):
    day.plan = {"collect": [1]}
    result = day.go()
    assert (result.status, result.note) == ("succeeded", None)


def test_the_owner_is_told_once_to_sign_in(day):
    day.plan = {"triage": [NEEDS_OWNER] * 2}
    day.go()
    day.go(minutes=31)
    assert len(day.told) == 1 and "waiting for you" in day.told[0]


def test_after_a_crash_the_step_is_done_again(day, sessions):
    def crash(command):
        if command[0] == "macro":
            raise KeyboardInterrupt

    day.during = crash
    with pytest.raises(KeyboardInterrupt):
        day.go()
    assert steps(sessions, "macro")[0].status == "running"
    day.during = lambda command: None
    assert day.go(minutes=5).status == "succeeded" and day.ran[0] == "macro"


def test_a_day_that_is_not_finished_is_closed(day, sessions):
    day.plan = {"chain": [LIMIT] * 9}
    day.go()
    assert day.go(minutes=15 * 60) is None
    assert "not finished" in day.told[0] and "chain" in day.told[0]
    assert day.go(minutes=10 * 60).day == date(2026, 12, 29)


def test_a_pause_holds_the_schedule_but_not_the_owner(day, sessions):
    set_paused(sessions, True)
    assert day.go() is None
    set_paused(sessions, False)
    day.during = lambda command: set_paused(sessions, command[0] == "signals")
    result = day.go()
    assert (result.status, result.note, day.ran[-1]) == ("waiting", "paused", "signals")
    assert day.go(minutes=60) is None and day.ran == []
    day.during = lambda command: None
    assert day.go(force=True).status == "succeeded" and day.ran[0] == "macro"
    with sessions() as s:
        assert is_paused(s)


def test_two_runs_never_overlap(day):
    def second(command):
        if command[0] == "macro":
            assert daily(day.sessions, day.settings, tell=print, run=pytest.fail, clock=lambda: day.now) is None
            with pytest.raises(DailyError):
                daily(day.sessions, day.settings, tell=print, run=pytest.fail, clock=lambda: day.now, force=True)

    day.during = second
    assert day.go().status == "succeeded"


def test_trades_are_placed_only_before_the_opening(day, sessions):
    day.settings.daily.trade = True
    day.go()
    assert day.ran[-1] == "trade"
    day.now = datetime(2026, 12, 29, 14, 25, tzinfo=UTC)
    day.go()
    assert day.ran[-1] == "research" and "Too late" in steps(sessions, "trade")[-1].output


def test_every_step_is_a_real_command():
    names = {c.name or c.callback.__name__ for c in cli.app.registered_commands}
    assert {s.command[0] for s in STEPS} <= names


def test_a_command_reports_its_code_and_output():
    code, output = run_command(("collect", "no-such-source"))
    assert code == 2 and "choose from" in output


# --- the background jobs


def test_the_jobs_are_written_and_started(monkeypatch, tmp_path):
    calls = []

    def launchctl(command, **options):
        calls.append(command[1])
        return type("Done", (), {"returncode": 0, "stderr": ""})

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(schedule, "AGENTS", tmp_path / "agents")
    monkeypatch.setattr(schedule, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(schedule.subprocess, "run", launchctl)
    monkeypatch.setattr(schedule.shutil, "which", lambda name: f"/opt/{name}/bin/{name}")
    schedule.turn_on()
    assert calls == ["bootout", "bootout", "bootstrap", "bootstrap"]
    job = plistlib.loads((tmp_path / "agents/local.market-analyzer.daily.plist").read_bytes())
    assert job["ProgramArguments"] == ["/opt/uv/bin/uv", "run", "desk", "daily"]
    assert job["EnvironmentVariables"]["PATH"].startswith("/opt/uv/bin:/opt/docker/bin:/opt/claude/bin")
    schedule.turn_off()
    assert list((tmp_path / "agents").iterdir()) == []


def test_docker_is_opened_only_when_asked(monkeypatch):
    commands = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(schedule.time, "sleep", lambda s: None)
    monkeypatch.setattr(schedule, "database_answers", lambda url: "compose" in str(commands))

    def quiet(*command, seconds):
        commands.append(command)
        return command[0] == "open" or any(c[0] == "open" for c in commands)

    monkeypatch.setattr(schedule, "_quiet", quiet)
    assert not schedule.start_database("x", open_docker=False) and commands == [("docker", "info")]
    commands.clear()
    assert schedule.start_database("x", open_docker=True)


def test_the_progress_can_be_read(day, monkeypatch):
    day.plan = {"macro": [1]}
    day.go()
    monkeypatch.setattr(cli, "open_database", lambda: day.sessions)
    shown = CliRunner().invoke(cli.app, ["today"]).output
    assert "waiting, macro: macro says 1" in shown and "again after" in shown and "to do" in shown
    with day.sessions() as s:
        assert s.scalars(select(DailyRun)).one().finished_at is None
