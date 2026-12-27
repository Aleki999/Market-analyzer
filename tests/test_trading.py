import json
from datetime import date, timedelta

import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import select, update
from test_chains import add_theme, claim, rows, shown, trade as bars, wobble, world  # noqa: F401

from tradingdesk.agents import AgentFailed
from tradingdesk.calendar import last_trading_day, next_trading_day, order_day
from tradingdesk.collectors.base import new_york
from tradingdesk.paper import PaperError, cash, only_one, positions, pull_kill_switch, reset_kill_switch, settle
from tradingdesk.tables import (
    AccountDay, Bar, CollectorRun, Fill, Halt, Observation, Order, Proposal, RiskDecision, Thesis, Verdict,
)
from tradingdesk.trading import TradeError, trade, usable_forecasts

DAY = date(2026, 12, 17)  # the first day orders are for, a Thursday
LAST = 50 * 1.01  # the close before it


def proposal(thesis_id=1, ticker="COIL", action="buy", priority=1, **changes):
    return {"thesis_id": thesis_id, "ticker": ticker, "action": action, "priority": priority, "rationale": "Why.",
            "claims": []} | changes


def manager(*proposals):
    return FakeClaude(reply(json.dumps({"proposals": list(proposals)})))


def forecast(sessions, ticker="COIL", stance="bullish", verdict="pass", at=T0 - timedelta(minutes=5), **changes):
    with sessions.begin() as s:
        t = Thesis(**dict(run_id=1, theme_id=1, ticker=ticker, stance=stance, trade_type="fundamental", probability=0.6,
                          benchmark="XLI", horizon_days=20, summary="", catalysts=[], counterargument="",
                          invalidation="", crowding_risk="low", claims=[claim()], created_at=at) | changes)
        s.add(t)
        s.flush()
        if verdict:
            s.add(Verdict(run_id=1, thesis_id=t.id, verdict=verdict, adjusted_probability=0.58, reasons=[],
                          failed_claims=[], created_at=at))
        return t.id


def bar(sessions, day, open, high=None, low=None, close=None, symbol="COIL", volume=1_000_000):
    """One day's prices. SPY is flat."""
    close = open if close is None else close
    with sessions.begin() as s:
        for name, o, h, lo, c in ((symbol, open, high or max(open, close), low or min(open, close), close),
                                  ("SPY", 100, 100, 100, 100)):
            if s.scalar(select(Bar.id).where(Bar.symbol == name, Bar.start == new_york(day))) is None:
                s.add(Bar(symbol=name, timeframe="1Day", feed="US", start=new_york(day), open=o, high=h, low=lo,
                          close=c, volume=volume, first_seen_at=new_york(day, 20, 15)))


def morning(day):
    """07:00 in New York on the next trading day."""
    return new_york(day, 7) + timedelta(days=1)


@pytest.fixture
def desk(world, settings):  # noqa: F811
    settings.account.paper_equity_usd = 100_000
    add_theme(world)
    bars(world, "SPY", [100.0] * 60)
    bars(world, "COIL", wobble(50), shares=100_000_000)
    bars(world, "SHTM", wobble(50), shares=100_000_000)
    return world


@pytest.fixture
def bought(desk, settings):
    """COIL is held since DAY, bought at the opening."""
    forecast(desk)
    order = trade(desk, settings, manager(proposal()), "paper", as_of=T0).decisions[0][2]
    bar(desk, DAY, 50, 51, 49.9, 50.5)
    settle(desk, settings, morning(DAY))
    assert [f.quantity for f in rows(desk, Fill)] == [order.quantity]
    return desk


def held(sessions, day):
    with sessions() as s:
        return positions(s, day, morning(day))


# --- the calendar


def test_orders_are_for_the_next_opening(settings):
    assert order_day(settings, new_york(DAY, 9, 29)) == DAY
    assert order_day(settings, new_york(DAY, 9, 30)) == date(2026, 12, 18)
    assert next_trading_day(settings, date(2026, 12, 24)) == date(2026, 12, 28)  # Christmas, then a weekend
    assert last_trading_day(settings, date(2027, 1, 4)) == date(2026, 12, 31)
    with pytest.raises(ValueError, match="holidays of 2029"):
        next_trading_day(settings, date(2028, 12, 29))


# --- from proposal to order


def test_a_proposal_becomes_one_order_however_often_it_runs(desk, settings):
    forecast(desk)
    client = manager(proposal())
    first = trade(desk, settings, client, "paper", as_of=T0)
    order, = rows(desk, Order)
    assert (order.client_order_id, order.day, order.status) == ("20261217-COIL-buy", DAY, "open")
    assert order.limit_price == pytest.approx(LAST * 1.01, abs=0.01) and order.max_days == 20
    assert order.quantity * order.limit_price <= 5_000 and first.decisions[0][1].approved
    again = trade(desk, settings, client, "paper", as_of=T0 + timedelta(minutes=5))
    assert len(rows(desk, Order)) == len(client.requests) == 1 and again.decisions[0][2].id == order.id


def test_a_run_that_broke_off_continues_from_the_stored_reply(desk, settings, monkeypatch):
    forecast(desk)
    client = manager(proposal())
    monkeypatch.setattr("tradingdesk.trading._save_proposals", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        trade(desk, settings, client, "paper", as_of=T0)
    monkeypatch.undo()
    trade(desk, settings, client, "paper", as_of=T0 + timedelta(minutes=1))
    assert len(client.requests) == len(rows(desk, Proposal)) == len(rows(desk, Order)) == 1


def test_the_manager_sees_reviews_but_no_amounts(bought, settings):
    forecast(bought, "SHTM", verdict="reject", at=T0)
    newer = forecast(bought, stance="bearish", at=T0)
    client = manager()
    trade(bought, settings, client, "paper", as_of=morning(DAY))
    seen = shown(client)["inputs"]
    assert [t["thesis_id"] for t in seen["new_forecasts"]] == [newer]  # the rejected one is left out
    position, = seen["positions"]
    assert position["ticker"] == "COIL" and position["trading_days_held"] == 0
    assert not {"quantity", "value", "price", "cash", "equity"} & position.keys()
    assert shown(client)["evidence"][0]["id"] == 1


@pytest.mark.parametrize("proposals", [
    [proposal(9)], [proposal(ticker="SHTM")], [proposal(), proposal()]])
def test_an_impossible_reply_places_nothing(desk, settings, proposals):
    forecast(desk)
    with pytest.raises(AgentFailed):
        trade(desk, settings, manager(*proposals), "paper", as_of=T0)
    assert rows(desk, Order) == rows(desk, Proposal) == []


def test_refusals_are_stored_with_reasons(desk, settings):
    forecast(desk)
    settings.limits.max_new_positions_per_day = 0
    _, decision, order = trade(desk, settings, manager(proposal()), "paper", as_of=T0).decisions[0]
    assert order is None and "0 new positions" in rows(desk, RiskDecision)[0].reasons[0] and not decision.approved


def test_orders_of_one_run_count_toward_the_limits(desk, settings):
    a, b = forecast(desk), forecast(desk, "SHTM")
    settings.limits.max_theme_exposure_pct = 6  # both belong to one theme
    done = trade(desk, settings, manager(proposal(a), proposal(b, "SHTM", priority=2)), "paper", as_of=T0).decisions
    first, second = (o.quantity * o.limit_price for _, _, o in done)
    assert first > 4_900 and 900 < second <= 1_100 and first + second <= 6_000


def test_nothing_to_decide_costs_nothing(desk, settings):
    forecast(desk, verdict="reject")
    client = manager()
    assert "nothing to decide" in trade(desk, settings, client, "paper", as_of=T0).note and client.requests == []


@pytest.mark.parametrize("mode", ["approve", "auto"])
def test_other_modes_are_refused(desk, settings, mode):
    with pytest.raises(TradeError, match="no broker"):
        trade(desk, settings, manager(), mode, as_of=T0)


def test_stale_prices_stop_the_run(desk, settings):
    forecast(desk)
    with pytest.raises(TradeError, match="2026-12-17"):  # Friday morning without Thursday's prices
        trade(desk, settings, manager(proposal()), "paper", as_of=T0 + timedelta(days=1))
    bar(desk, date(2026, 12, 18), 50)
    with pytest.raises(PaperError, match="prices for 2026-12-17 are missing"):
        settle(desk, settings, morning(date(2026, 12, 18)))


def test_only_one_run_at_a_time(desk, settings):
    with only_one(desk), pytest.raises(PaperError, match="still running"):
        trade(desk, settings, manager(), "paper", as_of=T0)


# --- fills


def place(sessions, settings):
    forecast(sessions)
    return trade(sessions, settings, manager(proposal()), "paper", as_of=T0).decisions[0][2]


@pytest.mark.parametrize("open, low, price", [
    (50, 49.9, 50 * 1.001),       # at the opening, plus slippage
    (53, 50.9, None), (53, 52, 0)])  # falls to the limit, or never does
def test_a_buy_fills_only_within_its_limit(desk, settings, open, low, price):
    order = place(desk, settings)
    bar(desk, DAY, open, low=low, close=open)
    settle(desk, settings, morning(DAY))
    fills = rows(desk, Fill)
    if price == 0:
        assert fills == [] and rows(desk, Order)[0].status == "expired"
    else:
        assert fills[0].price == pytest.approx(price or order.limit_price)
        with desk() as s:
            assert cash(s) == pytest.approx(100_000 - order.quantity * fills[0].price - 1)
        assert rows(desk, AccountDay)[-1].equity < 100_000 + order.quantity * 5


def test_settling_twice_changes_nothing(bought, settings):
    before = [(f.id, f.quantity) for f in rows(bought, Fill)], len(rows(bought, AccountDay))
    assert settle(bought, settings, morning(DAY)).days == []
    assert ([(f.id, f.quantity) for f in rows(bought, Fill)], len(rows(bought, AccountDay))) == before


def test_a_crash_within_a_day_leaves_no_half_day(desk, settings, monkeypatch):
    place(desk, settings)
    bar(desk, DAY, 50)
    monkeypatch.setattr("tradingdesk.paper._peak", lambda s: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        settle(desk, settings, morning(DAY))
    assert rows(desk, Fill) == [] and rows(desk, Order)[0].status == "open"
    monkeypatch.undo()
    settle(desk, settings, morning(DAY))
    assert len(rows(desk, Fill)) == 1


def test_thin_trading_fills_a_part(desk, settings):
    place(desk, settings)
    bar(desk, DAY, 50, volume=2_050)
    settle(desk, settings, morning(DAY))
    assert [f.quantity for f in rows(desk, Fill)] == [20] and held(desk, DAY)[0].quantity == 20
    assert rows(desk, Order)[0].status == "done"  # a buy is good for one day


def test_a_stop_on_the_day_of_the_purchase_counts(desk, settings):
    order = place(desk, settings)
    bar(desk, DAY, 50, low=order.stop_price - 1, close=52)
    settle(desk, settings, morning(DAY))
    assert held(desk, DAY) == [] and rows(desk, Order)[1].kind == "stop"


@pytest.mark.parametrize("gap", [False, True])
def test_a_stop_sells_at_the_stop_or_at_a_lower_opening(bought, settings, gap):
    stop, friday = held(bought, DAY)[0].stop, date(2026, 12, 18)
    opening = stop - 5 if gap else 50
    bar(bought, friday, opening, low=stop - 6, close=stop - 4)
    settle(bought, settings, morning(friday))
    sale = rows(bought, Fill)[-1]
    assert sale.price == pytest.approx((opening if gap else stop) * 0.999) and held(bought, friday) == []


def test_a_stop_in_thin_trading_goes_on_the_next_day(bought, settings):
    position, friday, monday = held(bought, DAY)[0], date(2026, 12, 18), date(2026, 12, 21)
    bar(bought, friday, 50, low=position.stop - 1, volume=3_000)
    bar(bought, monday, 44)
    settle(bought, settings, morning(monday))
    sales = rows(bought, Fill)[1:]
    assert [f.quantity for f in sales] == [30, position.quantity - 30] and sales[1].price == pytest.approx(44 * 0.999)
    assert held(bought, monday) == [] and {o.status for o in rows(bought, Order)} == {"done"}


def test_a_position_is_sold_when_its_time_is_up(desk, settings):
    forecast(desk, trade_type="sentiment", horizon_days=30)
    order = trade(desk, settings, manager(proposal()), "paper", as_of=T0).decisions[0][2]
    assert order.max_days == 10
    day = DAY
    for _ in range(12):
        bar(desk, day, 50)
        last, day = day, next_trading_day(settings, day)
    settle(desk, settings, morning(last))
    sale = rows(desk, Fill)[-1]
    assert sale.day == date(2027, 1, 5) and "time is up" in rows(desk, Order)[-1].reason  # 10 days, then the opening


def test_the_manager_can_sell_even_when_new_trades_are_blocked(bought, settings):
    with bought.begin() as s:
        pull_kill_switch(s, "x", T0)
    order = trade(bought, settings, manager(proposal(action="sell")), "paper", as_of=morning(DAY)).decisions[0][2]
    assert order.kind == "exit"
    friday = date(2026, 12, 18)
    bar(bought, friday, 52)
    settle(bought, settings, morning(friday))
    assert held(bought, friday) == [] and rows(bought, Fill)[-1].price == pytest.approx(52 * 0.999)


def split(sessions, day, ratio):
    with sessions.begin() as s:
        s.add(Observation(source="massive_splits", series="split", entity="COIL", period_start=day, period_end=day,
                          value=ratio, first_seen_at=new_york(day)))


def test_a_split_changes_shares_and_stop_not_the_account(bought, settings):
    before, friday, monday = held(bought, DAY)[0], date(2026, 12, 18), date(2026, 12, 21)
    split(bought, friday, 10)
    bar(bought, friday, 5.05)
    settle(bought, settings, morning(friday))
    after = held(bought, friday)[0]
    assert (after.quantity, after.stop) == (before.quantity * 10, pytest.approx(before.stop / 10))
    first, last = rows(bought, AccountDay)[-2:]
    assert last.equity == pytest.approx(first.equity)
    bar(bought, monday, 4)
    settle(bought, settings, morning(monday))
    assert rows(bought, Fill)[-1].quantity == before.quantity * 10 and held(bought, monday) == []


def test_an_unexplained_jump_waits_for_the_split_list(bought, settings):
    friday = date(2026, 12, 18)
    bar(bought, friday, 5)
    with pytest.raises(PaperError, match="may be a split"):
        settle(bought, settings, morning(friday))
    assert len(held(bought, friday)) == 1
    with bought.begin() as s:
        s.add(CollectorRun(collector="massive_splits", since=T0, started_at=morning(friday), status="succeeded"))
    settle(bought, settings, morning(friday))
    assert held(bought, friday) == []  # it really crashed


def test_a_stock_that_does_not_trade_is_reported(bought, settings):
    friday = date(2026, 12, 18)
    bar(bought, friday, 1, symbol="OTHER")
    assert "did not trade" in settle(bought, settings, morning(friday)).alerts[0]
    assert held(bought, friday)[0].priced_on == DAY


# --- halts


def test_a_large_loss_stops_new_trades_for_a_day(bought, settings):
    forecast(bought, "SHTM", at=T0)
    with bought.begin() as s:
        s.execute(update(AccountDay).where(AccountDay.day < DAY).values(equity=110_000))
    result = trade(bought, settings, manager(proposal(2, "SHTM")), "paper", as_of=morning(DAY))
    assert result.decisions[0][2] is None and "the account lost" in result.decisions[0][1].reasons[0]


def test_the_kill_switch_stays_until_the_owner_resets_it(bought, settings):
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    with bought.begin() as s:
        s.execute(update(AccountDay).where(AccountDay.day < DAY).values(equity=120_000))
    bar(bought, friday, 50)
    assert "KILL SWITCH" in settle(bought, settings, morning(friday)).alerts[-1]
    assert len(held(bought, friday)) == 1  # it does not sell
    bar(bought, monday, 50)
    settle(bought, settings, morning(monday))
    assert len(rows(bought, Halt)) == 1
    with bought.begin() as s:
        assert reset_kill_switch(s, morning(monday)) == 1
    tuesday = date(2026, 12, 22)
    bar(bought, tuesday, 50)
    assert settle(bought, settings, morning(tuesday)).alerts == []  # the old peak no longer counts


def test_the_kill_switch_cancels_open_buys(desk, settings):
    place(desk, settings)
    with desk.begin() as s:
        assert pull_kill_switch(s, "x", T0) == 1
    bar(desk, DAY, 50)
    settle(desk, settings, morning(DAY))
    assert rows(desk, Fill) == []


def test_only_the_latest_review_of_a_forecast_counts(desk, settings):
    first = forecast(desk, verdict="pass")
    with desk.begin() as s:
        s.add(Verdict(run_id=1, thesis_id=first, verdict="reject", adjusted_probability=0.4, reasons=[],
                      failed_claims=[], created_at=T0))
    with desk() as s:
        assert usable_forecasts(s, settings, T0, set()) == []
        (_, review), = usable_forecasts(s, settings, T0, {"COIL"})
        assert review.verdict == "reject"
        assert usable_forecasts(s, settings, T0 - timedelta(minutes=1), set())[0][1].verdict == "pass"
