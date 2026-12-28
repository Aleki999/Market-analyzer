"""Company accounts worked out from single reported figures. Plain code: no database, no network."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

Periods = Mapping[tuple[date, date], float]  # what was reported from one day to another

QUARTER, YEAR = range(75, 106), range(340, 386)  # days
SALES = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax")
STALE = timedelta(days=200)  # a quarter is reported within about 45 days, a year within 90
STALE_YEAR = timedelta(days=480)


def quarters(values: Periods) -> dict[date, float]:
    """Each quarter's own figure by its last day.

    Companies report the last quarter only inside the year, and cash flows only since the year began,
    so those quarters are the difference between two reported periods.
    """
    found = {end: v for (start, end), v in values.items() if (end - start).days in QUARTER}
    for (start, end), v in sorted(values.items(), key=lambda p: p[0][1]):
        if end in found or not 105 < (end - start).days < YEAR.stop:
            continue
        before = [e for (s, e) in values if s == start and (end - e).days in QUARTER]
        inside = [e for e in found if start < e < end and (e - start).days >= QUARTER.start]
        if before:
            found[end] = v - values[start, max(before)]
        elif (end - start).days in YEAR and len(inside) == 3 and _in_a_row([*sorted(inside), end]):
            found[end] = v - sum(found[e] for e in inside)
    return dict(sorted(found.items()))


def years(values: Periods) -> dict[date, float]:
    return dict(sorted((end, v) for (start, end), v in values.items() if (end - start).days in YEAR))


def moments(values: Periods) -> dict[date, float]:
    return dict(sorted((end, v) for (start, end), v in values.items() if start == end))


def _in_a_row(ends: list[date]) -> bool:
    return all((b - a).days in QUARTER for a, b in zip(ends, ends[1:]))


def year_to(values: Periods, end: date) -> float | None:
    """The twelve months up to that day."""
    if end in (whole := years(values)):
        return whole[end]
    own = quarters(values)
    last = [e for e in own if e <= end][-4:]
    return sum(own[e] for e in last) if len(last) == 4 and last[-1] == end and _in_a_row(last) else None


def latest_year(values: Periods, today: date) -> tuple[date, float] | None:
    """The latest twelve months that can be worked out, unless they are out of date."""
    own, whole = quarters(values), years(values)
    oldest = today - (STALE if own else STALE_YEAR)  # some companies report only once a year
    for end in sorted({*own, *whole}, reverse=True):
        if end < oldest:
            return None
        if (total := year_to(values, end)) is not None:
            return end, total
    return None


def growth(values: Periods, end: date) -> float | None:
    """The twelve months up to that day against the twelve before."""
    now = year_to(values, end)
    ends = [e for e in {*quarters(values), *years(values)} if (end - e).days in range(355, 376)]
    before = next((v for e in ends if (v := year_to(values, e)) is not None), None)
    return now / before - 1 if now is not None and before is not None and before > 0 else None


def sales(facts: Mapping[str, Periods]) -> Periods:
    """Companies use one of two names for sales, and some change over. Take the one in use, and keep to it."""
    used = [facts[name] for name in SALES if facts.get(name)]
    return max(used, key=lambda v: (max(end for _, end in v), len(v)), default={})


@dataclass(frozen=True)
class Ratios:
    """Null where a figure is missing, out of date or makes no sense, such as a price against a loss."""

    until: date | None = None  # the last day of the twelve months
    sales: float | None = None
    profit: float | None = None
    growth: float | None = None
    margin: float | None = None
    price_to_profit: float | None = None
    price_to_sales: float | None = None
    price_to_cash: float | None = None
    price_to_equity: float | None = None
    debt_to_equity: float | None = None


def ratios(facts: Mapping[str, Periods], value: float | None, today: date) -> Ratios:
    """`value` is what the whole company costs now."""
    def per(total: float | None) -> float | None:
        return value / total if value and total and total > 0 else None

    sold = latest_year(sales(facts), today)
    earned = latest_year(facts.get("NetIncomeLoss", {}), today)
    until = max((x[0] for x in (sold, earned) if x), default=None)
    # Both must cover the same twelve months to be compared.
    same = sold is not None and earned is not None and sold[0] == earned[0]
    owned = _latest(facts.get("StockholdersEquity", {}), today)
    debt = _latest(facts.get("LongTermDebt", {}), today)
    free = free_cash(facts)
    cash = latest_year(free, today) if free else None
    return Ratios(
        until=until, sales=sold and sold[1], profit=earned and earned[1], growth=growth(sales(facts), sold[0]) if sold else None,
        margin=earned[1] / sold[1] if same and sold[1] > 0 else None, price_to_profit=per(earned and earned[1]),
        price_to_sales=per(sold and sold[1]), price_to_cash=per(cash and cash[1]), price_to_equity=per(owned),
        debt_to_equity=debt / owned if debt is not None and owned and owned > 0 else None)


def free_cash(facts: Mapping[str, Periods]) -> Periods:
    """Cash from the business minus what was spent on buildings and machines, where both are reported."""
    made = facts.get("NetCashProvidedByUsedInOperatingActivities", {})
    spent = facts.get("PaymentsToAcquirePropertyPlantAndEquipment", {})
    return {period: made[period] - spent[period] for period in made.keys() & spent.keys()}


def _latest(values: Periods, today: date) -> float | None:
    at = moments(values)
    return at[max(at)] if at and today - max(at) <= STALE else None


ROWS = (("Sales", None, "flow"), ("Gross profit", "GrossProfit", "flow"), ("Operating profit", "OperatingIncomeLoss", "flow"),
        ("Net profit", "NetIncomeLoss", "flow"), ("Cash from the business", "NetCashProvidedByUsedInOperatingActivities", "flow"),
        ("Spent on buildings and machines", "PaymentsToAcquirePropertyPlantAndEquipment", "flow"), ("Free cash", "free", "flow"),
        ("Cash held", "CashAndCashEquivalentsAtCarryingValue", "moment"), ("Goods in stock", "InventoryNet", "moment"),
        ("Long-term debt", "LongTermDebt", "moment"), ("Owners' share", "StockholdersEquity", "moment"))


def statement(facts: Mapping[str, Periods], *, yearly: bool) -> tuple[list[date], list[tuple[str, list[float | None]]]]:
    """The last periods, oldest first, and each line's figures in them. Lines without any are left out."""
    lines = []
    for name, concept, kind in ROWS:
        values = sales(facts) if concept is None else free_cash(facts) if concept == "free" else facts.get(concept, {})
        lines.append((name, kind, moments(values) if kind == "moment" else years(values) if yearly else quarters(values)))
    ends = sorted({end for _, kind, found in lines if kind == "flow" for end in found})[-(4 if yearly else 6):]
    return ends, [(name, [found.get(e) for e in ends]) for name, _, found in lines if any(e in found for e in ends)]
