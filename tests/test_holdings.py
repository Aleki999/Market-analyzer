"""The owner's real holdings from a broker's file, and their notes."""

from datetime import date, timedelta
from types import SimpleNamespace as Item

import pytest
from sqlalchemy import select

from deskapp import holdings, queries
from tradingdesk.tables import Asset, HoldingsImport, Note, Observation
from tradingdesk.watching import followed

from test_app import HERE, NOW, filled, open_app  # noqa: F401


def test_a_wealthsimple_report():
    text = '''"Account Name","Account Number","Symbol","Exchange","Name","Security Type","Quantity","Position Direction","Market Price","Market Price Currency","Book Value (CAD)","Book Value (Market)","Market Value","Market Value Currency"
"My TFSA","HQ8812345CAD","AAPL","NASDAQ","Apple Inc","EQUITY","1,250.5","LONG","200.00","USD","300,000.00","220,000.00","250,100.00","USD"
"My TFSA","HQ8812345CAD","T","TSX","TELUS Corp","EQUITY","10","LONG","21.5","CAD","250","250","215","CAD"
"My TFSA","HQ8812345CAD","XEQT","TSX","iShares Equity ETF","EXCHANGE_TRADED_FUND","0","LONG","30","CAD","0","0","0","CAD"

"As of 2026-12-24 17:00 GMT-05:00"
'''
    rows, skipped, day = holdings.read(text, "CAD")
    assert (day, skipped, [r["ticker"] for r in rows]) == (date(2026, 12, 24), [], ["AAPL", "T"])
    assert rows[0] == dict(ticker="AAPL", name="Apple Inc", account="My TFSA", kind="stock", exchange="NASDAQ", currency="USD", quantity=1250.5,
                           price=200.0, value=250100.0, paid=220000.0, paid_in="USD")
    assert "8812345" not in str(rows)


def test_other_files():
    rows, skipped, _ = holdings.read("Account: 12345678\nEquity Symbol;Description;Open Qty;Average price;Market value\nRY.TO;Royal Bank;1 000;101,50;150 000,25\n;Odd line;5;1;1\nBRK/B;Berkshire;(2);400;(900)\n", "CAD")
    bank, short = rows
    assert (bank["ticker"], bank["exchange"], bank["quantity"], bank["paid"], bank["value"], bank["price"]) == ("RY", "TSX", 1000, 101500, 150000.25, 150.00025)
    assert (short["ticker"], short["quantity"], short["value"], short["paid"]) == ("BRK.B", -2, -900, -800) and skipped == ["Odd line"]
    rows, _, _ = holdings.read("Account number\tSymbol\tShares\tExchange\n5512345678\tMSFT\t3\tNASDAQ\n5512345678\tMSFT\t4\tNASDAQ\n5512345678\tCASH\t70\t\n", "CAD")
    assert [(r["ticker"], r["quantity"], r["currency"], r["value"], r["account"]) for r in rows] == [
        ("MSFT", 7, "USD", None, "Account ending in 678"), ("CASH", 70, "CAD", 70, "Account ending in 678")]


@pytest.mark.parametrize("text, words", [
    ("just words", "no line that names"), ("Date,Symbol\n1,2", "no line that names"), ("Trade date,Symbol,Quantity\n2026-01-01,A,1", "transactions"),
    ("Symbol,Quantity\n,\n", "no holding"), ("x" * (holdings.LONGEST_FILE + 1), "too large")])
def test_files_that_cannot_be_used(text, words):
    with pytest.raises(holdings.FileError, match=words):
        holdings.read(text, "CAD")


@pytest.mark.parametrize("text, value", [("1,234.50", 1234.5), ("(12.00)", -12), ("−$5", -5), ("1\u00a0234,50", 1234.5), ("1.234,5", 1234.5), ("1,234", 1234), ("", None), ("n/a", None)])
def test_numbers(text, value):
    assert holdings.number(text) == value


def test_totals_leave_out_what_has_no_rate():
    def row(value, currency, paid=None, paid_in=None, kind="stock"):
        return Item(value=value, currency=currency, paid=paid, paid_in=paid_in, kind=kind)

    found = holdings.total([row(100, "USD", 200, "CAD"), row(50, "CAD", None), row(10, "EUR"), row(None, "USD"), row(40, "CAD", kind="cash")], {"USD": 1.5}, "CAD")
    assert (found.worth, found.cash, found.gain, found.gain_pct, found.without_cost, len(found.missing)) == (240, 40, -50, -.25, 1, 2)
    assert holdings.exchange_rate({"USD": 1.5}, "CAD", "USD") == pytest.approx(2 / 3) and holdings.exchange_rate({}, "USD", "USD") == 1


def test_a_canadian_ticker_is_not_mistaken_for_an_american_one(sessions):
    with sessions.begin() as s:
        s.add_all([Asset(symbol="T", name="AT&T Inc. Common Stock", kind="CS", first_seen_at=NOW), Asset(symbol="SHOP", name="Shopify Inc. Class A", kind="CS", first_seen_at=NOW)])
        rows, _, _ = holdings.read("Symbol,Name,Quantity,Market Price,Currency\nT,Telus Corp,1,20,CAD\nSHOP,Shopify Inc,1,150,CAD\nT,AT&T,1,25,USD\n", "CAD")
        queries.find_listings(s, rows)
        assert [(r["listed"], r["same"]) for r in rows] == [("T.TO", True), ("SHOP.TO", True), ("T", True)]
        s.add(HoldingsImport(name="a", imported_at=NOW, day=NOW.date(), rows=rows[:1]))
        s.add(HoldingsImport(name="a", imported_at=NOW, day=NOW.date(), rows=rows[1:]))
        s.flush()
        assert followed(s) == ["SHOP", "T"]


def test_holdings_use_our_newer_price_and_later_splits(filled):
    with filled.begin() as s:
        before = queries.holdings(s, "USD", NOW)
        own = next(r for r in before.rows if r.ticker == "HVLC")
        last = queries.last_close(s, "HVLC", NOW)
        assert (own.price, own.quantity, own.industry) == (last, 20, "Materials") and before.income > 0
        abroad = next(r for r in before.rows if r.ticker == "CNTR")
        assert (abroad.price, abroad.listed, abroad.industry) == (163.4, "CNTR.TO", "Industrials")
        file = s.scalars(select(HoldingsImport).where(HoldingsImport.name == "Questrade")).one()
        file.day = own.priced - timedelta(days=2)
        s.add(Observation(source="t", series="split", entity="HVLC", period_start=own.priced, period_end=own.priced, value=2, first_seen_at=NOW))
        s.flush()
        after = next(r for r in queries.holdings(s, "USD", NOW).rows if r.ticker == "HVLC")
        assert (after.quantity, after.value) == (40, pytest.approx(40 * after.price))


def test_import_and_remove(filled, settings):
    app = open_app(filled, settings)
    text = "Symbol,Name,Quantity,Market Price,Currency\nNGTX,Northgrid Transformers,3,80,USD\n<b>,Bad,1,1,USD\n"
    reply = app.post("/holdings", data={"name": "Third", "text": text, "currency": "CAD"}, headers=HERE)
    assert reply.status_code == 303 and reply.headers["location"] == "/holdings?saved=1&skipped=%3Cb%3E"
    page = app.get(reply.headers["location"]).text
    assert "Third" in page and "&lt;b&gt;" in page and "<b>," not in page
    bad = app.post("/holdings", data={"name": "Third", "text": "nothing"}, headers=HERE)
    assert bad.status_code == 400 and "no line that names" in bad.text
    assert "Choose a file first" in app.post("/holdings", data={"name": "x"}, headers=HERE).text
    app.post("/holdings/remove", data={"name": "Third"}, headers=HERE)
    assert "Third" not in app.get("/holdings").text
    assert app.post("/holdings", data={"text": text}, headers={"origin": "http://evil.example"}).status_code == 403


def test_notes(filled, settings):
    app = open_app(filled, settings)
    assert app.post("/notes", data={"text": " Watch <costs> ", "ticker": "HVLC", "to": "company"}, headers=HERE).headers["location"] == "/company/HVLC#notes"
    assert "Watch &lt;costs&gt;" in app.get("/company/HVLC").text and "Watch &lt;costs&gt;" not in app.get("/company/NGTX").text
    assert app.post("/notes", data={"text": " "}, headers=HERE).status_code == 400
    assert app.post("/notes", data={"text": "x", "ticker": "NOPE"}, headers=HERE).status_code == 400
    with filled() as s:
        note = s.scalars(select(Note).where(Note.ticker == "HVLC")).one()
    assert app.post("/notes/remove", data={"id": str(note.id)}, headers=HERE).headers["location"] == "/notes"
    assert "Watch &lt;costs&gt;" not in app.get("/notes").text
