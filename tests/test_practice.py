"""Practice orders at Interactive Brokers, against a stand-in that keeps orders and positions between connections."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from conftest import T0
from ib_async import CommissionReport, Execution, Fill as Traded, OrderStatus, Position as Holding, Stock, Trade, TradeLogEntry
from sqlalchemy import select
from test_chains import rows, world  # noqa: F401
from test_app import open_app
from test_ask import press
from test_trading import DAY, bar, desk, forecast, held, manager, morning, proposal, split  # noqa: F401

from deskapp import main
from tradingdesk import practice
from tradingdesk.collectors.base import new_york
from tradingdesk.daily import _no_trading
from tradingdesk.paper import NeedsOwner, cash, positions, pull_kill_switch, sale, settle
from tradingdesk.tables import AccountDay, BrokerCheck, BrokerExecution, Fill, Order
from tradingdesk.trading import TradeError, trade

FRIDAY = date(2026, 12, 18)


class Broker:
    """Interactive Brokers itself. `IB` below is one connection to it."""

    def __init__(self):
        self.account, self.port, self.refuse, self.hang = "DU1234567", 7497, {}, False
        self.trades, self.fills, self.paid = [], [], {}
        self.shares, self.number, self.connections = defaultdict(float), 100, []

    def working(self):
        return [t for t in self.trades if not t.isDone()]

    def find(self, kind):
        return next(t for t in reversed(self.trades) if t.order.orderType == kind)

    def fill(self, trade, price, when, shares=None, commission=1.0, revision="01", key=None):
        order = trade.order
        shares = shares or float(order.totalQuantity)
        self.shares[trade.contract.symbol] += shares if order.action == "BUY" else -shares
        self.paid[trade.contract.symbol] = price
        e = Execution(execId=f"{key or f'0000.{len(self.fills)}'}.{revision}", time=when, acctNumber=self.account, shares=Decimal(str(shares)),
                      price=Decimal(str(price)), orderRef=order.orderRef, side="BOT" if order.action == "BUY" else "SLD")
        report = CommissionReport() if commission is None else CommissionReport(execId=e.execId, commissionAndFees=Decimal(str(commission)), currency="USD")
        self.fills.append(Traded(trade.contract, e, report, when))
        if shares == float(order.totalQuantity):
            trade.orderStatus.status = "Filled"

    def next_day(self):
        """Yesterday's trades are no longer shown, and day orders are gone."""
        for t in self.working():
            if t.order.tif == "DAY":
                self.end(t)
        self.trades, self.fills = self.working(), []

    def end(self, trade, status="Cancelled", message=None):
        trade.orderStatus.status = status
        if message:
            trade.log.append(TradeLogEntry(T0, status, f"Error 201, reqId 7: {message}", 201))
        for child in self.working():
            if child.order.parentId == trade.order.orderId and not any(f.execution.orderRef == trade.order.orderRef for f in self.fills):
                child.orderStatus.status = "Cancelled"


@pytest.fixture
def broker(settings):
    settings.broker.timeout_seconds = .2
    found = Broker()

    class IB:
        def __init__(self):
            self.client = SimpleNamespace(getReqId=self._number)

        def _number(self):
            found.number += 1
            return found.number

        async def connectAsync(self, host, port, **options):
            found.connections.append(port)
            assert options["raiseSyncErrors"] and options["clientId"] == 32
            if port != found.port:
                raise ConnectionRefusedError
            if found.hang:
                raise TimeoutError

        def disconnect(self): pass
        def managedAccounts(self): return [found.account]
        def trades(self): return list(found.trades)
        def fills(self): return list(found.fills)

        def positions(self, account):
            return [Holding(account, Stock(s, "", "USD"), Decimal(str(n)), found.paid.get(s, 10)) for s, n in found.shares.items() if n]

        async def qualifyContractsAsync(self, contract):
            return [None if contract.symbol == found.refuse.get("unknown") else contract]

        def placeOrder(self, contract, order):
            order.orderId = order.orderId or self._number()
            old = next((t for t in found.trades if t.order is order), None)
            if old:
                return old
            new = Trade(contract, order, OrderStatus(status="PreSubmitted"), [], [])
            found.trades.append(new)
            if why := found.refuse.get(order.orderType):
                found.end(new, message=why)
            return new

        def cancelOrder(self, order):
            found.end(next(t for t in found.trades if t.order is order))

    found.make = IB
    return found


@pytest.fixture
def linked(desk, settings, broker):  # noqa: F811
    assert practice.turn_on(desk, settings.broker, broker.make) == "567"
    return desk


def look(sessions, settings, broker, now):
    return practice.run(sessions, settings, now, broker.make)


def order_one(sessions, settings, broker, now=T0, **changes):
    forecast(sessions)
    return trade(sessions, settings, manager(proposal()), "paper", as_of=now,
                 practice_round=lambda: look(sessions, settings, broker, now)).decisions[0][2]


@pytest.fixture
def holding(linked, settings, broker):
    """COIL was bought at the broker on DAY, and the day is closed in our books."""
    order_one(linked, settings, broker)
    broker.fill(broker.find("LMT"), 50, new_york(DAY, 9, 31))
    bar(linked, DAY, 50, 51, 49.9, 50.5)
    look(linked, settings, broker, new_york(DAY, 16, 20))
    settle(linked, settings, morning(DAY))
    broker.next_day()
    return linked


# --- only ever a practice account


@pytest.mark.parametrize("account", ["U1234567", "", "DF1234567", "XDU123"])
def test_a_real_account_is_refused(desk, settings, broker, account):  # noqa: F811
    broker.account = account
    with pytest.raises(NeedsOwner, match="isn't a single practice account"):
        practice.turn_on(desk, settings.broker, broker.make)
    with desk() as s:
        assert not practice.is_on(s)


def test_an_account_that_changes_midway_gets_nothing(linked, settings, broker, monkeypatch):
    monkeypatch.setattr(broker.make, "qualifyContractsAsync", lambda self, c: switch(broker, c))

    async def switch(broker, contract):
        broker.account = "U1234567"
        return [contract]
    with pytest.raises(NeedsOwner):
        order_one(linked, settings, broker)
    assert broker.trades == []


@pytest.mark.parametrize("port", [7496, 4001])
def test_ports_of_real_accounts_are_refused(settings, port):
    with pytest.raises(ValueError, match="real accounts"):
        type(settings.broker).model_validate(settings.broker.model_dump() | {"practice_ports": [port]})


def test_it_stays_off_when_nothing_answers(desk, settings, broker):  # noqa: F811
    broker.port = 1
    with pytest.raises(NeedsOwner, match="Nothing answered"):
        practice.turn_on(desk, settings.broker, broker.make)
    broker.port, broker.hang = 7497, True
    with pytest.raises(NeedsOwner, match="not in full"):
        practice.turn_on(desk, settings.broker, broker.make)
    assert broker.connections == [7497, 4002] * 2


def test_turning_it_on_makes_the_daily_run_trade(linked, settings):
    assert _no_trading(linked, settings, new_york(DAY, 8)) is None
    practice.turn_off(linked)
    assert "Turned off" in _no_trading(linked, settings, new_york(DAY, 8))


# --- buying


def test_a_buy_goes_out_once_with_its_stop(linked, settings, broker):
    order = order_one(linked, settings, broker)
    buy, stop = broker.trades
    assert (buy.order.action, buy.order.orderType, float(buy.order.lmtPrice), buy.order.tif) == ("BUY", "LMT", order.limit_price, "DAY")
    assert (stop.order.action, stop.order.orderType, float(stop.order.auxPrice), stop.order.tif) == ("SELL", "STP", order.stop_price, "GTC")
    assert stop.order.parentId == buy.order.orderId and (buy.order.transmit, stop.order.transmit) == (False, True)
    assert {float(t.order.totalQuantity) for t in broker.trades} == {order.quantity}
    assert {t.order.account for t in broker.trades} == {"DU1234567"}
    look(linked, settings, broker, T0 + timedelta(minutes=5))
    assert len(broker.trades) == 2 and rows(linked, Order)[0].status == "open"


def test_the_account_follows_the_brokers_price_and_fee(holding):
    fill, = rows(holding, Fill)
    assert (fill.day, fill.price, fill.cost) == (DAY, 50, 1)
    day = rows(holding, AccountDay)[-1]
    assert day.cash == pytest.approx(100_000 - fill.quantity * 50 - 1)
    assert day.equity == pytest.approx(day.cash + fill.quantity * 50.5)


def test_an_order_for_tomorrow_waits(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.trades.clear()
    with linked.begin() as s:
        s.scalars(select(Order)).one().day = FRIDAY
    look(linked, settings, broker, new_york(DAY, 7))
    assert broker.trades == []
    look(linked, settings, broker, new_york(FRIDAY, 6))
    assert len(broker.trades) == 2


@pytest.mark.parametrize("refused, note", [({"LMT": "no cash available"}, "no cash available"), ({"unknown": "COIL"}, "doesn't know")])
def test_a_refused_buy_says_why(linked, settings, broker, refused, note):
    broker.refuse = refused
    order_one(linked, settings, broker)
    order, = rows(linked, Order)
    assert order.status == "cancelled" and note in order.note and rows(linked, Fill) == []
    look(linked, settings, broker, T0 + timedelta(minutes=5))
    assert broker.working() == []


def test_a_stock_the_owner_holds_by_hand_is_left_alone(linked, settings, broker):
    broker.shares["COIL"] = 5
    order_one(linked, settings, broker)
    assert broker.trades == [] and "already holds" in rows(linked, Order)[0].note


def test_an_unfilled_buy_expires(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.end(broker.find("LMT"))
    look(linked, settings, broker, new_york(DAY, 16, 20))
    assert rows(linked, Order)[0].status == "expired" and broker.working() == []


def test_an_order_that_missed_its_day_is_never_sent(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.trades.clear()
    with linked.begin() as s:
        s.scalars(select(Order)).one().sent_at = None
    look(linked, settings, broker, new_york(FRIDAY, 7))
    assert broker.trades == [] and rows(linked, Order)[0].status == "expired"


def test_nothing_is_decided_without_the_account(linked, settings, broker):
    broker.hang = True
    with pytest.raises(NeedsOwner):
        order_one(linked, settings, broker)
    assert rows(linked, Order) == []


def test_a_crash_before_sending_is_made_good(linked, settings, broker, monkeypatch):
    monkeypatch.setattr(broker.make, "placeOrder", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        order_one(linked, settings, broker)
    monkeypatch.undo()
    look(linked, settings, broker, T0 + timedelta(minutes=5))
    assert len(broker.working()) == 2


def test_the_kill_switch_cancels_at_the_broker(linked, settings, broker):
    order_one(linked, settings, broker)
    with linked.begin() as s:
        pull_kill_switch(s, "x", T0)
        assert practice.is_due(s, settings, T0)
    look(linked, settings, broker, T0)
    assert broker.working() == [] and rows(linked, Order)[0].status == "cancelled"


def test_a_part_fill_gets_a_stop_of_its_size(linked, settings, broker):
    order_one(linked, settings, broker)
    buy = broker.find("LMT")
    broker.fill(buy, 50, new_york(DAY, 10), shares=10)
    buy.orderStatus.status = "Cancelled"
    look(linked, settings, broker, new_york(DAY, 16, 20))
    stop, = broker.working()
    assert float(stop.order.totalQuantity) == 10 and rows(linked, Order)[0].status == "done"
    assert held(linked, DAY)[0].quantity == 10


def test_a_trade_waits_for_its_fee_and_follows_corrections(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.fill(broker.find("LMT"), 50, new_york(DAY, 10), commission=None, key="a")
    done = look(linked, settings, broker, new_york(DAY, 10, 5))
    assert rows(linked, Fill) == [] and "fee" in done.problems[0]["text"] and len(broker.working()) == 1
    broker.fills.clear()
    broker.shares.clear()
    broker.fill(broker.find("LMT"), 49, new_york(DAY, 10), commission=2, revision="02", key="a")
    assert look(linked, settings, broker, new_york(DAY, 10, 10)).problems == []
    fill, = rows(linked, Fill)
    assert (fill.price, fill.cost) == (49, 2) and len(rows(linked, BrokerExecution)) == 1


# --- selling


def test_a_stop_hit_at_the_broker_closes_the_position(holding, settings, broker):
    broker.fill(broker.find("STP"), 46.9, new_york(FRIDAY, 11))
    done = look(holding, settings, broker, new_york(FRIDAY, 11, 5))
    assert "its stop was reached" in done.notes[0] and done.problems == [] and held(holding, FRIDAY) == []
    assert [o.kind for o in rows(holding, Order)] == ["entry", "stop"]


def test_our_own_prices_never_trigger_its_stop(holding, settings, broker):
    look(holding, settings, broker, new_york(FRIDAY, 16, 20))
    bar(holding, FRIDAY, 50, low=20)
    settle(holding, settings, morning(FRIDAY))
    assert len(held(holding, FRIDAY)) == 1


def sell(sessions, settings, broker, now):
    return trade(sessions, settings, manager(proposal(action="sell")), "paper", as_of=now,
                 practice_round=lambda: look(sessions, settings, broker, now)).decisions[0][2]


def test_a_sale_replaces_the_stop(holding, settings, broker):
    sell(holding, settings, broker, morning(DAY))
    sale, = broker.working()
    assert (sale.order.action, sale.order.orderType) == ("SELL", "MKT")
    look(holding, settings, broker, new_york(FRIDAY, 9))
    assert broker.working() == [sale]
    broker.fill(sale, 52, new_york(FRIDAY, 9, 30))
    assert look(holding, settings, broker, new_york(FRIDAY, 9, 35)).problems == []
    assert broker.working() == [] and held(holding, FRIDAY) == []
    assert [o.status for o in rows(holding, Order)] == ["done", "done"]


def test_a_refused_sale_puts_the_stop_back(holding, settings, broker):
    broker.refuse = {"MKT": "not allowed"}
    sell(holding, settings, broker, morning(DAY))
    stop, = broker.working()
    assert stop.order.orderType == "STP" and "not allowed" in rows(holding, BrokerCheck)[-1].problems[0]["text"]


def test_a_stop_that_was_faster_ends_the_sale(holding, settings, broker):
    stop = broker.find("STP")
    with holding.begin() as s:
        s.add(sale(positions(s, DAY, morning(DAY))[0], "exit", FRIDAY, "its time is up", morning(DAY)))
    broker.fill(stop, 47, new_york(FRIDAY, 9, 30))
    look(holding, settings, broker, new_york(FRIDAY, 9, 31))
    assert broker.working() == [] and broker.shares["COIL"] == 0
    assert {o.kind: o.status for o in rows(holding, Order)} == {"entry": "done", "exit": "cancelled", "stop": "done"}


def test_a_lost_stop_is_replaced(holding, settings, broker):
    broker.end(broker.find("STP"))
    look(holding, settings, broker, new_york(FRIDAY, 10))
    stop, = broker.working()
    assert float(stop.order.totalQuantity) == broker.shares["COIL"] and float(stop.order.auxPrice) == rows(holding, Order)[0].stop_price


def test_a_split_changes_the_stop(holding, settings, broker):
    before = float(broker.find("STP").order.auxPrice)
    split(holding, FRIDAY, 2)
    broker.shares["COIL"] *= 2
    assert look(holding, settings, broker, new_york(FRIDAY, 10)).problems == []
    stop, = broker.working()
    assert float(stop.order.totalQuantity) == broker.shares["COIL"] and float(stop.order.auxPrice) == pytest.approx(before / 2, abs=.01)


# --- when this computer was off


def test_a_buy_seen_a_day_late_is_booked_from_the_position(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.fill(broker.find("LMT"), 50.03, new_york(DAY, 9, 31))
    broker.next_day()
    assert look(linked, settings, broker, new_york(FRIDAY, 6, 30)).problems == []
    fill, = rows(linked, Fill)
    assert (fill.day, fill.price, fill.cost) == (DAY, pytest.approx(50.03), 0) and len(broker.working()) == 1
    bar(linked, DAY, 50)
    assert settle(linked, settings, morning(DAY)).days == [DAY]


def test_what_cannot_be_known_is_asked_and_stops_trading(linked, settings, broker):
    order_one(linked, settings, broker)
    broker.trades.clear()
    done = look(linked, settings, broker, new_york(FRIDAY, 6, 30))
    assert "can't be seen any more" in done.problems[0]["text"]
    bar(linked, DAY, 50)
    with pytest.raises(NeedsOwner, match="practice-record COIL buy"):
        settle(linked, settings, morning(DAY))
    practice.record_trade(linked, "COIL", "buy", 0, 0, 0, FRIDAY, now=morning(DAY))
    assert look(linked, settings, broker, morning(DAY)).problems == []
    assert settle(linked, settings, morning(DAY)).days == [DAY]


def test_a_sale_nobody_saw_is_entered_by_hand(holding, settings, broker):
    broker.trades.clear()
    broker.shares.clear()
    done = look(holding, settings, broker, new_york(FRIDAY, 17))
    assert "shows 0 shares of COIL" in done.new_problems[0]
    assert look(holding, settings, broker, new_york(FRIDAY, 17, 5)).new_problems == []  # told once
    shares = held(holding, FRIDAY)[0].quantity
    with pytest.raises(practice.PracticeError, match="are held"):
        practice.record_trade(holding, "COIL", "sell", shares + 1, 47, 1, FRIDAY, now=morning(FRIDAY))
    practice.record_trade(holding, "COIL", "sell", shares, 47, 1, FRIDAY, now=morning(FRIDAY))
    assert look(holding, settings, broker, morning(FRIDAY)).problems == [] and held(holding, FRIDAY) == []


def test_a_day_is_closed_only_after_a_look_at_the_account(linked, settings, broker):
    order_one(linked, settings, broker)
    bar(linked, DAY, 50)
    with pytest.raises(NeedsOwner, match="hasn't been looked at"):
        settle(linked, settings, morning(DAY))


def test_trades_of_the_next_day_stay_out_of_the_day_before(holding, settings, broker):
    broker.fill(broker.find("STP"), 47, new_york(FRIDAY, 11))
    look(holding, settings, broker, new_york(FRIDAY, 16, 20))
    with holding() as s:
        assert cash(s, DAY) < cash(s)


# --- the background job


def test_it_looks_only_when_something_is_there(holding, settings, broker):
    with holding() as s:
        assert practice.is_due(s, settings, new_york(FRIDAY, 10)) and not practice.is_due(s, settings, new_york(FRIDAY, 3))
        assert not practice.is_due(s, settings, new_york(date(2026, 12, 19), 10))  # a Saturday
        assert practice.is_due(s, settings, new_york(FRIDAY, 17))
    look(holding, settings, broker, new_york(FRIDAY, 17))
    with holding() as s:
        assert not practice.is_due(s, settings, new_york(FRIDAY, 17, 5))


def test_a_closed_program_is_mentioned_once_a_day(holding, settings, broker):
    broker.port, told = 1, []
    for minute in (0, 5):
        with pytest.raises(practice.Unreachable):
            practice.watch(holding, settings, new_york(FRIDAY, 10, minute), told.append, broker.make)
    assert len(told) == 1 and "can't reach" in told[0]


def test_an_unexpected_error_is_told(holding, settings, broker, monkeypatch):
    monkeypatch.setattr(broker.make, "trades", lambda self: 1 / 0)
    told = []
    with pytest.raises(ZeroDivisionError):
        practice.watch(holding, settings, new_york(FRIDAY, 10), told.append, broker.make)
    assert "ZeroDivisionError" in told[0]


def test_turning_it_off_withdraws_waiting_buys(linked, settings, broker):
    order_one(linked, settings, broker)
    practice.turn_off(linked)
    look(linked, settings, broker, T0)
    assert broker.working() == [] and rows(linked, Order)[0].status == "cancelled"


def test_positions_are_looked_after_when_it_is_off(holding, settings, broker):
    practice.turn_off(holding)
    with holding() as s:
        assert practice.is_used(s, new_york(FRIDAY, 10))
    sell(holding, settings, broker, morning(DAY))
    assert broker.find("MKT")


def test_a_replay_never_reaches_the_broker(linked, settings):
    with pytest.raises(TradeError, match="can't be replayed"):
        trade(linked, settings, manager(), "paper", as_of=T0)


# --- the app


def test_the_app_turns_it_on_and_shows_problems(desk, settings, broker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(practice, "turn_on", lambda s, c, real=practice.turn_on: real(s, c, broker.make))
    app = open_app(desk, settings)
    broker.account = "U1234567"
    refused = press(app, "/broker/practice/on")
    assert refused.status_code == 502 and "single practice account" in refused.text and "Practice orders are off" in refused.text
    broker.account = "DU1234567"
    assert press(app, "/broker/practice/on").status_code == 303 and "Practice orders are on" in app.get("/broker").text
    broker.refuse = {"LMT": "no cash available"}
    order_one(desk, settings, broker)
    with desk.begin() as s:
        s.add(BrokerCheck(at=T0, account="567", problems=[{"text": "COIL has no stop", "books": False}]))
    page = app.get("/portfolio").text
    assert "no cash available" in page and "COIL has no stop" in page and "DU1234567" not in page
    assert press(app, "/broker/practice/off").status_code == 303 and "Practice orders are off" in app.get("/broker").text


def test_the_app_cannot_order():
    for file in main.HERE.glob("*.py"):
        source = file.read_text()
        assert not any(word in source for word in ("placeOrder", "practice.run(", "executor.run(", "practice.watch(", "_place(")), file.name
