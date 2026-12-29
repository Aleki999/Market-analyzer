"""What happens around a company: results, dividends, insiders and large owners."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as Item

import pytest

from deskapp import events
from tradingdesk.budget import NEW_YORK

from test_app import filled, open_app  # noqa: F401


def at(year, month, day, hour=7, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=NEW_YORK).astimezone(UTC)


def test_the_next_results_are_expected_a_year_after_the_same_ones():
    past = events.reports([at(2026, 1, 29, 16, 5), at(2026, 4, 30, 16, 5), at(2026, 5, 4, 9), at(2026, 7, 30, 16, 5), at(2026, 10, 29, 16, 5)])
    assert [p.day.month for p in past] == [10, 7, 4, 1]  # the correction in May is no report of its own
    due = events.next_report(past, date(2026, 12, 28))
    assert (due.day, due.when) == (date(2027, 1, 28), "after") and due.day.weekday() == past[-1].day.weekday()


def test_results_that_came_early_are_not_expected_again():
    past = events.reports([at(2025, 10, 30), at(2026, 1, 29), at(2026, 4, 30), at(2026, 10, 20)])
    assert events.next_report(past, date(2026, 10, 21)).day == date(2027, 1, 28)
    assert events.next_report([], date(2026, 10, 21)) is None
    assert events.next_report(events.reports([at(2020, 1, 1)]), date(2026, 10, 21)) is None


def test_the_reaction_is_the_first_trading_that_knew_the_results():
    closes = [(date(2026, 10, 26), 100), (date(2026, 10, 27), 110), (date(2026, 10, 28), 99)]
    before, after = events.reports([at(2026, 10, 27, 7)]), events.reports([at(2026, 10, 27, 16, 1)])
    assert events.reaction(before[0], closes) == pytest.approx(.1)
    assert events.reaction(after[0], closes) == pytest.approx(-.1)
    assert events.reaction(events.reports([at(2026, 10, 27, 11)])[0], closes) is None
    assert events.reaction(events.reports([at(2026, 10, 26, 7)])[0], closes) is None  # no price from before
    assert events.reaction(after[0], closes[:2]) is None  # the next day isn't over
    assert events.reaction(before[0], [(date(2026, 9, 1), 90), *closes[1:]]) is None  # too long before


def test_dividends_of_a_year_against_the_price():
    def paid(day, amount, currency="USD"):
        return Item(ex_day=day, pay_day=None, amount=amount, currency=currency, a_year=4)

    today = date(2026, 12, 28)
    d = events.dividends([paid(date(2027, 1, 4), 9), paid(date(2026, 12, 1), 1), paid(date(2026, 6, 1), 2, "CAD"), paid(date(2026, 3, 1), 1), paid(date(2025, 12, 1), 1)], 50, today)
    assert (d.paid, d.of_price, len(d.coming), len(d.past)) == (2, .04, 1, 4)
    assert events.dividends([paid(date(2026, 12, 1), 1)], None, today).of_price is None
    assert events.dividends([], 50, today) is None


def test_insiders_count_only_what_was_bought_and_sold_on_the_market():
    now = at(2026, 12, 28)

    def filing(name, *trades, plan=False):
        return Item(filed_at=now, url="u", data={"name": name, "role": None, "plan": plan, "trades": [
            dict(day=day, code=code, shares=shares, price=price) for day, code, shares, price in trades]})

    found = events.insiders([filing("DOE JANE A", ("2026-12-01", "P", 10, 5), ("2026-12-01", "P", 10, 7), ("2026-12-01", "A", 999, 0)),
                             filing("Roe Rick", ("2026-11-01", "S", 4, 10), plan=True), filing("Old Ann", ("2026-02-01", "S", 4, 10))], now)
    assert [(t.name, t.buys, t.shares, t.value, t.planned) for t in found.trades] == [
        ("Jane A Doe", True, 20, 120, False), ("Rick Roe", False, 4, 40, True), ("Ann Old", False, 4, 40, False)]
    assert (found.bought, found.sold, found.buyers, found.sellers) == (120, 40, 1, 1)


def test_owners_show_the_latest_report_and_the_same_shares_once():
    def report(name, percent, shares, day="2026-01-01"):
        return Item(url="u", data=dict(name=name, percent=percent, shares=shares, day=day, active=False))

    found = events.owners([report("Big", 6, 60), report("Gone", 0, 0), report("Gone", 9, 90), report("Big", 8, 80), report("Its manager", 6, 60), report("Huge", 20, 200)])
    assert [(o.name, o.percent) for o in found] == [("Huge", 20), ("Big", 6)]


def test_company_and_home_show_events(filled, settings):
    app = open_app(filled, settings, demo=True)
    page = app.get("/company/ALDS/events").text
    assert "Next expected around" in page and "after the market closes" in page and "Dean Okafor Jr" in page
    assert "Our estimate from last year" in page and "Harrowgate Index Funds" in page and "per share in the past year" in page
    home = app.get("/").text
    assert "results, our estimate" in home and "starts trading without its next dividend" in home
