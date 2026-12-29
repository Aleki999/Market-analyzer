"""Starts the daily research as a program of its own, so that it goes on when the app is closed."""

import os
import signal
import subprocess
import sys
import tempfile
from threading import Lock

from tradingdesk.config import ROOT

COMMAND = (sys.executable, "-m", "tradingdesk", "daily", "--now")


class Runner:
    def __init__(self, command: tuple[str, ...] = COMMAND, patience: float = 30):
        self.command, self.patience = command, patience
        self._lock, self._process, self._output = Lock(), None, None

    def working(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        with self._lock:
            if self.working():
                return
            self._output = tempfile.TemporaryFile("w+", errors="replace")
            # In a session of its own, Ctrl+C in the app's window doesn't reach it.
            self._process = subprocess.Popen(self.command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=self._output,
                                             stderr=subprocess.STDOUT, start_new_session=True)

    def stop(self) -> None:
        """Stop a run that this app started. It carries on later from the step it was at."""
        with self._lock:
            if self.working():
                self._process.send_signal(signal.SIGINT)
                try:
                    self._process.wait(self.patience)
                except subprocess.TimeoutExpired:
                    # An app started in the background of a shell passes on that Ctrl+C is ignored.
                    os.killpg(self._process.pid, signal.SIGTERM)
                    self._process.wait(self.patience)
            self._process = None

    def problem(self) -> str | None:
        """Why the last start ended badly, if it did."""
        with self._lock:
            if self._process is None or self._process.poll() in (None, 0):
                return None
            self._output.seek(0)
            lines = [line.strip() for line in self._output if line.strip()]
            return lines[-1][:300] if lines else "It stopped without a message."
