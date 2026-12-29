"""What happens around a company: results, dividends, insiders and large owners. Plain functions without a database."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace as Item

from tradingdesk.budget import NEW_YORK

YEAR = timedelta(days=364)  # 52 weeks, so that a day keeps its weekday
ONE_REPORT = timedelta(days=45)  # filings closer together belong to the same results
LARGE = 5  # percent. Whoever crosses it has to report
RECENT = timedelta(days=182)


def reports(filed: Sequence[datetime]) -> list[Item]:
    """The days on which results came out, newest first, and whether that was before or after trading."""
    found = []
    for at in sorted((f.astimezone(NEW_YORK) for f in filed)):
        if not found or at.date() - found[-1].day >= ONE_REPORT:
            found.append(Item(day=at.date(), when="before" if at.time() < time(9, 30) else "after" if at.time() >= time(16) else "during"))
    return found[::-1]


def next_report(past: Sequence[Item], today: date) -> Item | None:
    """Our estimate: 52 weeks after the matching results of last year. None without a year of them.

    Companies announce the real day a few weeks ahead, in a press release that we don't collect.
    """
    days = sorted(p.day + YEAR for p in past)
    # Results that came out a little early count as given, so the estimate moves on to the next ones.
    coming = [d for d in days if d >= today and (not past or d - past[0].day >= ONE_REPORT)]
    if not coming:
        return None
    whens = {p.when for p in past[:4]}
    return Item(day=coming[0], when=whens.pop() if len(whens) == 1 else None)


def reaction(report: Item, closes: Sequence[tuple[date, float]]) -> float | None:
    """How the price moved in the first trading after the results. None if they came out during trading."""
    if report.when == "during":
        return None
    after = next((i for i, (d, _) in enumerate(closes) if d >= report.day + timedelta(days=report.when == "after")), None)
    if not after or closes[after][0] - report.day > timedelta(days=5) or report.day - closes[after - 1][0] > timedelta(days=5):
        return None
    return closes[after][1] / closes[after - 1][1] - 1


def dividends(rows: Sequence[Item], price: float | None, today: date, currency: str = "USD") -> Item | None:
    """`rows` have ex_day, pay_day, amount in today's shares, currency and a_year, newest first."""
    if not rows:
        return None
    past = [r for r in rows if today - timedelta(days=365) < r.ex_day <= today and r.currency == currency]
    paid = sum(r.amount for r in past)
    return Item(coming=[r for r in rows if r.ex_day > today][::-1], past=[r for r in rows if r.ex_day <= today][:8], paid=paid,
                of_price=paid / price if paid and price else None)


def insiders(rows: Sequence[Item], now: datetime) -> Item:
    """Purchases and sales on the open market. Shares given as pay, or kept back for tax, say little about anyone's view.

    `rows` have filed_at, accession and data, newest first.
    """
    trades = []
    for r in rows:
        sums = defaultdict(lambda: [0.0, 0.0])
        for t in r.data["trades"]:
            if t["code"] in ("P", "S") and t["shares"]:
                sums[t["day"], t["code"]][0] += t["shares"]
                sums[t["day"], t["code"]][1] += t["shares"] * (t["price"] or 0)
        trades += [Item(name=person(r.data["name"]), role=r.data["role"], planned=r.data["plan"], day=date.fromisoformat(day), buys=code == "P",
                        shares=shares, value=value or None, url=r.url) for (day, code), (shares, value) in sums.items()]
    trades.sort(key=lambda t: t.day, reverse=True)
    recent = [t for t in trades if now.date() - t.day <= RECENT]
    return Item(trades=trades, bought=sum(t.value or 0 for t in recent if t.buys), sold=sum(t.value or 0 for t in recent if not t.buys),
                buyers=len({t.name for t in recent if t.buys}), sellers=len({t.name for t in recent if not t.buys}))


def person(name: str) -> str:
    """The SEC writes the last name first and often in capitals."""
    words = name.split()
    if name.isupper():
        words = [w.capitalize() for w in words]
    suffixes = [w for w in words[1:] if w.rstrip(".").lower() in ("jr", "sr", "ii", "iii", "iv")]
    first = [w for w in words[1:] if w not in suffixes]
    return " ".join([*first, words[0], *suffixes]) if first else name


def owners(rows: Sequence[Item]) -> list[Item]:
    """Everyone whose latest report shows more than 5%, largest first. `rows` have filed_at and data, newest first."""
    latest, counted = {}, set()
    for r in rows:
        d = r.data
        if d["name"] in latest or (d["shares"] and d["shares"] in counted):  # the same shares, reported by someone new
            continue
        counted.add(d["shares"])
        latest[d["name"]] = Item(name=d["name"], percent=d["percent"], shares=d["shares"], day=date.fromisoformat(d["day"]), active=d["active"], url=r.url)
    return sorted((o for o in latest.values() if o.percent >= LARGE), key=lambda o: -o.percent)
