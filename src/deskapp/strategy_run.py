"""Runs the owner's strategy in a process of its own: a task as JSON comes in, the result goes out.

The process gets no keys and no database, and it is stopped when it takes too long. It isn't a cage, though:
the code runs with the rights of whoever started the app.
"""

import contextlib
import io
import json
import sys
from datetime import date

from .stockchart import Day
from .strategy import Code, Costs, StrategyError, practise, test

MOST_PRINTED = 4000  # characters


class Printed(io.TextIOBase):
    def __init__(self):
        self.text = ""

    def write(self, text: str) -> int:
        self.text += text[:MOST_PRINTED - len(self.text)]
        return len(text)


def work(job: dict) -> dict:
    printed = Printed()
    try:
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = Code(job["code"])
            series = {t: [Day(date.fromisoformat(d), *prices) for d, *prices in rows] for t, rows in job["series"].items()}
            when = job["since"] and date.fromisoformat(job["since"])
            result = (practise if job["kind"] == "practice" else test)(code, series, job["money"], Costs(**job["costs"]), when)
        return {"result": result | {"printed": printed.text}}
    except StrategyError as e:
        return {"error": str(e), "printed": printed.text}


def main() -> None:
    job = json.load(sys.stdin)
    try:
        import resource  # so that an endless loop ends even if the app was closed
        resource.setrlimit(resource.RLIMIT_CPU, (job["seconds"] + 10, job["seconds"] + 10))
    except (ImportError, ValueError, OSError):
        pass
    done = json.dumps(work(job))
    print("\n" + done, flush=True)


if __name__ == "__main__":
    main()
