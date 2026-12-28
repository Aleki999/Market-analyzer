"""The owner's watchlist and price alerts. The daily research doesn't see them, and nothing trades on them."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from . import canada
from .budget import NEW_YORK
from .tables import Asset, Bar, HoldingsImport, Observation, PriceAlert, Watched


@dataclass(frozen=True)
class Reached:
    day: date
    price: float  # that day's highest or lowest price


def watched(session: Session) -> list[str]:
    """The listed companies and funds that the owner follows. Currencies, coins and the like have a code with a colon and are left out,
    since nothing is collected for them alone and a coin's code can be another company's ticker."""
    return list(session.scalars(select(Watched.ticker).where(~Watched.ticker.contains(":")).order_by(Watched.added_at, Watched.id)))


def held_rows(session: Session) -> list[tuple[HoldingsImport, dict]]:
    """Every holding in the latest file of each name."""
    latest = select(func.max(HoldingsImport.id)).group_by(HoldingsImport.name)
    return [(file, row) for file in session.scalars(select(HoldingsImport).where(HoldingsImport.id.in_(latest)).order_by(HoldingsImport.id))
            for row in map(_listed, file.rows)]


def _listed(row: dict) -> dict:
    """A Canadian holding with its Toronto listing, also from files that were read before the app knew any."""
    listing = canada.held_as(row)
    return row | {"listed": listing.symbol, "same": True} if listing else row


def followed(session: Session) -> list[str]:
    """US tickers of the owner's own: the watchlist, then what they hold. Company figures are collected for them.
    A Canadian company counts by its US listing, if it has one."""
    own = [*watched(session), *(row["listed"] for _, row in held_rows(session) if row["listed"])]
    return list(dict.fromkeys(filter(None, (x.us if (x := canada.find(t)) else t for t in own))))


def restated(session: Session, alert: PriceAlert, day: date) -> float:
    """The alert's price in the shares of that day."""
    price = alert.price
    for ratio in session.scalars(select(Observation.value).where(
            Observation.series == "split", Observation.entity == alert.ticker,
            Observation.period_end > alert.set_at.astimezone(NEW_YORK).date(), Observation.period_end <= day)):
        price /= float(ratio)
    return price


def reached(session: Session, alerts: Iterable[PriceAlert], now: datetime) -> dict[int, Reached]:
    """The first trading day after each alert was set on which the price got there, by alert id."""
    found = {}
    for alert in alerts:
        set_at = alert.set_at.astimezone(NEW_YORK)
        for start, high, low in session.execute(select(Bar.start, Bar.high, Bar.low).where(
                Bar.symbol == alert.ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now,
                Bar.start >= datetime.combine(set_at.date(), time(), NEW_YORK)).order_by(Bar.start)):
            day = start.astimezone(NEW_YORK).date()
            # Prices arrive as one range per day. A day that began before the alert may have been there earlier.
            if day == set_at.date() and set_at.time() >= time(9, 30):
                continue
            goal = restated(session, alert, day)
            if high >= goal if alert.rises else low <= goal:
                found[alert.id] = Reached(day, high if alert.rises else low)
                break
    return found


def tell_reached(sessions: sessionmaker[Session], send: Callable[[str], None], now: datetime | None = None) -> int:
    """Send one message about alerts that were reached and not told yet."""
    now = now or datetime.now(UTC)
    with sessions.begin() as session:
        alerts = session.scalars(select(PriceAlert).where(PriceAlert.told_at.is_(None))
                                 .order_by(PriceAlert.id).with_for_update()).all()
        found = reached(session, alerts, now)
        lines = []
        for alert in alerts:
            if hit := found.get(alert.id):
                listing = canada.find(alert.ticker)
                name = listing.name if listing else session.scalar(select(Asset.name).where(Asset.symbol == alert.ticker)) or alert.ticker
                lines.append(f"{name} ({alert.ticker}) {'rose' if alert.rises else 'fell'} to {canada.dollars(alert.ticker)}{restated(session, alert, hit.day):,.2f} "
                             f"on {hit.day:%b} {hit.day.day}")
                alert.told_at = now
        if lines:  # sent before the commit, so a failed message is tried again
            send("Price alerts\n" + "\n".join(lines))
    return len(lines)
