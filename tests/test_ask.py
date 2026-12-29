"""The owner's goals, questions and broker account in the app, with stand-ins for Claude and Interactive Brokers."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from conftest import FakeClaude, reply
from ib_async import AccountValue, PortfolioItem, Stock
from sqlalchemy import func, select
from starlette.testclient import TestClient

from deskapp import ask, broker, demo, main, queries
from deskapp.ask import Asker, numbers
from tradingdesk.config import Env
from tradingdesk.goals import Goals, current_goals, with_goals
from tradingdesk.plan import PlanUnavailable
from tradingdesk.tables import AgentRun, BrokerReading, Evidence, Order, OwnerGoals, Question, Thesis, Verdict
from tradingdesk.trading import _buy

NOW = datetime.now(UTC)
HERE = {"origin": "http://127.0.0.1"}


@pytest.fixture
def filled(sessions, settings):
    demo.fill(sessions, settings, NOW)
    return sessions


def open_app(sessions, settings, claude=None, **options):
    client = claude if callable(claude) else lambda: claude
    desk = main.Desk(sessions, settings, Env(_env_file=None), asker=Asker(sessions, settings, client), **options)
    app = TestClient(desk.app(), base_url="http://127.0.0.1", follow_redirects=False)
    app.asker = desk.asker
    return app


def press(app, path, **form):
    return app.post(path, headers=HERE, data=form)


def says(*points, look_up=()):
    return reply(json.dumps({"look_up": [{"kind": k, "what": w} for k, w in look_up], "answer": [
        {"text": t, "records": list(r), "claims": list(c)} for t, r, c in points], "views": []}))


class Turns(FakeClaude):
    """Gives its replies in order. One can be a function of what Claude was shown."""

    def __init__(self, *replies):
        super().__init__(lambda request: self.next(request))
        self.shown, self.left = [], list(replies)

    def next(self, request):
        self.shown.append(json.loads(request["messages"][0]["content"]))
        turn = self.left.pop(0)
        return turn(self.shown[-1]) if callable(turn) else turn


def ask_and_wait(app, text, **form):
    answered = press(app, "/ask", text=text, **form)
    app.asker.thread.join(20)
    return answered.headers["location"].split("#")[0]


# --- questions


def test_a_question_is_looked_up_answered_and_checked(filled, settings):
    def second(shown):
        quoted = next(e for e in shown["evidence"] if "four years" in e["text"])
        claim = {"statement": "The wait is long", "evidence_id": quoted["id"], "quote": "Utilities now wait up to four years"}
        return says(
            ("The shortage is real.", ["company: NGTX", "made up"], [claim]),
            ("It tripled its sales.", [], [claim | {"quote": "Northgrid tripled its sales this year"}]),
            ("It is 87.3% of your account.", ["account"], []),
            ("I would wait.", [], []))

    claude = Turns(says(look_up=[("company", "NGTX"), ("theme", "999"), ("news", "transformer")]), second)
    app = open_app(filled, settings, claude)
    page = app.get(ask_and_wait(app, "Is Northgrid still good?")).text
    assert "The shortage is real." in page and "/company/NGTX" in page and "made up" not in page
    assert "tripled" not in page and "1 statement was left out" in page
    assert "Not found in your data: 87.3" in page
    assert "Claude&#39;s own view" in page or "Claude's own view" in page
    first, then = (s["inputs"] for s in claude.shown)
    assert not claude.shown[0]["evidence"] and first["lookups_left"] == 2 and then["lookups_left"] == 1
    assert then["records"]["theme: 999"] == "not found" and then["records"]["company: NGTX"]["ticker"] == "NGTX"
    with filled() as s:
        row = s.scalars(select(Question).order_by(Question.id.desc())).first()
        assert len(row.run_ids) == 2 and row.status == "answered"
        assert {r.agent for r in s.scalars(select(AgentRun).where(AgentRun.id.in_(row.run_ids)))} == {"ask"}


def test_a_follow_up_knows_what_was_said(filled, settings):
    claude = Turns(says(("Copper.", ["account"], [])), says(("Yes.", [], [])))
    app = open_app(filled, settings, claude)
    chat = ask_and_wait(app, "What is the risk?")
    assert ask_and_wait(app, "Is it large?", chat=chat.rsplit("/", 1)[1]) == chat
    assert claude.shown[1]["inputs"]["earlier"] == [{"question": "What is the risk?", "answer": "Copper."}]
    assert app.get(chat).text.count("<article") == 2


def test_it_has_to_answer_in_the_last_round(filled, settings):
    look = says(look_up=[("economy", "")])
    app = open_app(filled, settings, Turns(look, look, look))
    assert "no usable answer" in app.get(ask_and_wait(app, "Hm?")).text


def test_social_posts_are_never_shown_to_it(filled, settings):
    with filled.begin() as s:
        s.add(Evidence(source="x", external_id="1", kind="social", title="", text="transformer to the moon", content_hash="s",
                       tickers=["NGTX"], topics=[], published_at=NOW, first_seen_at=NOW))
    claude = Turns(says(look_up=[("company", "NGTX"), ("news", "transformer")]), says(("Ok.", [], [])))
    app = open_app(filled, settings, claude)
    ask_and_wait(app, "News?")
    assert claude.shown[1]["evidence"] and "moon" not in json.dumps(claude.shown)


def test_problems_with_a_question(sessions, settings):
    def signed_out():
        raise PlanUnavailable("Claude Code is not signed in: run `claude auth login`.")

    app = open_app(sessions, settings, signed_out)
    assert "claude auth login" in app.get(ask_and_wait(app, "Hello?")).text
    assert press(app, "/ask", text=" ").status_code == 400
    assert press(app, "/ask", text="x" * 1001).status_code == 400
    assert press(app, "/ask", text="x" * 30_000).status_code == 413
    assert press(app, "/ask", text="Hello?", chat="999").status_code == 404
    app.asker.current = 5  # busy
    assert press(app, "/ask", text="Hello?").status_code == 409
    app.asker.current = None
    assert open_app(sessions, settings, demo=True).post("/ask", headers=HERE, data={"text": "a"}).status_code == 409


def test_a_question_that_was_cut_off_says_so(sessions, settings):
    with sessions.begin() as s:
        s.add(Question(asked_at=NOW, text="Old one", status="working", run_ids=[]))
        s.flush()
        chat = s.scalar(select(Question.id))
    page = open_app(sessions, settings).get(f"/ask/{chat}").text
    assert "cut off" in page and "data-live" not in page


@pytest.mark.parametrize("text, known, unknown", [
    ("It rose 46% to $3.1 billion", [46.2, 3_120_000_000], []), ("It rose 47%", [46.2], ["47"]),
    ("About $541", [541.02], []), ("The S&P 500 fell on 3 days", [], []), ("In 2026 it sold 1,234,567 units", [2026], ["1,234,567"])])
def test_numbers_are_compared_with_the_data(text, known, unknown):
    point = ask.Point(text=text, records=[], claims=[])
    assert ask.checked([point], [point], {"account": known}, "")["points"][0]["unknown_numbers"] == unknown


def test_numbers_in_words():
    assert [(v, d) for _, v, d in numbers("2.5K, 14,000 and 0.75")] == [(2500, -2), (14000, 0), (.75, 2)]


# --- goals


def test_goals_only_make_limits_stricter(settings):
    rules = settings.limits
    tight = with_goals(settings, Goals(max_position_pct=2, min_cash_pct=70, max_drawdown_pct=5)).limits
    assert (tight.max_position_pct, tight.max_invested_pct, tight.kill_switch_drawdown_pct) == (2, 30, 5)
    assert tight.small_risky_max_position_pct == min(2, rules.small_risky_max_position_pct)
    assert with_goals(settings, Goals(max_position_pct=90, min_cash_pct=0, max_drawdown_pct=99)).limits == rules
    assert with_goals(settings, None) is settings


def test_goals_are_saved_with_their_history(sessions, settings):
    app = open_app(sessions, settings)
    form = dict(max_position_pct="3", never_buy="aapl, MSFT,", risk="cautious", notes="No <b>oil</b>", unknown="x")
    for _ in range(2):  # saving the same twice adds nothing
        assert press(app, "/goals", **form).headers["location"] == "/goals?saved=1"
    press(app, "/goals", max_position_pct="4")
    with sessions() as s:
        assert s.scalar(select(func.count(OwnerGoals.id))) == 2
        assert current_goals(s) == Goals(max_position_pct=4)
        assert s.scalars(select(OwnerGoals).order_by(OwnerGoals.id)).first().goals["never_buy"] == ["AAPL", "MSFT"]


def test_wrong_goals_are_not_saved(sessions, settings):
    page = press(open_app(sessions, settings), "/goals", max_position_pct="lots", min_cash_pct="nan", notes="Keep <this>")
    assert page.status_code == 400 and 'value="lots"' in page.text and "Keep &lt;this&gt;" in page.text
    with sessions() as s:
        assert current_goals(s) is None


def test_a_company_never_to_buy_is_refused(filled, settings):
    with filled.begin() as s:
        thesis = s.scalars(select(Thesis).where(Thesis.ticker == "ALDS")).one()
        review = s.scalars(select(Verdict).where(Verdict.thesis_id == thesis.id)).one()
        before = queries.size(s, settings, thesis, review, NOW)
        s.add(OwnerGoals(saved_at=NOW, goals={"never_buy": ["ALDS"]}))
        s.flush()
        assert before.refusals != ["your goals say never to buy it"]
        assert queries.size(s, settings, thesis, review, NOW).refusals == ["your goals say never to buy it"]
        order, reasons, _ = _buy(s, settings, SimpleNamespace(thesis_id=thesis.id), [], NOW)
        assert order is None and reasons == ["your goals say never to buy it"]


def test_the_size_shown_is_the_one_the_trading_job_would_choose(filled, settings):
    with filled.begin() as s:
        thesis = s.scalars(select(Thesis).where(Thesis.ticker == "ALDS")).one()
        review = s.scalars(select(Verdict).where(Verdict.thesis_id == thesis.id)).one()
        s.query(Order).filter(Order.ticker == "ALDS").update({"status": "cancelled"})
        s.flush()
        shown = queries.size(s, settings, thesis, review, NOW)
        orders = s.scalar(select(func.count(Order.id)))
        assert not shown.refusals and shown.quantity > 0
        assert shown.at_risk == pytest.approx(shown.quantity * (shown.price - shown.stop))
        assert s.scalar(select(func.count(Order.id))) == orders


# --- risk


def test_risk_follows_from_the_prices(sessions):
    from datetime import timedelta

    from tradingdesk.collectors.base import new_york
    from tradingdesk.tables import Bar
    days, price, market = [NOW.date() - timedelta(days=100 - i) for i in range(90)], 100.0, 100.0
    points = []
    with sessions.begin() as s:
        for i, day in enumerate(days):
            move = .01 if i % 2 else -.01
            market, price = market * (1 + move), price * (1 + 2 * move)
            points.append((day, 1000.0 + (i == 40) * 100))
            for symbol, close in (("SPY", market), ("AAA", price)):
                s.add(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(day), open=close, high=close, low=close,
                          close=close, volume=1, first_seen_at=NOW))
    account = SimpleNamespace(points=points, opened=days[0], day=days[-1], gain_pct=0.0, equity=1000.0,
                              positions=[SimpleNamespace(ticker="AAA", value=500.0)])
    with sessions() as s:
        shown = {m.name: m.shown for m in queries.risk(s, account, NOW).measures}
        assert shown["Moves with the market"] == "1.00"  # half the account in a stock that moves twice as much
        assert shown["A bad day"] == "1.0%" and shown["Deepest fall"] == "9.1%"
        account.positions.append(SimpleNamespace(ticker="NEW", value=100.0))
        found = queries.risk(s, account, NOW)
        assert "NEW has the fewest" in found.missing[0] and "A bad day" not in {m.name for m in found.measures}


# --- Interactive Brokers


class FakeIB:
    listens, calls, value = 4002, [], "12500.5"

    async def connectAsync(self, host, port, **options):
        self.calls.append((port, options["readonly"]))
        if port != self.listens:
            raise ConnectionRefusedError

    def disconnect(self):
        self.calls.append("closed")

    def managedAccounts(self):
        return ["DU1234567"]

    def accountValues(self, account):
        return [AccountValue(account, "NetLiquidation", self.value, "CAD", ""), AccountValue(account, "TotalCashValue", "500", "CAD", "")]

    def portfolio(self, account):
        def item(symbol, count, value, price=Decimal("10")):
            return PortfolioItem(contract=Stock(symbol, "SMART", "USD"), position=Decimal(count), marketPrice=price,
                                 marketValue=value, averageCost=Decimal("8"), unrealizedPNL=Decimal("-2"), realizedPNL=None, account=account)
        return [item("SOLD", 0, Decimal(0)), item("AAA", 3, Decimal("30")), item("BBB", 4, None, None)]


def test_the_account_is_read_and_never_traded(sessions, settings, monkeypatch):
    FakeIB.calls = []
    monkeypatch.setattr(broker, "read", lambda config, read=broker.read: read(config, FakeIB))
    app = open_app(sessions, settings)
    assert press(app, "/broker").status_code == 303
    assert FakeIB.calls == [(7497, True), "closed", (4002, True), "closed"]
    page = app.get("/broker").text
    assert "Practice account ending in 567" in page and "CAD 12,500.50" in page and "SOLD" not in page
    assert "DU1234567" not in page and "CAD 12,500.50" in app.get("/portfolio").text
    with sessions() as s:
        assert s.scalars(select(BrokerReading)).one().positions[1]["price"] is None
    monkeypatch.setattr(FakeIB, "value", "")
    failed = press(app, "/broker")
    assert failed.status_code == 502 and "did not send" in failed.text and "CAD 12,500.50" in failed.text  # the old one stays


def test_nothing_listening_is_explained(sessions, settings):
    settings.broker.ports[:] = [1]
    page = press(open_app(sessions, settings), "/broker")
    assert page.status_code == 502 and "Nothing answered" in page.text


@pytest.mark.parametrize("path", ["/ask", "/goals", "/broker"])
def test_other_websites_cannot_use_these_forms(sessions, settings, path):
    assert open_app(sessions, settings).post(path, headers={"origin": "https://example.com"}, data={"text": "a"}).status_code == 403


def test_the_app_has_no_way_to_order_at_the_broker():
    source = (main.HERE / "broker.py").read_text()
    assert not any(word in source for word in ("placeOrder", "cancelOrder", "LimitOrder", "MarketOrder", "whatIf"))
