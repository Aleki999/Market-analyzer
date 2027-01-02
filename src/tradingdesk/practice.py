"""Places the approved orders in the owner's practice account at Interactive Brokers, and nowhere else.

It runs in rounds. Each round looks at the account, books what was bought and sold, and then sends, cancels or
repairs orders until the account matches ours. So a crash, a closed laptop or a restart needs no special
treatment: the next round finds out where things stand. There is no AI here, and sizes come from `risk.py`.

Every order carries a reference of ours, which is how it is found again. A buy goes out together with its stop,
so that a position is protected even when this computer is off.
"""

import asyncio
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from ib_async import IB, LimitOrder, MarketOrder, StartupFetch, Stock, StopOrder, Trade
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .budget import NEW_YORK
from .calendar import is_trading_day
from .collectors.base import new_york
from .config import BrokerConfig, Settings
from .paper import BOOKS_CLOSE, NeedsOwner, PaperError, Position, positions
from .risk import price_tick
from .tables import BrokerCheck, BrokerExecution, CollectorState, Fill, Order

VENUE = "ibkr"
NAME = "Interactive Brokers"
PRACTICE = re.compile(r"DU\d+")  # real accounts start with U
FROM, LAST_ORDERS, UNTIL = time(4), time(15, 55), time(20)
STOP = "-stop"
ENDED_NORMALLY = (0, 202)  # 202 is a cancelled order
MOST_TRIES = 3  # for one order on one day

TWS_HELP = ("Open Trader Workstation or IB Gateway on this computer and sign in to your practice account. In its API "
            "settings, tick Enable ActiveX and Socket Clients and untick Read-Only API.")


class PracticeError(PaperError):
    pass


class Unreachable(PracticeError, NeedsOwner):
    """The owner has to open or set up the program of Interactive Brokers."""


@dataclass
class Round:
    notes: list[str] = field(default_factory=list)  # what was bought and sold
    problems: list[dict] = field(default_factory=list)  # {"text", "books"}; books: the account can't be worked out
    new_problems: list[str] = field(default_factory=list)

    def problem(self, text: str, *, books: bool = False) -> None:
        if all(p["text"] != text for p in self.problems):
            self.problems.append({"text": text, "books": books})


# --- on or off


def _state(session: Session) -> dict:
    return session.scalar(select(CollectorState.state).where(CollectorState.collector == "_practice")) or {}


def _keep(session: Session, **changes) -> None:
    state = _state(session) | changes
    session.execute(insert(CollectorState).values(collector="_practice", state=state)
                    .on_conflict_do_update(index_elements=["collector"], set_={"state": state}))


def is_on(session: Session) -> bool:
    """Whether new orders go to the practice account. What is already there is looked after either way."""
    return bool(_state(session).get("on"))


def turn_on(sessions: sessionmaker[Session], config: BrokerConfig, make: type = IB) -> str:
    """Connect first, so that it can't be on without working. Places nothing. Returns the account's last digits."""
    account = asyncio.run(_try(config, make))
    with sessions.begin() as session:
        _keep(session, on=True)
    return account[-3:]


async def _try(config: BrokerConfig, make: type) -> str:
    ib, account = await _connect(config, make)
    ib.disconnect()
    return account


def turn_off(sessions: sessionmaker[Session]) -> None:
    """Buys that still wait are withdrawn, here at once and at the broker in the next round."""
    with sessions.begin() as session:
        _keep(session, on=False)
        session.execute(update(Order).where(Order.venue == VENUE, Order.kind == "entry", Order.status == "open")
                        .values(status="cancelled", note="You turned practice orders off"))


def latest_check(session: Session) -> BrokerCheck | None:
    return session.scalars(select(BrokerCheck).order_by(BrokerCheck.id.desc()).limit(1)).first()


def is_used(session: Session, now: datetime) -> bool:
    """Whether trading has to look at the practice account at all."""
    return is_on(session) or _anything(session, now.astimezone(NEW_YORK).date(), now)


# --- when to look


def is_due(session: Session, settings: Settings, now: datetime) -> bool:
    """During a trading day while something is waiting or held there, and once after the close."""
    local = now.astimezone(NEW_YORK)
    if not is_trading_day(settings, local.date()) or not FROM <= local.time() < UNTIL or not _anything(session, local.date(), now):
        return False
    last = latest_check(session)
    return local.time() < BOOKS_CLOSE or last is None or last.at < books_close(local.date())


def _anything(session: Session, today: date, now: datetime) -> bool:
    waiting = select(Order.id).where(Order.venue == VENUE, Order.day <= today, or_(
        Order.status == "open", (Order.status == "cancelled") & (Order.day == today) & Order.sent_at.is_not(None)))
    return session.scalar(waiting.limit(1)) is not None or bool(_held(session, today, now))


def books_close(day: date) -> datetime:
    return new_york(day, BOOKS_CLOSE.hour, BOOKS_CLOSE.minute)


def watch(sessions: sessionmaker[Session], settings: Settings, now: datetime, tell: Callable[[str], None],
          make: type = IB) -> Round | None:
    """The background job's round. An account that can't be reached is mentioned once a day."""
    with sessions() as session:
        if not is_due(session, settings, now):
            return None
    try:
        done = run(sessions, settings, now, make)
    except Exception as e:
        local, known = now.astimezone(NEW_YORK), isinstance(e, Unreachable)
        with sessions.begin() as session:
            if (local.time() >= time(9) or not known) and _state(session).get("told") != local.date().isoformat():
                tell(f"Practice trading can't reach {NAME}, where you have orders or positions. {e}" if known else
                     f"Practice trading broke off with an error ({type(e).__name__}), so your practice account isn't looked after.")
                _keep(session, told=local.date().isoformat())
        raise
    if done.notes or done.new_problems:
        tell("Practice account\n" + "\n".join([*done.notes, *done.new_problems]))
    return done


# --- connecting, to a practice account only


async def _connect(config: BrokerConfig, make: type) -> tuple[IB, str]:
    answer = "Nothing answered."
    for port in config.practice_ports:
        ib = make()
        try:
            # A partial view of the account would be dangerous, so a failed request fails the connection.
            await ib.connectAsync(
                config.host, port, clientId=config.practice_client_id, timeout=config.timeout_seconds, raiseSyncErrors=True,
                fetchFields=StartupFetch.POSITIONS | StartupFetch.ORDERS_OPEN | StartupFetch.ORDERS_COMPLETE | StartupFetch.EXECUTIONS)
        except OSError as e:  # nothing listens there, or it refused. A TimeoutError is one too
            ib.disconnect()
            if not isinstance(e, ConnectionRefusedError):
                answer = f"The program answered at port {port}, but not in full."
            continue
        try:
            return ib, practice_account(ib.managedAccounts())
        except BaseException:
            ib.disconnect()
            raise
    raise Unreachable(f"{answer} {TWS_HELP}")


def practice_account(accounts: Sequence[str]) -> str:
    """The one practice account that is signed in. Anything else is refused, above all a real account."""
    found = [a for a in accounts if a]
    if len(found) != 1 or not PRACTICE.fullmatch(found[0]):
        raise Unreachable("This sign-in isn't a single practice account, so nothing was sent. Sign out, choose Paper "
                          "Trading on the sign-in screen and use your practice username.")
    return found[0]


# --- one round


def run(sessions: sessionmaker[Session], settings: Settings, now: datetime, make: type = IB) -> Round:
    """Call it while holding `only_one`, and from a thread without an event loop."""
    return asyncio.run(_run(sessions, settings, now, make))


async def _run(sessions, settings: Settings, now: datetime, make: type) -> Round:
    ib, account = await _connect(settings.broker, make)
    try:
        desk = _Desk(sessions, settings, now, ib, account)
        desk.take_stock()
        await desk.cancel()
        if desk.may_order:
            await desk.sell()
            await desk.buy()
        await desk.protect()
        await desk.compare()
        return desk.record()
    finally:
        ib.disconnect()


def _held(session: Session, today: date, now: datetime) -> dict[str, Position]:
    return {p.entry.ticker: p for p in positions(session, today, now) if p.entry.venue == VENUE}


def _reference(entry: Order) -> str:
    return entry.client_order_id + STOP


def _why(trade: Trade) -> str | None:
    """The broker's reason if it refused an order, and none if the order ended in the normal way."""
    said = [entry for entry in trade.log if entry.errorCode not in ENDED_NORMALLY
            and (trade.orderStatus.status == "Inactive" or not entry.message.startswith("Warning"))]
    if trade.orderStatus.status != "Inactive" and not (said and trade.orderStatus.status in ("Cancelled", "ApiCancelled")):
        return None
    text = re.sub(r"^(Error|Warning) \d+, reqId -?\d+: ", "", said[-1].message) if said else "no reason given"
    return re.sub(r"<[^>]+>|\s+", " ", text.split(", contract: ")[0]).strip()[:300]


class _Desk:
    def __init__(self, sessions, settings: Settings, now: datetime, ib: IB, account: str):
        self.sessions, self.settings, self.now, self.ib, self.account = sessions, settings, now, ib, account
        local = now.astimezone(NEW_YORK)
        self.today, self.result = local.date(), Round()
        open_day = is_trading_day(settings, self.today)
        self.may_order = open_day and FROM <= local.time() < LAST_ORDERS
        self.closed = local.time() >= BOOKS_CLOSE or not open_day

    # What the broker shows

    def trades(self, reference: str, *, active: bool) -> list[Trade]:
        return [t for t in self.ib.trades() if t.order.orderRef == reference and t.isDone() != active]

    def shares(self, ticker: str) -> float:
        return sum(float(p.position) for p in self.ib.positions(self.account)
                   if p.contract.secType == "STK" and p.contract.currency == "USD" and p.contract.symbol == _symbol(ticker))

    # Booking

    def take_stock(self) -> None:
        with self.sessions.begin() as session:
            self._store_executions(session)
            self._book(session)
            self._close_orders(session)

    def _store_executions(self, session: Session) -> None:
        for f in self.ib.fills():
            e = f.execution
            if e.acctNumber != self.account or not e.orderRef:
                continue
            is_stop = e.orderRef.endswith("-buy" + STOP)
            order = session.scalar(select(Order).where(
                Order.venue == VENUE, Order.client_order_id == (e.orderRef.removesuffix(STOP) if is_stop else e.orderRef)))
            if order is None:
                continue
            day = e.time.astimezone(NEW_YORK).date()
            if is_stop:
                order = self._stop_order(session, order, day, float(e.shares))
            if session.scalar(select(BrokerExecution.id).where(
                    BrokerExecution.order_id == order.id, BrokerExecution.day == day, BrokerExecution.revision == "")):
                continue  # already booked from the position or by the owner
            # A corrected execution comes again with a higher number at the end.
            key, _, revision = e.execId.rpartition(".")
            key = key or e.execId
            report = f.commissionReport
            values = dict(order_id=order.id, day=day, quantity=float(e.shares), price=float(e.price), revision=revision or "0",
                          commission=float(report.commissionAndFees) if report.commissionAndFees is not None
                          and report.currency in ("USD", "") else None)
            session.execute(insert(BrokerExecution).values(exec_id=key, seen_at=self.now, **values).on_conflict_do_update(
                index_elements=["exec_id"], set_=values, where=BrokerExecution.revision <= values["revision"]))

    def _stop_order(self, session: Session, entry: Order, day: date, shares: float) -> Order:
        name = f"{day:%Y%m%d}-{entry.ticker}-stop"
        order = session.scalar(select(Order).where(Order.client_order_id == name))
        if order is None:
            order = Order(client_order_id=name, mode="paper", venue=VENUE, thesis_id=entry.thesis_id, entry_id=entry.id,
                          ticker=entry.ticker, kind="stop", day=day, quantity=shares, small_risky=entry.small_risky,
                          reason="its stop was reached", status="done", sent_at=self.now, created_at=self.now)
            session.add(order)
            session.flush()
        return order

    def _book(self, session: Session) -> None:
        """Fills follow from the executions. One without its commission yet waits for the next round."""
        e = BrokerExecution
        for order_id, day, quantity, paid, cost in session.execute(
                select(e.order_id, e.day, func.sum(e.quantity), func.sum(e.quantity * e.price), func.sum(e.commission))
                .group_by(e.order_id, e.day).having(func.count() == func.count(e.commission))).all():
            values = dict(quantity=quantity, price=paid / quantity, cost=max(0.0, cost))
            fill = session.scalar(select(Fill).where(Fill.order_id == order_id, Fill.day == day))
            if fill:
                for name, value in values.items():
                    setattr(fill, name, value)
                continue
            session.add(Fill(order_id=order_id, day=day, created_at=self.now, **values))
            order = session.get_one(Order, order_id)
            if order.kind == "stop":
                order.quantity = quantity
            self.result.notes.append(f"{'Bought' if order.kind == 'entry' else 'Sold'} {quantity:g} {order.ticker} at "
                                     f"${values['price']:,.4g}" + ("" if order.kind == "entry" else f" ({order.reason})"))
        session.flush()

    def _close_orders(self, session: Session) -> None:
        held = _held(session, self.today, self.now)
        for order in session.scalars(select(Order).where(
                Order.venue == VENUE, Order.status == "open").order_by(Order.id)).all():
            if order.kind == "entry":
                self._close_entry(session, order)
            elif self._unbooked(session, order.ticker):
                continue
            elif order.ticker not in held or held[order.ticker].entry.id != order.entry_id:
                filled = session.scalar(select(Fill.id).where(Fill.order_id == order.id).limit(1))
                order.status = "done" if filled else "cancelled"  # the stop was faster

    def _close_entry(self, session: Session, order: Order) -> None:
        bought = session.scalar(select(func.sum(BrokerExecution.quantity)).where(BrokerExecution.order_id == order.id)) or 0
        if bought >= order.quantity - 1e-6:
            order.status = "done"
            return
        if self.trades(order.client_order_id, active=True):
            return
        if order.sent_at is None:
            if order.day < self.today or (order.day == self.today and self.closed):
                order.status, order.note = "expired", "It wasn't sent in time"
            return
        ended = self.trades(order.client_order_id, active=False)
        if not bought and (why := next(filter(None, map(_why, ended)), None)):
            order.status, order.note = "cancelled", f"{NAME} refused it: {why}"
            self.result.notes.append(f"{NAME} refused the order for {order.ticker}: {why}")
        elif bought and (ended or order.day < self.today or self.closed):
            order.status = "done"  # a part, and a buy is good for one day
        elif order.day == self.today and (ended or self.closed):
            order.status = "expired"
        elif order.day < self.today:
            self._look_back(session, order, ended)

    def _look_back(self, session: Session, order: Order, ended: list[Trade]) -> None:
        """Executions are shown on their own day only. After that, the position still tells what it cost."""
        position = next((p for p in self.ib.positions(self.account) if p.contract.secType == "STK" and p.contract.currency == "USD"
                         and p.contract.symbol == _symbol(order.ticker)), None)
        if position and float(position.position) == order.quantity:
            # The broker's average cost includes the commission.
            session.add(BrokerExecution(exec_id=f"position-{order.id}", revision="", order_id=order.id, day=order.day,
                                        quantity=order.quantity, price=float(position.avgCost), commission=0, seen_at=self.now))
            session.flush()
            order.status = "done"
            self._book(session)
        elif position is None and any(t.orderStatus.status in ("Cancelled", "ApiCancelled") for t in ended):
            order.status = "expired"
        else:
            self.result.problem(
                f"What became of the order for {order.ticker} on {order.day:%b %d} can't be seen any more. Look it up in the "
                f"trades of {NAME}, then run `desk practice-record {order.ticker} buy` with the shares and price.", books=True)

    @staticmethod
    def _unbooked(session: Session, ticker: str) -> bool:
        return session.scalar(select(BrokerExecution.id).join(Order, BrokerExecution.order_id == Order.id).where(
            Order.ticker == ticker, BrokerExecution.commission.is_(None)).limit(1)) is not None

    async def compare(self) -> None:
        """Our books against the broker's. New buys wait while they differ."""
        self.take_stock()
        found = self._differences()
        if found:  # the news of a trade and the new position arrive one after the other
            await asyncio.sleep(min(2, self.settings.broker.timeout_seconds))
            self.take_stock()
            found = self._differences()
        for text in found:
            self.result.problem(text, books=True)

    def _differences(self) -> list[str]:
        found = []
        with self.sessions() as session:
            held = _held(session, self.today, self.now)
            for ticker in session.scalars(select(Order.ticker).where(Order.venue == VENUE).distinct().order_by(Order.ticker)):
                if self._unbooked(session, ticker):
                    found.append(f"The fee of a trade in {ticker} isn't known yet.")
                    continue
                ours, theirs = held[ticker].quantity if ticker in held else 0, self.shares(ticker)
                if theirs < 0 or (ticker in held and abs(ours - theirs) > 1e-6):
                    found.append(
                        f"Your practice account shows {theirs:g} shares of {ticker}, but {ours:g} were expected. If shares were "
                        f"sold or bought while this computer was off, run `desk practice-record {ticker} sell` with the shares "
                        "and price from its trades. After a stock split, run `desk collect massive_splits`.")
        return found

    # Acting

    def _place(self, contract: Stock, order) -> Trade:
        """The only place that sends an order."""
        if order.account != practice_account(self.ib.managedAccounts()) or order.account != self.account:
            raise Unreachable("The signed-in account changed. Nothing more was sent.")
        return self.ib.placeOrder(contract, order)

    async def _answers(self, trades: Sequence[Trade], *, done: bool = False) -> bool:
        """Wait until the broker has taken or refused the orders, or ended them."""
        def answered(t: Trade) -> bool:
            return t.isDone() or (not done and t.orderStatus.status not in ("PendingSubmit", "ApiPending"))
        for _ in range(int(self.settings.broker.timeout_seconds / .1)):
            if all(map(answered, trades)):
                return True
            await asyncio.sleep(.1)
        return all(map(answered, trades))

    async def _contract(self, ticker: str) -> Stock | None:
        contract, = await self.ib.qualifyContractsAsync(Stock(_symbol(ticker), "SMART", "USD"))
        return contract

    async def _cancel(self, trades: list[Trade]) -> bool:
        for t in trades:
            self.ib.cancelOrder(t.order)
        return await self._answers(trades, done=True)

    async def cancel(self) -> None:
        """Buys that we withdrew, for example by the kill switch, and stops that protect nothing any more."""
        with self.sessions() as session:
            withdrawn = [o.client_order_id for o in session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "entry", Order.status == "cancelled"))]
            held = {_reference(p.entry) for p in _held(session, self.today, self.now).values()}
            entries = [o.client_order_id for o in session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "entry", Order.status != "open"))
                       if not self._unbooked(session, o.ticker)]
        for name in withdrawn:
            if not await self._cancel(self.trades(name, active=True)):
                self.result.problem(f"{NAME} hasn't confirmed that the order {name} is cancelled.")
        for name in entries:
            if name + STOP not in held and not self.trades(name, active=True):
                await self._cancel(self.trades(name + STOP, active=True))

    async def sell(self) -> None:
        with self.sessions() as session:
            due = list(session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "exit", Order.status == "open", Order.day <= self.today).order_by(Order.id)))
        for order in due:
            if self.trades(order.client_order_id, active=True):
                continue
            ended = self.trades(order.client_order_id, active=False)
            if why := next(filter(None, map(_why, ended)), None):
                self.result.problem(f"{NAME} refused to sell {order.ticker}: {why}. Its stop stays, and it is tried again "
                                    "on the next trading day.")
                continue
            if len(ended) >= MOST_TRIES or (contract := await self._contract(order.ticker)) is None:
                self.result.problem(f"{order.ticker} could not be sold. Look at it in {NAME}.")
                continue
            with self.sessions() as session:
                entry = session.get_one(Order, order.entry_id)
            # The stop goes first, or both could sell.
            if not await self._cancel(self.trades(_reference(entry), active=True)):
                self.result.problem(f"The stop of {order.ticker} isn't cancelled yet, so its sale waits.")
                continue
            self.take_stock()
            with self.sessions.begin() as session:
                held = _held(session, self.today, self.now).get(order.ticker)
                shares = math.floor(min(held.quantity if held else 0, self.shares(order.ticker)) + 1e-6)
                if shares < 1:
                    continue
                session.get_one(Order, order.id).sent_at = self.now
            sent = self._place(contract, MarketOrder("SELL", shares, tif="DAY", orderRef=order.client_order_id, account=self.account))
            await self._answers([sent])
            if why := _why(sent):
                self.result.problem(f"{NAME} refused to sell {order.ticker}: {why}. Its stop stays, and it is tried again "
                                    "on the next trading day.")

    async def buy(self) -> None:
        with self.sessions() as session:
            due = list(session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "entry", Order.status == "open", Order.day == self.today).order_by(Order.id)))
        due = [o for o in due if not self.trades(o.client_order_id, active=True)]
        if due:
            await self.compare()
        for order in due:
            if self.result.problems:
                self.result.problem("New buys wait until this is solved.")
                return
            contract = await self._contract(order.ticker)
            refusal = (f"{NAME} doesn't know this stock" if contract is None else
                       "Your practice account already holds it" if self.shares(order.ticker) else None)
            with self.sessions.begin() as session:
                row = session.get_one(Order, order.id)
                if row.status != "open":  # cancelled in the app a moment ago
                    continue
                if refusal:
                    row.status, row.note = "cancelled", refusal
                    self.result.notes.append(f"Not bought: {order.ticker}. {refusal}")
                    continue
                row.sent_at = self.now
            # Nothing reaches the market before the stop, whose transmit flag releases both.
            number = self.ib.client.getReqId()
            buy = LimitOrder("BUY", int(order.quantity), order.limit_price, orderId=number, tif="DAY", transmit=False,
                             orderRef=order.client_order_id, account=self.account)
            stop = StopOrder("SELL", int(order.quantity), order.stop_price, parentId=number, tif="GTC", transmit=True,
                             orderRef=_reference(order), account=self.account)
            await self._answers([self._place(contract, buy), self._place(contract, stop)])

    async def protect(self) -> None:
        """Every position has a working stop for the shares that are there, also after a part fill or a split."""
        self.take_stock()
        with self.sessions() as session:
            held = _held(session, self.today, self.now)
            selling = {o.ticker for o in session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "exit", Order.status == "open"))
                if self.trades(o.client_order_id, active=True)}
        for ticker, position in held.items():
            entry = position.entry
            if ticker in selling or self.trades(entry.client_order_id, active=True):
                continue
            shares, price = math.floor(min(position.quantity, self.shares(ticker)) + 1e-6), price_tick(position.stop)
            if shares < 1:
                continue
            working = self.trades(_reference(entry), active=True)
            if len(working) == 1:
                order = working[0].order
                if float(order.totalQuantity) != shares or abs(float(order.auxPrice) - price) > 1e-6:
                    order.totalQuantity, order.auxPrice, order.transmit = shares, price, True
                    await self._answers([self._place(working[0].contract, order)])
                continue
            if working or len(self.trades(_reference(entry), active=False)) >= 2 * MOST_TRIES:
                self.result.problem(f"{ticker} has {'more than one stop' if working else 'no working stop'}. Look at it in {NAME}.")
                continue
            contract = await self._contract(ticker)
            if contract is None:
                self.result.problem(f"{ticker} has no stop, because {NAME} doesn't know the stock any more.")
                continue
            sent = self._place(contract, StopOrder("SELL", shares, price, tif="GTC", orderRef=_reference(entry), account=self.account))
            await self._answers([sent])
            if why := _why(sent):
                self.result.problem(f"{ticker} has no stop: {why}")

    def record(self) -> Round:
        with self.sessions.begin() as session:
            before = latest_check(session)
            known = {p["text"] for p in before.problems} if before else set()
            self.result.new_problems = [p["text"] for p in self.result.problems if p["text"] not in known]
            session.add(BrokerCheck(at=self.now, account=self.account[-3:], problems=self.result.problems))
        return self.result


def _symbol(ticker: str) -> str:
    return ticker.replace(".", " ")  # BRK.B is BRK B there


# --- by hand


def record_trade(sessions: sessionmaker[Session], ticker: str, side: str, shares: float, price: float, cost: float,
                 day: date, now: datetime | None = None) -> str:
    """Book what the owner read off the broker's list of trades, when it can't be fetched any more."""
    now = now or datetime.now(UTC)
    today = now.astimezone(NEW_YORK).date()
    if day > today:
        raise PracticeError("that day is in the future")
    with sessions.begin() as session:
        if side == "buy":
            order = session.scalars(select(Order).where(
                Order.venue == VENUE, Order.kind == "entry", Order.ticker == ticker, Order.status == "open",
                Order.sent_at.is_not(None)).order_by(Order.id.desc()).limit(1)).first()
            if order is None:
                raise PracticeError(f"no order for {ticker} is waiting for an answer")
            if shares > order.quantity:
                raise PracticeError(f"only {order.quantity:g} shares were ordered")
            if shares == 0:
                order.status = "expired"
                return f"The order for {ticker} is marked as not filled."
            order.status, day = "done", order.day
        else:
            held = _held(session, today, now).get(ticker)
            if held is None or not 0 < shares <= held.quantity + 1e-6:
                raise PracticeError(f"{held.quantity if held else 0:g} shares of {ticker} are held")
            if day < held.bought_on:
                raise PracticeError(f"{ticker} was bought later, on {held.bought_on}")
            name = f"{day:%Y%m%d}-{ticker}-stop"
            order = session.scalar(select(Order).where(Order.client_order_id == name))
            if order is None:
                order = Order(client_order_id=name, mode="paper", venue=VENUE, thesis_id=held.entry.thesis_id, entry_id=held.entry.id,
                              ticker=ticker, kind="stop", day=day, quantity=shares, small_risky=held.entry.small_risky,
                              reason="entered by you", status="done", sent_at=now, created_at=now)
                session.add(order)
                session.flush()
        if price <= 0 or cost < 0:
            raise PracticeError("give the price of one share, and the fee")
        if session.scalar(select(Fill.id).where(Fill.order_id == order.id, Fill.day == day)):
            raise PracticeError(f"a trade of {ticker} on {day} is already booked")
        session.add(BrokerExecution(exec_id=f"owner-{order.id}-{day}", revision="", order_id=order.id, day=day,
                                    quantity=shares, price=price, commission=cost, seen_at=now))
        session.add(Fill(order_id=order.id, day=day, quantity=shares, price=price, cost=cost, created_at=now))
    return f"Booked: {side} {shares:g} {ticker} at ${price:,.4g} on {day}."
