from dataclasses import replace

import pytest

from tradingdesk.risk import Account, Holding, Idea, Market, decide_buy

IDEA = Idea("ACME", 1, "bullish", "fundamental", "pass", 0.6)
ACCOUNT = Account(equity=100_000, cash=100_000, holdings=(), new_today=0, halts=())
MARKET = Market(close=100, atr=2, dollar_volume=1e9, market_value=1e10, change_5d=0.0)


def decide(settings, idea=IDEA, account=ACCOUNT, market=MARKET):
    return decide_buy(idea, account, market, settings.limits, settings.trading)


def test_size_risks_half_a_percent_or_less(settings):
    # Limit 101, stop 96: $5 at risk a share, so $500 of risk allows 100 shares, but 5% allows only 49.
    found = decide(settings)
    assert (found.refusals, found.quantity, found.limit_price, found.stop_price) == ([], 49, 101, 96)
    assert found.decided_by == "position size"
    wild = decide(settings, market=replace(MARKET, atr=10))  # $21 at risk a share
    assert (wild.quantity, wild.decided_by) == (23, "risk per trade")
    assert wild.quantity * (wild.limit_price - wild.stop_price) <= 500


@pytest.mark.parametrize("changes, decided_by, most", [
    (dict(holdings=[Holding("B", 1, 12_000)]), "theme exposure", 3_000),
    (dict(holdings=[Holding("B", 2, 58_000)]), "total invested", 2_000),
    (dict(cash=1_000), "cash", 1_000)])
def test_each_cap_can_be_the_smallest(settings, changes, decided_by, most):
    found = decide(settings, account=replace(ACCOUNT, **changes))
    assert found.decided_by == decided_by and most - 101 < found.quantity * 101 <= most


def test_thin_trading_limits_the_order(settings):
    found = decide(settings, market=replace(MARKET, dollar_volume=100_000))
    assert found.decided_by == "trading volume" and found.quantity == 9


@pytest.mark.parametrize("market", [
    replace(MARKET, market_value=2e8), replace(MARKET, market_value=None), replace(MARKET, close=4, atr=0.1)])
def test_small_or_unknown_companies_get_one_percent(settings, market):
    found = decide(settings, market=market)
    assert found.small_risky and 900 < found.quantity * found.limit_price <= 1000


@pytest.mark.parametrize("idea, account, market, why", [
    ({"stance": "bearish"}, {}, {}, "bullish"), ({"verdict": "reject"}, {}, {}, "rejected"),
    ({"verdict": None, "skeptic_probability": None}, {}, {}, "not reviewed"),
    ({"skeptic_probability": 0.5}, {}, {}, "even odds"),
    ({}, {"holdings": [Holding("ACME", 1, 1)]}, {}, "already held"), ({}, {"new_today": 3}, {}, "3 new positions"),
    ({}, {"halts": ["kill switch: x"]}, {}, "kill switch"), ({}, {"equity": 0}, {}, "empty"),
    ({"trade_type": "sentiment"}, {}, {"change_5d": 0.51}, "too late"), ({}, {}, {"close": None}, "no recent price"),
    ({}, {}, {"atr": None}, "daily range"), ({}, {}, {"atr": float("nan")}, "daily range"),
    ({}, {}, {"atr": 60}, "place a stop"), ({}, {"cash": 80}, {}, "cash limit"),
    ({}, {"holdings": [Holding("B", 2, 70_000)]}, {}, "leaves \\$0")])
def test_refusals(settings, idea, account, market, why):
    found = decide(settings, replace(IDEA, **idea), replace(ACCOUNT, **account), replace(MARKET, **market))
    assert found.quantity == 0
    with pytest.raises(AssertionError, match=why):
        raise AssertionError("; ".join(found.refusals))


def test_every_reason_is_given_and_a_big_gain_is_fine_for_other_types(settings):
    found = decide(settings, replace(IDEA, stance="bearish", verdict="reject"), replace(ACCOUNT, new_today=3))
    assert len(found.refusals) == 3
    assert decide(settings, market=replace(MARKET, change_5d=0.9)).quantity == 49


def test_no_order_can_pass_a_limit(settings):
    import random
    rng, limits = random.Random(1), settings.limits
    for _ in range(3000):
        account = Account(rng.uniform(100, 1e6), rng.uniform(0, 1e6), [Holding("B", rng.choice([1, 2]), rng.uniform(0, 5e5))],
                          0, ())
        market = Market(10 ** rng.uniform(-1, 3.5), 10 ** rng.uniform(-2, 2), 10 ** rng.uniform(3, 10),
                        10 ** rng.uniform(7, 12), 0.0)
        d = decide(settings, account=account, market=market)
        value, e, held = d.quantity * d.limit_price, account.equity, account.holdings[0]
        if not d.quantity:
            assert d.refusals
            continue
        assert d.quantity * (d.limit_price - d.stop_price) <= e * limits.risk_per_trade_pct / 100 + 1e-6
        assert value <= e * (1 if d.small_risky else 5) / 100 + 1e-6 and value < account.cash
        assert value + held.value <= e * 0.6 + 1e-6 and value + (held.theme_id == 1) * held.value <= e * 0.15 + 1e-6
        assert value <= market.dollar_volume / 100 + 1e-6 and 0 < d.stop_price < d.limit_price
