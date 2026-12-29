"""Tests a trading strategy that the owner wrote in Python. No database, network or AI here.

The strategy decides after each day's close, and the trade happens at the next day's opening. It only gets `Today`,
which reaches no further than the day being decided. Each company has an equal pot of money that is never mixed with others.
"""

import itertools
import math
import random
import statistics
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace

from . import stockchart
from .stockchart import Day

FILE = "<strategy>"  # the name of the owner's code in error messages
MOST_CHOICES = 200  # combinations of settings
LEAST_DAYS = 40  # in a test
BLOCKS, LEAST_FOR_BLOCKS = 4, 120
MANY_TRADES = 30  # fewer say little
SAMPLES, YEAR, STRETCH = 1000, 252, 10


class StrategyError(Exception):
    """Something the owner has to change, in plain words."""


class NotYet(Exception):
    """The strategy asked for more days than have passed. It keeps what it holds on such a day."""

    def __init__(self, days: int):
        self.days = days


@dataclass(frozen=True)
class Costs:
    slippage: float  # how much worse than the opening price a trade is, as a fraction
    per_share: float
    least: float  # per trade

    def fee(self, shares: float) -> float:
        return max(self.least, shares * self.per_share)


@dataclass
class Trade:
    bought: date
    sold: date | None = None
    paid: float = 0.0
    got: float = 0.0  # for a trade still open, what it is worth


@dataclass
class Result:
    """One company's pot over the days from `begin`."""

    equity: list[float] = field(default_factory=list)  # after each close
    share: list[float] = field(default_factory=list)  # of the pot, in the stock after each opening
    trades: list[Trade] = field(default_factory=list)
    costs: float = 0.0
    shares: float = 0.0
    wants: float = 0.0  # the share of the pot to hold from the next opening
    holds: float = 0.0  # the share it was last told to hold
    need: int = 0  # the most days of prices the strategy asked for


class Prices:
    """One company's days, with each indicator worked out once. Every value uses only its own day and earlier ones."""

    def __init__(self, days: Sequence[Day]):
        self.days, self.closes, self._kept = days, [d.close for d in days], {}

    def kept(self, name: str, days: int) -> list:
        if (name, days) not in self._kept:
            make = {"average": stockchart.average, "smooth": stockchart.smooth, "bands": stockchart.bands,
                    "momentum": stockchart.momentum, "trend": lambda v, _: list(zip(*stockchart.trend(v)))}[name]
            self._kept[name, days] = make(self.closes, days)
        return self._kept[name, days]


class Today:
    """What a strategy knows after the close of one day."""

    def __init__(self, prices: Prices, at: int, result: Result, gain: float | None, days_held: int):
        self._prices, self._at, self._result = prices, at, result
        self.held, self.gain, self.days_held = result.holds, gain, days_held
        d = prices.days[at]
        self.date, self.open, self.high, self.low, self.close, self.volume = d.day, d.open, d.high, d.low, d.close, d.volume

    def _enough(self, days: int, more: int = 0) -> int:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 1000:
            raise StrategyError(f"A number of days has to be a whole number from 1 to 1000, not {days!r}.")
        self._result.need = max(self._result.need, days + more)
        if self._at + 1 < days + more:
            raise NotYet(days + more)
        return days

    def closes(self, days: int) -> list[float]:
        """The last closing prices, today's last."""
        self._enough(days)
        return self._prices.closes[self._at + 1 - days:self._at + 1]

    def average(self, days: int) -> float:
        self._enough(days)
        return self._prices.kept("average", days)[self._at]

    def smooth(self, days: int) -> float:
        """An average that weighs recent days more."""
        self._enough(days)
        return self._prices.kept("smooth", days)[self._at]

    def momentum(self, days: int = 14) -> float:
        """The relative strength index, from 0 to 100."""
        self._enough(days, 1)
        return self._prices.kept("momentum", days)[self._at]

    def trend(self) -> tuple[float, float]:
        """MACD and its signal line."""
        self._enough(34)
        return self._prices.kept("trend", 34)[self._at]

    def bands(self, days: int = 20) -> tuple[float, float]:
        """Two standard deviations below and above the average."""
        self._enough(days)
        return self._prices.kept("bands", days)[self._at]

    def highest(self, days: int) -> float:
        """The highest close of the days before today."""
        self._enough(days, 1)
        return max(self._prices.closes[self._at - days:self._at])

    def lowest(self, days: int) -> float:
        self._enough(days, 1)
        return min(self._prices.closes[self._at - days:self._at])

    def change(self, days: int) -> float:
        """How much the price moved, so .05 is a rise of 5%."""
        self._enough(days, 1)
        return self.close / self._prices.closes[self._at - days] - 1

    def swing(self, days: int = 20) -> float:
        """The usual size of a day's move, as a fraction."""
        if self._enough(days, 1) < 2:
            raise StrategyError("swing needs at least 2 days.")
        c = self._prices.closes[self._at - days:self._at + 1]
        return statistics.stdev(b / a - 1 for a, b in zip(c, c[1:]))


# --- the owner's code


def where(error: BaseException) -> str:
    """The line of the owner's code in which an error arose."""
    if isinstance(error, SyntaxError) and error.filename == FILE:
        return f"Line {error.lineno}: "
    lines = [f.lineno for f in traceback.extract_tb(error.__traceback__) if f.filename == FILE]
    return f"Line {lines[-1]}: " if lines else ""


class Code:
    def __init__(self, text: str):
        self._code = self._run(lambda: compile(text, FILE, "exec"))
        listed = self.fresh().get("settings", {})
        if not isinstance(listed, dict) or not all(isinstance(k, str) and k.isidentifier() for k in listed):
            raise StrategyError('`settings` has to look like {"short": [20, 10, 50]}.')
        self.settings = {k: list(v) if isinstance(v, (list, tuple, range)) else [v] for k, v in listed.items()}
        for name, values in self.settings.items():
            if not values or not all(isinstance(v, (int, float, str)) and v == v for v in values):
                raise StrategyError(f"The setting “{name}” needs one or more numbers or words.")
            self.settings[name] = list(dict.fromkeys(values))
        self.count = math.prod(len(v) for v in self.settings.values())

    @staticmethod
    def _run(do: Callable):
        try:
            return do()
        except StrategyError as e:
            raise StrategyError(where(e) + str(e)) from e
        except NotYet:
            raise
        except MemoryError:
            raise StrategyError("The strategy used too much memory.") from None
        except (Exception, SystemExit) as e:
            text = e.msg if isinstance(e, SyntaxError) else f"{type(e).__name__}: {e}"
            raise StrategyError(where(e) + text[:300]) from e

    def fresh(self) -> dict:
        """The code run from its start, so that nothing it remembers passes from one test to the next."""
        random.seed(1)
        space = {"__name__": "strategy"}
        self._run(lambda: exec(self._code, space))
        if not callable(space.get("decide")):
            raise StrategyError("The code needs a function `decide(day, s)`.")
        return space

    def choices(self) -> list[dict]:
        """Every combination. The first is made of each setting's first value."""
        if self.count > MOST_CHOICES:
            raise StrategyError(f"The settings make {self.count:,} combinations. Keep them to {MOST_CHOICES}.")
        return [dict(zip(self.settings, values)) for values in itertools.product(*self.settings.values())]

    def decider(self, choice: Mapping) -> Callable[[Today], float | None]:
        decide, chosen = self.fresh()["decide"], SimpleNamespace(**choice)

        def ask(day: Today) -> float | None:
            try:
                wanted = self._run(lambda: decide(day, chosen))
            except NotYet:
                return None
            if wanted is None:
                return None
            if not isinstance(wanted, (int, float)) or not 0 <= wanted <= 1:
                raise StrategyError(f"`decide` has to return a number from 0 (hold nothing) to 1 (hold as much as the pot buys), not {wanted!r:.60}.")
            return float(wanted)
        return ask


def hold(day: Today) -> float:
    """What every strategy is compared with."""
    return 1.0


# --- one pot


def simulate(decide: Callable[[Today], float | None], prices: Prices, begin: int, money: float, costs: Costs,
             end: int | None = None) -> Result:
    """Trade the days from `begin` up to `end`. The close before `begin` gives the first decision, if there is one."""
    r, cash, days = Result(), money, prices.days
    entered = begin

    def ask(at: int) -> None:
        open_trade = r.trades[-1] if r.shares else None
        gain = (r.shares * days[at].close + open_trade.got) / open_trade.paid - 1 if open_trade else None
        wanted = decide(Today(prices, at, r, gain, at - entered + 1 if open_trade else 0))
        if wanted is not None:
            r.wants = wanted

    if begin:
        ask(begin - 1)
    for i in range(begin, len(days) if end is None else end):
        opening = days[i].open
        if r.wants != r.holds:
            r.holds = r.wants
            change = r.wants * (cash + r.shares * opening) / opening - r.shares if r.wants else -r.shares
            if change > 0:
                price = opening * (1 + costs.slippage)
                bought = min(change, (cash - costs.least) / price, cash / (price + costs.per_share))
                if bought > 0:
                    if not r.shares:
                        r.trades.append(Trade(days[i].day))
                        entered = i
                    cost = bought * price + costs.fee(bought)
                    r.costs += cost - bought * opening
                    r.trades[-1].paid += cost
                    cash, r.shares = max(0.0, cash - cost), r.shares + bought
            elif change < 0:
                got = -change * opening * (1 - costs.slippage) - costs.fee(-change)
                r.costs += -change * opening - got
                r.trades[-1].got += got
                cash, r.shares = cash + got, r.shares + change if r.wants else 0.0
                if not r.shares:
                    r.trades[-1].sold = days[i].day
        worth = cash + r.shares * opening
        r.share.append(r.shares * opening / worth if worth > 0 else 0.0)
        r.equity.append(cash + r.shares * days[i].close)
        ask(i)
    if r.shares:
        r.trades[-1].got += r.shares * days[(len(days) if end is None else end) - 1].close
    return r


def together(results: Sequence[Result]) -> list[float]:
    return [sum(day) for day in zip(*(r.equity for r in results))]


def run_all(make: Callable[[], Callable], market: Sequence[Prices], begin: int, money: float, costs: Costs,
            end: int | None = None) -> list[Result]:
    return [simulate(make(), p, begin, money / len(market), costs, end) for p in market]


# --- measures


def worst_fall(values: Sequence[float]) -> float:
    """The deepest fall from an earlier high, as a negative fraction."""
    high, worst = values[0], 0.0
    for v in values:
        high = max(high, v)
        worst = min(worst, v / high - 1)
    return worst


def measures(equity: Sequence[float], money: float) -> dict:
    line = [money, *equity]
    moves = [b / a - 1 if a > 0 else 0.0 for a, b in zip(line, line[1:])]
    swing = statistics.stdev(moves) if len(moves) > 1 else 0.0
    return {"growth": line[-1] / money - 1, "worst": worst_fall(line), "swing": swing * math.sqrt(YEAR),
            "reward": statistics.fmean(moves) / swing * math.sqrt(YEAR) if swing > 1e-9 else None}


def timing_luck(results: Sequence[Result], market: Sequence[Prices], begin: int) -> float | None:
    """How often the same days in and out of the market, moved to other dates, do at least as well. Costs are left out.

    None if the strategy is hardly ever, or always, invested, since its timing then plays no part.
    """
    count = len(results[0].share)
    if statistics.fmean(max(r.share) - min(r.share) for r in results) < .05:
        return None
    moves = []
    for p in market:
        opens = [d.open for d in p.days[begin:]] + [p.days[-1].close]
        moves.append([b / a - 1 for a, b in zip(opens, opens[1:])])

    def end(shift: int) -> float:
        total = 0.0
        for r, m in zip(results, moves):
            moved = r.share[shift:] + r.share[:shift]
            total += math.prod([1 + w * x for w, x in zip(moved, m)])
        return total

    own = end(0)
    shifts = range(1, count, max(1, count // 500))
    return sum(end(k) >= own * (1 - 1e-12) for k in shifts) / len(shifts)


def year_ahead(equity: Sequence[float], money: float) -> dict:
    """The range of a year put together from random stretches of the tested days."""
    line, rng = [money, *equity], random.Random(5)
    moves = [math.log(b / a) if a > 0 and b > 0 else 0.0 for a, b in zip(line, line[1:])]
    sums = [sum(moves[i:i + STRETCH]) for i in range(len(moves) - STRETCH + 1)]
    ends = sorted(math.exp(sum(rng.choices(sums, k=round(YEAR / STRETCH)))) - 1 for _ in range(SAMPLES))
    return {"low": ends[SAMPLES // 20], "middle": ends[SAMPLES // 2], "high": ends[-SAMPLES // 20],
            "loss": sum(e < 0 for e in ends) / SAMPLES}


def unseen(code: Code, choices: Sequence[dict], lines: Sequence[Sequence[float]], market: Sequence[Prices], begin: int, money: float,
           costs: Costs) -> dict | None:
    """Walk forward: pick the settings that did best so far, use them on the days that follow, and repeat."""
    count = len(lines[0])
    if len(choices) < 2 or count < LEAST_FOR_BLOCKS:
        return None
    first = int(count * .4)
    edges = [first + round(i * (count - first) / BLOCKS) for i in range(BLOCKS + 1)]
    days, now, blocks, equity = market[0].days[begin:], money, [], []
    for a, b in zip(edges, edges[1:]):
        best = max(range(len(choices)), key=lambda n: lines[n][a - 1])  # of equals, the first
        results = run_all(lambda: code.decider(choices[best]), market, begin + a, now, costs, begin + b)
        equity += together(results)
        for r, p in zip(results, market):  # the next stretch starts with cash
            if r.shares:
                equity[-1] -= r.shares * p.days[begin + b - 1].close * costs.slippage + costs.fee(r.shares)
        blocks.append({"from": days[a].day.isoformat(), "to": days[b - 1].day.isoformat(), "choice": choices[best],
                       "growth": equity[-1] / now - 1, "learned": lines[best][a - 1] / money - 1})
        now = equity[-1]
    held = together(run_all(lambda: hold, market, begin + first, money, costs))
    before = 1.0
    for block, edge in zip(blocks, edges[1:]):
        block["hold"], before = held[edge - first - 1] / money / before - 1, held[edge - first - 1] / money
    return {"blocks": blocks, "growth": now / money - 1, "hold": held[-1] / money - 1, "worst": worst_fall([money, *equity])}


# --- what is asked for


def _shown(results: Sequence[Result], tickers: Sequence[str]) -> list[dict]:
    rows = [{"ticker": t, "bought": trade.bought.isoformat(), "sold": trade.sold and trade.sold.isoformat(),
             "gain": trade.got - trade.paid, "gain_pct": trade.got / trade.paid - 1}
            for t, r in zip(tickers, results) for trade in r.trades]
    return sorted(rows, key=lambda r: r["bought"], reverse=True)


def test(code: Code, series: Mapping[str, Sequence[Day]], money: float, costs: Costs, since: date | None) -> dict:
    """Test the strategy's first settings, compare all others, and check how much of the result may be luck."""
    market, choices = [Prices(d) for d in series.values()], code.choices()
    days = market[0].days
    begin = next((i for i, d in enumerate(days) if since is None or d.day >= since), len(days))
    # Every combination and the comparison start on the day by which the slowest has enough prices.
    for _ in range(3):
        if len(days) - begin < LEAST_DAYS:
            raise StrategyError(f"Only {max(0, len(days) - begin)} days of prices are left to test on"
                                + (f", after the {begin} that the strategy needs to begin with" if begin else "")
                                + f". A test needs at least {LEAST_DAYS}. Load more prices, or choose a longer time or shorter averages.")
        runs = [run_all(lambda: code.decider(c), market, begin, money, costs) for c in choices]
        need = max(r.need for results in runs for r in results)
        if need <= begin:
            break
        begin = need
    lines = [together(results) for results in runs]
    own, line = runs[0], lines[0]
    held = together(run_all(lambda: hold, market, begin, money, costs))
    closed = [t for r in own for t in r.trades if t.sold]
    return {
        "days": [d.day.isoformat() for d in days[begin:]], "equity": [round(v, 2) for v in line], "held": [round(v, 2) for v in held],
        "own": measures(line, money), "hold": measures(held, money), "choice": choices[0], "settings": code.settings,
        "costs": sum(r.costs for r in own), "invested": statistics.fmean(w for r in own for w in r.share),
        "closed": len(closed), "won": sum(t.got > t.paid for t in closed), "trades": _shown(own, list(series))[:200],
        "tried": [{"choice": c, "growth": v[-1] / money - 1, "worst": worst_fall([money, *v]), "trades": sum(len(r.trades) for r in results)}
                  for c, v, results in zip(choices, lines, runs)],
        "timing": timing_luck(own, market, begin), "year": year_ahead(line, money),
        "unseen": unseen(code, choices, lines, market, begin, money, costs), "warm_up": begin if begin and since is None else 0}


def practise(code: Code, series: Mapping[str, Sequence[Day]], money: float, costs: Costs, begins: date) -> dict:
    """What the first settings did on the days since practice began, and what they would do at the next opening."""
    market, choice = [Prices(d) for d in series.values()], {k: v[0] for k, v in code.settings.items()}
    days = market[0].days
    begin = next((i for i, d in enumerate(days) if d.day >= begins), len(days))
    results = run_all(lambda: code.decider(choice), market, begin, money, costs)
    line, held = together(results), together(run_all(lambda: hold, market, begin, money, costs))
    pots = [{"ticker": t, "value": r.equity[-1] if r.equity else money / len(market), "holds": r.holds, "wants": r.wants,
             "shares": r.shares, "need": max(0, r.need - len(days))} for t, r in zip(series, results)]
    return {"days": [d.day.isoformat() for d in days[begin:]], "equity": [round(v, 2) for v in line], "held": [round(v, 2) for v in held],
            "own": measures(line, money), "hold": measures(held, money), "choice": choice, "costs": sum(r.costs for r in results),
            "trades": _shown(results, list(series))[:200], "pots": pots, "through": days[-1].day.isoformat()}


# --- how far to trust it


def _pct(value: float) -> str:
    return f"{'−' if value < 0 and round(100 * value, 1) else ''}{abs(100 * value):.1f}%"


def verdicts(result: Mapping, versions: int = 1) -> list[tuple[bool | None, str, str]]:
    """Checks in plain words: passed or not (none if it can't be told), what was checked, and what came out."""
    own, held, timing, seen = result["own"], result["hold"], result["timing"], result["unseen"]
    found = [
        (own["growth"] > held["growth"], "Made more than simply holding", f"{_pct(own['growth'])} against {_pct(held['growth'])}, after costs"),
        (own["worst"] > held["worst"], "Fell less on the way", f"Deepest fall {_pct(-own['worst'])} against {_pct(-held['worst'])}"),
        (result["closed"] >= MANY_TRADES, "Enough trades to judge", f"{result['closed']} finished trades. Fewer than {MANY_TRADES} say little"),
        (None, "Good timing or luck", "It was invested the same way all the time, so its timing can't be judged") if timing is None else
        (timing <= .1, "Good timing or luck", f"{100 * timing:.0f}% of random timings did as well or better" + ("" if timing <= .1 else ", so this may be luck"))]
    if len(result["tried"]) > 1:
        better = sum(t["growth"] > held["growth"] for t in result["tried"])
        found.append((better * 2 > len(result["tried"]), "Works with other settings too",
                      f"{better} of {len(result['tried'])} combinations made more than holding"))
        if seen:
            found.append((seen["growth"] > seen["hold"], "Holds up on days it hadn't seen",
                          f"{_pct(seen['growth'])} against {_pct(seen['hold'])} for holding"))
        else:
            found.append((None, "Holds up on days it hadn't seen", f"This needs at least {LEAST_FOR_BLOCKS} days of prices to test on"))
    if versions > 5:
        found.append((None, "How often you have tried", f"{versions} versions so far. The more you try, the likelier the best one is only luck"))
    return found
