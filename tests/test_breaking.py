"""The breaking-news monitor: its sources, rules, confirmation, alerts, loop and track record."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import typer
from conftest import FakeClaude, reply
from sqlalchemy import select
from test_collectors import FILING, Web, env, web  # noqa: F401

from tradingdesk import aftermath, breaking, monitor
from tradingdesk.agents import BudgetExceeded
from tradingdesk.breaking import Names, confirmed_by, excerpt, read, sift, stocks, tell, title_pattern
from tradingdesk.collectors import breaking as fast
from tradingdesk.collectors.base import run_collector
from tradingdesk.evidence import add_evidence
from tradingdesk.http import SourceError
from tradingdesk.tables import Asset, Bar, BreakingEvent, BreakingRead, Evidence, TradingHalt, Watched
from tradingdesk.triage import waiting as waiting_for_triage

NOW = datetime.now(UTC).replace(microsecond=0)
COMPANIES = {"ACME": "Acme Corp. Common Stock", "BOLT": "Bolt & Sons Inc", "TGT": "Target Corporation", "TINY": "Tiny Mines Inc", "SPY": "S&P 500 fund"}


@pytest.fixture
def market(sessions):
    with sessions.begin() as s:
        for symbol, name in COMPANIES.items():
            s.add(Asset(symbol=symbol, name=name, kind="ETF" if symbol == "SPY" else "CS", exchange="XNYS", first_seen_at=NOW))
            s.add(Bar(symbol=symbol, timeframe="1Day", feed="US", start=NOW - timedelta(days=1), open=10, high=10, low=10, close=10,
                      volume=100 if symbol == "TINY" else 10_000_000, first_seen_at=NOW - timedelta(hours=9)))
    return sessions


def store(sessions, title="Acme wins a contract for 40 engines", kind="news", text="Acme said it won a contract for 40 engines.", age=5, **changes):
    at = NOW - timedelta(minutes=age)
    fields = dict(source="headlines" if kind == "news" else "sec_filings", kind=kind, title=title, text=text, first_seen_at=at, published_at=at,
                  tickers=[], author="site.test", url="https://site.test/1") | changes
    with sessions.begin() as s:
        return add_evidence(s, **fields)[0]


def filing(sessions, items="Entry into a Material Definitive Agreement", text="Cover page. Item 1.01 Acme signed a contract for 40 engines.", **changes):
    return store(sessions, f"ACME CORP: 8-K ({items})", "filing", text, **{"tickers": ["ACME"], "author": "ACME CORP"} | changes)


def claude(**changes):
    def answer(request):
        sent = json.loads(request["messages"][0]["content"])
        return reply(json.dumps({"items": [dict(
            evidence_id=e["id"], headline="Acme won an order for 40 engines.", event_type="contract", is_new=True, importance=3, manipulation_risk="low",
            companies=[{"company": "Acme", "ticker": "ACME", "direction": "bullish"}],
            claims=[{"statement": "It won a contract", "evidence_id": e["id"], "quote": "contract for 40 engines"}]) | changes for e in sent["evidence"]]}))
    return FakeClaude(answer)


def look(sessions, settings, client):
    return read(sessions, settings, client, sift(sessions, settings, NOW), clock=lambda: NOW)


def every(sessions, table):
    with sessions() as s:
        return s.scalars(select(table).order_by(table.id)).all()


def why(sessions):
    return {r.evidence_id: r.dropped for r in every(sessions, BreakingRead)}


# --- the rules


def test_companies_are_found_by_name_in_a_title(market, settings):
    settings.known_as = {"ACME": ["Roadrunner Traps"]}
    with market() as s:
        wanted = stocks(s, settings, NOW)
        names = Names(s, settings, wanted)
    assert wanted == {"ACME", "BOLT", "TGT"}  # neither a fund nor a stock that hardly trades
    assert names.find("Acme's rival Bolt & Sons to buy Roadrunner Traps") == ["ACME", "BOLT"]
    assert names.find("Bank misses its target") == [] and names.find("Target recalls toys sold in three states") == ["TGT"]
    assert names.find("Shipyard Tops Its Order Target Again") == []


def test_words_match_whole_words_and_endings():
    words = title_pattern(["recall*", "to buy", "ban"])
    assert words.search("Toys Recalled") and words.search("Acme To Buy Bolt")
    assert not words.search("Bank opens") and not words.search("total recount")


def test_rules_drop_what_cannot_be_breaking_news(market, settings):
    kept = [store(market), filing(market), filing(market, "Other Events", "Item 8.01 A trial of our drug was stopped: clinical hold."),
            store(market, "New rule for drug makers", "macro", source="fda")]
    dropped = {store(market, "Acme opens an office"): "none of the words for breaking news",
               store(market, "Nobody Ltd wins a contract"): "no company that trades enough",
               store(market, "Acme wins contract, old", published_at=NOW - timedelta(hours=9)): "published too long ago",
               store(market, "Acme wins contract, again", duplicate_of=kept[0]): "a near copy",
               store(market, "Shareholder Alert: Acme lawsuit"): "routine or advertising",
               store(market, "Rule: tariffs", "macro", source="federal_register"): "decided days earlier",
               store(market, "ACME CORP: 10-Q", "filing", tickers=["ACME"]): "a regular report",
               filing(market, tickers=["TINY"], text="Item 1.01 x"): "a company that hardly trades",
               filing(market, "Submission of Matters to a Vote", "Item 5.07 The vote was held."): "a routine filing"}
    backfilled = store(market, "Acme wins a contract in history", backfilled=True)
    assert set(sift(market, settings, NOW)) == set(kept)
    assert why(market) == dropped and backfilled not in why(market)


def test_a_small_company_counts_once_the_owner_follows_it(market, settings):
    with market.begin() as s:
        s.add(Watched(ticker="TINY", added_at=NOW))
    item = store(market, "Tiny Mines wins a contract")
    assert sift(market, settings, NOW) == [item]


def test_without_prices_it_says_what_is_missing(sessions, settings):
    store(sessions)
    with pytest.raises(breaking.NotReady, match="massive_prices"):
        sift(sessions, settings, NOW)


def test_a_filing_is_shown_from_its_first_item_and_with_its_press_release():
    text = "[8-K]\n" + "cover " * 500 + "Item 1.01 A deal." + " more" * 500 + "\n\n[EX-99.1]\nPress release text"
    shown = excerpt(Evidence(kind="filing", text=text), 1000)
    assert shown.startswith("Item 1.01") and shown.endswith("Press release text") and len(shown) < 1100


# --- reading and confirming


def test_a_filing_is_confirmed_at_once_and_told_once(market, settings):
    item, sent = filing(market), []
    look(market, settings, claude())
    assert tell(market, settings, sent.append, NOW) == 1 and tell(market, settings, sent.append, NOW) == 0
    (event,) = every(market, BreakingEvent)
    assert (event.ticker, event.confirmed_by, event.told_at, event.evidence_ids) == ("ACME", "official", NOW, [item])
    assert "Should help" in sent[0] and "Acme won an order for 40 engines." in sent[0] and "an SEC filing" in sent[0] and "https://site.test/1" in sent[0]


def test_one_outlet_is_not_enough_and_a_second_with_its_own_words_is(market, settings):
    store(market)
    look(market, settings, claude())
    assert tell(market, settings, pytest.fail, NOW) == 0
    store(market, "Navy picks Acme for engine order", author="other.test", text="The contract for 40 engines goes to Acme.")
    look(market, settings, claude())
    (event,) = every(market, BreakingEvent)
    assert event.confirmed_by == "outlets" and len(event.evidence_ids) == 2


def test_copies_and_one_outlet_twice_do_not_confirm():
    def report(author, title, kind="news"):
        return Evidence(kind=kind, author=author, title=title, source="headlines")
    first = report("a.test", "Acme wins engine contract - A News")
    assert confirmed_by([first, report("b.test", "Acme wins engine contract | B Daily")]) is None
    assert confirmed_by([first, report("www.a.test", "Navy order lifts Acme")]) is None
    assert confirmed_by([first, report("b.test", "Navy picks a new supplier")]) == "outlets"
    assert confirmed_by([report("ACME", "x", "filing")]) == "official"


@pytest.mark.parametrize("changes, reason", [
    (dict(is_new=False), "not new"), (dict(manipulation_risk="high"), "looks like promotion"), (dict(importance=1), "not important"),
    (dict(companies=[{"company": "Zebra", "ticker": "ZZZZ", "direction": "bullish"}]), "no listed company")])
def test_code_drops_weak_answers(market, settings, changes, reason):
    item = filing(market)
    look(market, settings, claude(**changes))
    assert why(market) == {item: reason} and every(market, BreakingEvent) == []


def test_an_invented_quote_drops_the_item_and_an_invented_number_the_headline(market, settings):
    item = filing(market)
    look(market, settings, claude(claims=[{"statement": "x", "evidence_id": item, "quote": "a contract worth $9 billion"}]))
    assert why(market) == {item: "no quote held up"}
    filing(market, text="Item 1.01 Again a contract for 40 engines.")
    look(market, settings, claude(headline="Acme won an order worth $9 billion."))
    assert every(market, BreakingEvent)[0].headline.startswith("ACME CORP: 8-K")


def test_news_about_a_fund_and_one_bad_answer_in_a_batch(market, settings):
    good, bad = filing(market), filing(market, text="Item 1.01 bad")

    def answer(request):
        ids = [e["id"] for e in json.loads(request["messages"][0]["content"])["evidence"]]
        return claude(companies=[{"company": "The market", "ticker": "SPY", "direction": "bearish"}]).reply(request) if ids == [good] else reply("no")
    look(market, settings, FakeClaude(answer))
    assert why(market) == {good: None, bad: "Claude gave no usable answer"}
    assert [(e.ticker, e.direction) for e in every(market, BreakingEvent)] == [("SPY", "bearish")]


def test_the_daily_limit_holds_and_posts_never_reach_claude(market, settings):
    settings.monitor.items_per_day = 1
    old, new = filing(market, age=9), filing(market, text="Item 1.01 Acme has a contract for 40 engines.", age=1)
    post = store(market, "", "social", "Acme will soar, contract for 40 engines", source="x_breaking", external_id="1", tickers=["ACME"])
    client = claude()
    result = look(market, settings, client)
    assert result.over_limit == 1 and len(client.requests) == 1 and "soar" not in str(client.requests)
    assert why(market) == {old: "over the day's limit", new: None, post: "a post on X, which is only shown"}
    with market() as s:
        assert post not in waiting_for_triage(s, settings, NOW) and old in waiting_for_triage(s, settings, NOW)


# --- alerts


def event(sessions, **changes):
    item = store(sessions, f"Report {changes}")
    with sessions.begin() as s:
        s.add(BreakingEvent(**dict(ticker="ACME", direction="bullish", event_type="contract", importance=3, headline="Something.", claims=[], evidence_ids=[item],
                                   made_at=NOW, confirmed_at=NOW, confirmed_by="official") | changes))


def test_alerts_need_importance_unless_the_owner_follows_the_company(market, settings):
    event(market, importance=2), event(market, direction="unclear"), event(market, confirmed_at=None, confirmed_by=None), event(market, confirmed_at=NOW - timedelta(hours=8))
    assert tell(market, settings, pytest.fail, NOW) == 0
    with market.begin() as s:
        s.add(Watched(ticker="ACME", added_at=NOW))
    assert tell(market, settings, lambda m: None, NOW) == 2


def test_alerts_have_a_daily_limit_and_a_failed_one_is_sent_later(market, settings):
    settings.monitor.alerts_per_day = 1
    event(market), event(market, ticker="BOLT")

    def broken(message):
        raise SourceError("no network")
    with pytest.raises(SourceError):
        tell(market, settings, broken, NOW)
    assert tell(market, settings, lambda m: None, NOW) == 1 and tell(market, settings, pytest.fail, NOW) == 0


def test_a_halt_is_mentioned(market, settings):
    event(market)
    with market.begin() as s:
        s.add(TradingHalt(symbol="ACME", reason="LUDP", halted_at=NOW - timedelta(minutes=3), first_seen_at=NOW))
    sent = []
    tell(market, settings, sent.append, NOW)
    assert "after a sharp move" in sent[0]


# --- the fast sources


def go(sessions, settings, env, web, name):
    run = run_collector(sessions, settings, env, name, make_http=web)
    assert run.status == "succeeded", run.error
    return run


def test_new_filings_are_saved_as_the_other_collector_would(market, settings, env, web):
    fast._kept.clear()
    entry = ("<entry><category term='8-K'/><updated>2026-12-17T16:30:21-05:00</updated>"
             "<link href='https://www.sec.gov/Archives/edgar/data/7/000000000726000001/0000000007-26-000001-index.htm'/></entry>")
    web.add("browse-edgar", f"<feed xmlns='http://www.w3.org/2005/Atom'>{entry}</feed>")
    web.add("company_tickers", {"0": {"cik_str": 7, "ticker": "ACME", "title": "Acme"}})
    web.add("0000000007-26-000001.txt", FILING)
    go(market, settings, env, web, "sec_breaking"), go(market, settings, env, web, "sec_breaking")
    (row,) = every(market, Evidence)
    assert (row.source, row.external_id, row.tickers) == ("sec_filings", "0000000007-26-000001", ["ACME"])
    assert {r.url.params.get("type") for r in web.requests if "browse-edgar" in str(r.url)} == {"8-K"}


def test_headlines_need_a_word_and_a_company_and_copies_count_once(market, settings, env, web):
    def article(title, n, **changes):
        return dict(title=title, url=f"https://s{n}.test/a", domain=f"s{n}.test", lang="en", desc="d", date=(NOW - timedelta(minutes=30)).isoformat()) | changes
    items = [article("Acme wins a big contract - S1", 1), article("Acme wins a big contract | S2", 2), article("Acme opens an office", 3), article("Nobody wins a contract", 4),
             article("Acme gewinnt contract", 5, lang="de"), article("Bolt & Sons sued over a fire", 6, date=(NOW - timedelta(hours=30)).isoformat())]
    web.add("gal.json.gz", httpx.Response(200, content=gzip.compress("\n".join(map(json.dumps, items)).encode())))
    go(market, settings, env, web, "headlines")
    (row,) = every(market, Evidence)
    assert (row.title, row.tickers, row.source) == ("Acme wins a big contract - S1", ["ACME"], "headlines")


def test_a_late_file_is_asked_for_again(market, settings, env, web, monkeypatch):
    moment = NOW - timedelta(minutes=5)
    monkeypatch.setattr(fast, "file_times", lambda start, end: iter([moment] if start < moment <= end else []))
    go(market, settings, env, web, "headlines")
    first = len(web.requests)
    web.add("gal.json.gz", httpx.Response(200, content=gzip.compress(b"")))
    go(market, settings, env, web, "headlines")
    assert (first, len(web.requests)) == (1, 2)
    go(market, settings, env, web, "headlines")
    assert len(web.requests) == 2


def test_halts_are_read_from_nasdaqs_feed(sessions, settings, env, web):
    item = ("<item><title>ACME</title><ndaq:HaltDate>12/28/2026</ndaq:HaltDate><ndaq:HaltTime>10:42:07.123</ndaq:HaltTime>"
            "<ndaq:IssueSymbol>ACME</ndaq:IssueSymbol><ndaq:ReasonCode>LUDP</ndaq:ReasonCode></item>")
    web.add("tradehalts", f'<rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/"><channel>{item}</channel></rss>')
    go(sessions, settings, env, web, "trading_halts"), go(sessions, settings, env, web, "trading_halts")
    (row,) = every(sessions, TradingHalt)
    assert (row.symbol, row.reason, row.halted_at) == ("ACME", "LUDP", datetime(2026, 12, 28, 15, 42, 7, tzinfo=UTC))


def test_x_never_pays_for_more_than_the_cap(market, settings, env, web):
    settings.monitor.x_accounts, settings.monitor.x_daily_post_cap = ["Somebody"], 25
    posts = [dict(id=str(i), text=f"@friend $ACME and Bolt & Sons {i}", created_at=(NOW - timedelta(minutes=9)).isoformat(), author_id="42") for i in range(20)]
    web.add("api.x.com", {"data": posts})
    run = go(market, settings, env, web, "x_breaking")
    asked = web.requests[0].url.params
    assert run.billed_items == 20 and asked["max_results"] == "25" and "from:Somebody" in asked["query"]
    row = every(market, Evidence)[0]
    assert row.tickers == ["ACME", "BOLT"] and "friend" not in row.text and row.author not in (None, "42", "Somebody")
    assert "limit of paid posts" in go(market, settings, env, web, "x_breaking").error and len(web.requests) == 1


# --- the loop


class Clock:
    def __init__(self, at=datetime(2026, 12, 28, 15, 0, tzinfo=UTC)):
        self.now, self.start = at, at

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


def watch(sessions, settings, env, clock, minutes, collected, open_claude=lambda: pytest.fail("not needed"), send=pytest.fail):
    def collect(sessions, settings, env, name):
        collected.append((name, round((clock() - clock.start).total_seconds())))
        return SimpleNamespace(status="succeeded", error=None, added=0)
    monitor.monitor(sessions, settings, env, open_claude=open_claude, send=send, minutes=minutes, say=lambda line: None, collect=collect, clock=clock, sleep=clock.sleep)


def test_each_source_keeps_its_own_pace_and_nights_are_slower(sessions, settings, env):
    collected = []
    watch(sessions, settings, env, Clock(), 5, collected)
    assert [t for name, t in collected if name == "sec_breaking"] == [0, 60, 120, 180, 240, 300]
    assert [t for name, t in collected if name == "headlines"] == [0, 300]
    assert not {"x_breaking", "trading_halts"} & {name for name, _ in collected}  # turned off in the settings
    night = []
    watch(sessions, settings, env, Clock(datetime(2026, 12, 29, 5, 0, tzinfo=UTC)), 14, night)
    assert [t for name, t in night if name == "sec_breaking"] == [0]
    with sessions() as s:
        assert monitor.last_sign(s)["problem"] is None


def test_news_goes_from_filing_to_alert(market, settings, env):
    filing(market)
    sent = []
    watch(market, settings, env, lambda_clock := Clock(NOW), 0, [], open_claude=claude, send=sent.append)
    assert len(sent) == 1 and lambda_clock.now == NOW


@pytest.mark.parametrize("trouble, wait", [(BudgetExceeded("limit reached", 1), 30), (typer.Exit(2), 5)])
def test_it_waits_before_asking_claude_again(market, settings, env, trouble, wait):
    filing(market)
    tries, clock = [], Clock(NOW)

    def open_claude():
        tries.append(round((clock() - NOW).total_seconds() / 60))
        raise trouble
    watch(market, settings, env, clock, wait + 1, [], open_claude=open_claude)
    assert tries == [0, wait]
    with market() as s:
        assert monitor.last_sign(s)["problem"]


def test_only_one_monitor_runs(sessions, settings, env):
    def again(*args, **kwargs):
        with pytest.raises(monitor.MonitorBusy):
            watch(sessions, settings, env, Clock(), 0, [])
        return SimpleNamespace(status="succeeded", error=None, added=0)
    monitor.monitor(sessions, settings, env, open_claude=None, send=None, minutes=0, say=lambda line: None, collect=again)


# --- what the stocks did afterwards

DAYS = [date(2026, 12, d) for d in (14, 15, 16, 17, 18, 21, 22, 23)]
OWN = dict(zip(DAYS, [(100, 100), (110, 120), (120, 126), (126, 126), (126, 126), (126, 126), (126, 132), (132, 132)]))
MARKET = dict(zip(DAYS, [(50, 50), (50, 50), (50, 51), (51, 51), (51, 51), (51, 51), (51, 51), (51, 51)]))


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=breaking.NEW_YORK)


def test_the_start_is_the_first_price_after_the_news():
    before_opening = aftermath.move(at(15, 8), OWN, MARKET)
    assert (before_opening.start, before_opening.at_open) == (DAYS[1], True)
    assert before_opening.before == pytest.approx(.1) and before_opening.after[1] == (pytest.approx(120 / 110 - 1), 0)
    during = aftermath.move(at(15, 11), OWN, MARKET)
    assert (during.at_open, during.before) == (False, pytest.approx(.2)) and during.after[1] == (pytest.approx(.05), pytest.approx(.02))
    assert during.after[5] == (pytest.approx(.1), pytest.approx(.02)) and 20 not in during.after
    evening = aftermath.move(at(15, 17), OWN, MARKET)
    assert (evening.start, evening.at_open, evening.before) == (DAYS[2], True, 0)
    assert aftermath.move(at(23, 17), OWN, MARKET) is None and aftermath.move(at(15, 8), {}, MARKET) is None


def test_scores_follow_the_direction_and_take_off_costs(settings):
    settings.trading.slippage_pct = .5
    events = [BreakingEvent(id=1, direction="bullish"), BreakingEvent(id=2, direction="bearish"), BreakingEvent(id=3, direction="unclear")]
    found = {i: aftermath.Move(DAYS[1], True, None, {1: (.05, .01)}) for i in (1, 2, 3)}
    (score,) = aftermath.scores(events, found, settings)
    assert (score.days, score.count, score.right, score.enough) == (1, 2, .5, False) and score.lead == pytest.approx(-.01)
