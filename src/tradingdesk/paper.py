"""Simulated trading: fills orders at real daily prices after the close, and keeps the account.

Only a day's open, high, low, close and volume are known, so doubts are settled against us: a stop that
could have been hit was hit, and every fill is worse than the price by the assumed slippage.
Dividends are not counted.
"""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from .budget import NEW_YORK
from .calendar import next_trading_day
from .collectors.base import new_york
from .config import Settings
from .risk import commission
from .signals import MARKET
from .tables import AccountDay, Bar, BrokerCheck, CollectorRun, Fill, Halt, Observation, Order, Thesis

JUMP = 0.45  # an overnight move this large may be a split that was not reported yet
BOOKS_CLOSE = time(16, 15)  # by then the broker has reported the trades and expired orders of a day


class PaperError(RuntimeError):
    pass


class NeedsOwner(PaperError):
    """It can't go on until the owner has done something."""


@dataclass
class Position:
    entry: Order
    theme_id: int
    quantity: float
    stop: float
    bought_on: date
    paid: float  # per share, restated for splits
    price: float = 0  # the last close
    priced_on: date | None = None

    @property
    def value(self) -> float:
        return self.quantity * self.price


@dataclass
class Settled:
    days: list[date] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what happened, in plain words
    alerts: list[str] = field(default_factory=list)  # what the owner should know at once


@contextmanager
def only_one(sessions: sessionmaker[Session]) -> Iterator[None]:
    """Keeps two runs from trading at the same time."""
    with sessions() as lock:
        if not lock.scalar(text("select pg_try_advisory_lock(hashtext('trading'))")):
            raise PaperError("another trading command is still running")
        try:
            yield
        finally:
            lock.execute(text("select pg_advisory_unlock(hashtext('trading'))"))


def split_ratio(session: Session, ticker: str, after: date, through: date, now: datetime) -> float:
    return math.prod(float(r) for r in session.scalars(select(Observation.value).where(
        Observation.series == "split", Observation.entity == ticker, Observation.first_seen_at <= now,
        Observation.period_end > after, Observation.period_end <= through)))


def positions(session: Session, through: date, now: datetime, splits_through: date | None = None) -> list[Position]:
    """What is held after the fills up to that day, restated for splits."""
    splits_through = splits_through or through
    found = []
    for entry, theme_id in session.execute(
            select(Order, Thesis.theme_id).join(Thesis, Order.thesis_id == Thesis.id)
            .where(Order.kind == "entry").order_by(Order.id)).all():
        bought = session.scalar(select(Fill).where(Fill.order_id == entry.id, Fill.day <= through))
        if bought is None:
            continue

        def restated(quantity: float, day: date) -> float:
            return quantity * split_ratio(session, entry.ticker, day, splits_through, now)

        sold = sum(restated(f.quantity, f.day) for f in session.scalars(
            select(Fill).join(Order, Fill.order_id == Order.id).where(Order.entry_id == entry.id, Fill.day <= through)))
        quantity = restated(bought.quantity, bought.day) - sold
        if quantity < -1e-6:
            raise PaperError(f"more {entry.ticker} was sold than bought")
        if quantity < 1e-6:
            continue
        ratio = split_ratio(session, entry.ticker, bought.day, splits_through, now)
        last = session.scalars(select(Bar).where(
            Bar.symbol == entry.ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now,
            Bar.start <= new_york(through)).order_by(Bar.start.desc()).limit(1)).one()
        priced_on = last.start.astimezone(NEW_YORK).date()
        found.append(Position(
            entry, theme_id, quantity, entry.stop_price / ratio, bought.day, bought.price / ratio,
            last.close / split_ratio(session, entry.ticker, priced_on, splits_through, now), priced_on))
    return found


def cash(session: Session, through: date | None = None) -> float:
    """The starting cash and every fill since, so that the account always follows from the fills."""
    start = session.scalar(select(AccountDay.cash).order_by(AccountDay.day).limit(1))
    if start is None:
        raise PaperError("no account yet: run `desk settle` first")
    query = select(Order.kind, Fill.quantity, Fill.price, Fill.cost).join(Order, Fill.order_id == Order.id)
    if through:
        query = query.where(Fill.day <= through)
    for kind, quantity, price, cost in session.execute(query):
        start += (-1 if kind == "entry" else 1) * quantity * price - cost
    return start


def price_days(session: Session, now: datetime, after: date | None = None) -> list[date]:
    """Days whose prices were stored in full. SPY's arrive last."""
    query = select(Bar.start).where(Bar.symbol == MARKET, Bar.timeframe == "1Day", Bar.first_seen_at <= now)
    if after:
        query = query.where(Bar.start > new_york(after))
    return [t.astimezone(NEW_YORK).date() for t in session.scalars(query.order_by(Bar.start))]


def settle(sessions: sessionmaker[Session], settings: Settings, now: datetime) -> Settled:
    """Work through every trading day whose prices have arrived since the last run, one at a time."""
    result = Settled()
    with sessions.begin() as session:
        last = session.scalar(select(func.max(AccountDay.day)))
        if last is None:
            days = price_days(session, now)
            if not days:
                raise PaperError("no prices yet: run `desk collect` first")
            last, start = days[-1], settings.account.paper_equity_usd
            session.add(AccountDay(day=last, cash=start, equity=start, positions=[], created_at=now))
            result.notes.append(f"Paper account opened with ${start:,.2f}")
        waiting = set(price_days(session, now, last))
    # Stop at the first day without prices, since a stop could have been hit on it.
    while waiting and (day := next_trading_day(settings, last)) in waiting:
        with sessions.begin() as session:
            _settle_day(session, settings, day, last, now, result)
        waiting.discard(day)
        last = day
        result.days.append(day)
    if waiting:
        raise PaperError(f"prices for {next_trading_day(settings, last)} are missing. Run `desk collect massive_prices`, "
                         "or add the day to market_holidays if the market was closed")
    return result


def _settle_day(session: Session, settings: Settings, day: date, before: date, now: datetime, result: Settled) -> None:
    def bar(ticker: str) -> Bar | None:
        return session.scalar(select(Bar).where(
            Bar.symbol == ticker, Bar.timeframe == "1Day", Bar.start == new_york(day), Bar.first_seen_at <= now))

    def fill(order: Order, quantity: float, price: float) -> None:
        session.add(Fill(order_id=order.id, day=day, quantity=quantity, price=price, created_at=now,
                         cost=commission(quantity, settings.trading)))
        result.notes.append(f"{day}: {'bought' if order.kind == 'entry' else 'sold'} {quantity:g} {order.ticker} "
                            f"at ${price:,.4g} ({order.reason})")

    def most(b: Bar) -> float:  # shares one order could trade that day
        return math.floor(b.volume * settings.limits.max_order_pct_of_daily_dollar_volume / 100)

    def sell(held: Position, order: Order, b: Bar, price: float) -> None:
        # Thin trading can leave a rest, which stays open for the next day.
        quantity = min(held.quantity, most(b))
        if quantity > 0:
            fill(order, quantity, price * (1 - slippage(held.entry)))
        order.status = "done" if held.quantity - quantity < 1e-6 else "open"

    def slippage(order: Order) -> float:
        t = settings.trading
        return (t.small_risky_slippage_pct if order.small_risky else t.slippage_pct) / 100

    def stop_out(held: Position, b: Bar, price: float) -> None:
        order = sale(held, "stop", day, f"stop at ${held.stop:,.4g}", now)
        session.add(order)
        session.flush()
        sell(held, order, b, price)

    _check_books(session, before, day, now)

    # What was held overnight. The broker looks after its own.
    for held in positions(session, before, now, splits_through=day):
        if held.entry.venue != "simulator":
            continue
        b = bar(held.entry.ticker)
        if b is None:
            result.alerts.append(f"{day}: {held.entry.ticker} did not trade, so its stop could not work")
            continue
        _check_jump(session, held.entry.ticker, held.price, b, day)
        order = session.scalars(select(Order).where(
            Order.entry_id == held.entry.id, Order.status == "open", Order.day <= day).order_by(Order.id).limit(1)).first()
        if order:
            sell(held, order, b, b.open)
        elif b.low <= held.stop:
            stop_out(held, b, min(b.open, held.stop))  # an opening below the stop sells at the opening

    # New orders, which are good for this day only.
    for order in session.scalars(select(Order).where(
            Order.kind == "entry", Order.status == "open", Order.day <= day, Order.venue == "simulator").order_by(Order.id)).all():
        b = bar(order.ticker)
        order.status = "expired"
        if order.day < day or b is None or b.low > order.limit_price or (
                b.low == order.limit_price and b.open > order.limit_price):
            result.notes.append(f"{day}: the order for {order.ticker} was not filled")
            continue
        if split_ratio(session, order.ticker, before, day, now) != 1:
            result.notes.append(f"{day}: the order for {order.ticker} was dropped because of a split")
            continue
        quantity = min(order.quantity, most(b))
        if quantity < 1:
            result.notes.append(f"{day}: too little {order.ticker} traded to fill the order")
            continue
        price = min(order.limit_price, b.open * (1 + slippage(order)))
        fill(order, quantity, price)
        order.status = "done"
        if b.low <= order.stop_price:
            theme_id = session.get_one(Thesis, order.thesis_id).theme_id
            stop_out(Position(order, theme_id, quantity, order.stop_price, day, price), b, min(price, order.stop_price))
    session.flush()

    held = positions(session, day, now)
    for p in held:
        if held_days(settings, p.bought_on, day) >= p.entry.max_days and not session.scalar(
                select(Order.id).where(Order.entry_id == p.entry.id, Order.status == "open")):
            session.add(sale(p, "exit", next_trading_day(settings, day), "its time is up", now))
    money = cash(session, day)
    equity = money + sum(p.value for p in held)
    session.add(AccountDay(day=day, cash=money, equity=equity, created_at=now, positions=[
        {"ticker": p.entry.ticker, "quantity": p.quantity, "price": p.price, "stop": p.stop} for p in held]))
    session.flush()
    if loss := day_loss(session, settings):
        result.alerts.append(f"{loss}, so no new trades the next day")
    peak = _peak(session)
    if equity <= peak * (1 - settings.limits.kill_switch_drawdown_pct / 100) and not open_halts(session):
        reason = f"equity of ${equity:,.2f} is {1 - equity / peak:.1%} below its peak of ${peak:,.2f}"
        pull_kill_switch(session, reason, now)
        result.alerts.append(f"KILL SWITCH: {reason}. No new trades until you run `desk resume`")


def _check_books(session: Session, before: date, day: date, now: datetime) -> None:
    """A day can be closed only once the broker has shown all its trades."""
    there = session.scalar(select(Order.id).outerjoin(Fill, Fill.order_id == Order.id).where(
        Order.venue == "ibkr", (Fill.day == day) | ((Order.status == "open") & (Order.day <= day))).limit(1))
    if there is None and all(p.entry.venue == "simulator" for p in positions(session, before, now)):
        return
    last = session.scalars(select(BrokerCheck).order_by(BrokerCheck.id.desc()).limit(1)).first()
    if last is None or last.at < new_york(day, BOOKS_CLOSE.hour, BOOKS_CLOSE.minute):
        raise NeedsOwner(f"the practice account hasn't been looked at since the close of {day}. Open Trader Workstation or "
                         "IB Gateway, then run `desk practice-check`")
    if wrong := [p["text"] for p in last.problems if p["books"]]:
        raise NeedsOwner(" ".join(wrong))


def sale(held: Position, kind: str, day: date, reason: str, now: datetime) -> Order:
    return Order(client_order_id=f"{day:%Y%m%d}-{held.entry.ticker}-{'stop' if kind == 'stop' else 'sell'}",
                 mode="paper", thesis_id=held.entry.thesis_id, entry_id=held.entry.id, ticker=held.entry.ticker,
                 kind=kind, day=day, quantity=held.quantity, small_risky=held.entry.small_risky, reason=reason,
                 status="open", created_at=now, venue=held.entry.venue)


def _check_jump(session: Session, ticker: str, close: float, b: Bar, day: date) -> None:
    """A split that is not recorded looks like a crash and would trigger the stop."""
    if abs(b.open / close - 1) <= JUMP:
        return
    checked = session.scalar(select(func.max(CollectorRun.started_at)).where(
        CollectorRun.collector == "massive_splits", CollectorRun.status == "succeeded"))
    if checked is None or checked < new_york(day, 20, 15):
        raise PaperError(f"{ticker} opened at ${b.open:,.4g} on {day} after ${close:,.4g}. That may be a split, "
                         "so run `desk collect massive_splits` first")


def held_days(settings: Settings, bought: date, day: date) -> int:
    """Trading days since the purchase."""
    count = 0
    while bought < day:
        bought = next_trading_day(settings, bought)
        count += 1
    return count


# --- halts


def day_loss(session: Session, settings: Settings) -> str | None:
    """The latest day's loss, if it was large enough to stop new trades for a day."""
    latest = session.scalars(select(AccountDay).order_by(AccountDay.day.desc()).limit(2)).all()
    if len(latest) < 2 or latest[1].equity <= 0:
        return None
    change = latest[0].equity / latest[1].equity - 1
    return (f"the account lost {-change:.1%} on {latest[0].day}"
            if change <= -settings.limits.daily_loss_halt_pct / 100 else None)


def open_halts(session: Session) -> list[str]:
    return [f"kill switch: {r}" for r in session.scalars(select(Halt.reason).where(Halt.ended_at.is_(None)))]


def _peak(session: Session) -> float:
    """The highest equity since the kill switch was last reset, or a reset would pull it again."""
    reset = session.scalar(select(func.max(Halt.ended_at)))
    query = select(func.max(AccountDay.equity))
    if reset:
        query = query.where(AccountDay.created_at > reset)
    return session.scalar(query)


def pull_kill_switch(session: Session, reason: str, now: datetime) -> int:
    """Block new trades and cancel open buys. Positions stay, with their stops. Returns how many buys."""
    session.add(Halt(started_at=now, reason=reason))
    return session.execute(update(Order).where(Order.kind == "entry", Order.status == "open")
                           .values(status="cancelled")).rowcount


def reset_kill_switch(session: Session, now: datetime) -> int:
    return session.execute(update(Halt).where(Halt.ended_at.is_(None)).values(ended_at=now)).rowcount
