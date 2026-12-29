"""Collectors against stand-in replies shaped like each source's documentation."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from websockets.sync.server import serve

from tradingdesk import health
from tradingdesk.alerts import alert_on_changes
from tradingdesk.collectors import COLLECTORS, bluesky, massive
from tradingdesk.collectors.base import AlreadyRunning, run_collector
from tradingdesk.config import Env
from tradingdesk.evidence import find_near_duplicate, fingerprint, withdraw_posts
from tradingdesk.http import Http, SourceError
from tradingdesk.tables import Asset, Bar, CalendarEvent, CollectorRun, CompanyCode, CompanyEvent, DealFiling, Dividend, Evidence, Observation, Watched

NOW = datetime.now(UTC).replace(microsecond=0)


def ago(**delta) -> str:
    return (NOW - timedelta(**delta)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def env():
    secret = SecretStr("k3y")
    return Env(_env_file=None, database_url="unused", massive_api_key=secret,
               sec_user_agent="Test test@example.test", fred_api_key=secret,
               x_bearer_token=secret, telegram_bot_token=secret,
               telegram_chat_id="1")


@pytest.fixture
def web():
    return Web()


class Web:
    """Answers requests from a list of (part of the URL, reply). A list of replies is used in turn."""

    def __init__(self):
        self.routes, self.requests = [], []

    def add(self, part, reply):
        self.routes.insert(0, (part, reply))

    def __call__(self, **options):
        options["min_interval"] = 0
        return Http(**options, transport=httpx.MockTransport(self._answer), sleep=lambda s: None)

    def _answer(self, request):
        self.requests.append(request)
        for part, reply in self.routes:
            if part in str(request.url):
                if isinstance(reply, list):
                    reply = reply.pop(0) if len(reply) > 1 else reply[0]
                if isinstance(reply, httpx.Response):
                    return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)
                return httpx.Response(200, **({"text": reply} if isinstance(reply, str) else {"json": reply}))
        return httpx.Response(404, text="no such page")


def rows(sessions, table):
    with sessions() as s:
        return s.scalars(select(table).order_by(table.id)).all()


def collect(sessions, settings, env, web, name, **kwargs):
    run = run_collector(sessions, settings, env, name, make_http=web, **kwargs)
    assert run.status == "succeeded", run.error
    return run


# --- shared parts


def test_retries_then_succeeds_and_gives_up_politely(web):
    web.add("/flaky", [httpx.Response(503), httpx.Response(429), {"ok": 1}])
    assert web().json("https://a.test/flaky") == {"ok": 1}
    web.add("/down", httpx.Response(500))
    with pytest.raises(SourceError, match="after 4 attempts"):
        web().get("https://a.test/down")


def test_errors_never_contain_the_query_string(web):
    with pytest.raises(SourceError) as e:
        web().get("https://a.test/missing", params={"api_key": "k3y"})
    assert "k3y" not in str(e.value) and "/missing" in str(e.value)


def test_rate_limit_waits_between_requests():
    waits = []
    http = Http(min_interval=5, sleep=waits.append,
                transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    http.get("https://a.test"), http.get("https://a.test")
    assert len(waits) == 1 and 4.5 < waits[0] <= 5


def test_near_duplicates_need_the_same_numbers():
    a = fingerprint("Acme to open a transformer plant in Ohio, adding 400 jobs in the region", "")
    b = fingerprint("Acme to open transformer plant in Ohio, adding 400 jobs in the region", "")
    c = fingerprint("Acme to open a transformer plant in Ohio, adding 900 jobs in the region", "")
    assert find_near_duplicate(b, {7: a}) == 7
    assert find_near_duplicate(c, {7: a}) is None


# --- each source


def news_item(id, title, **changes):
    return dict(id=str(id), title=title, description="Body", publisher={"name": "Wire"}, tickers=["ACME"],
                article_url="https://n.test/1", published_utc=ago(hours=2)) | changes


def test_news_pages_and_marks_near_copies(sessions, settings, env, web):
    long = "Acme wins a contract to supply 40 large transformers to a utility in the Midwest"
    web.add("/v2/reference/news", {"results": [news_item(1, long)],
                                   "next_url": "https://api.massive.com/v2/more?cursor=p2"})
    web.add("cursor=p2", {"results": [news_item(2, long + " region")]})
    run = collect(sessions, settings, env, web, "massive_news")
    first, second = rows(sessions, Evidence)
    assert (run.received, run.added) == (2, 2)
    assert (first.text, first.author, first.tickers) == ("Body", "Wire", ["ACME"])
    assert second.duplicate_of == first.id
    assert all(r.headers["authorization"] == "Bearer k3y" for r in web.requests)


def test_the_key_is_not_sent_to_another_host(sessions, settings, env, web):
    web.add("/v2/reference/news", {"results": [], "next_url": "https://evil.test/v2"})
    run = run_collector(sessions, settings, env, "massive_news", make_http=web)
    assert run.status == "failed" and len(web.requests) == 1


def test_first_run_rebuilds_history_and_later_runs_date_rows_now(sessions, settings, env, web):
    web.add("/v2/reference/news", {"results": [news_item(1, "One")]})
    collect(sessions, settings, env, web, "massive_news")
    web.add("/v2/reference/news", {"results": [news_item(1, "One"), news_item(2, "Two")]})
    run = collect(sessions, settings, env, web, "massive_news")
    old, new = rows(sessions, Evidence)
    assert (run.received, run.added) == (2, 1)
    assert old.backfilled and old.first_seen_at == NOW - timedelta(hours=2)
    assert not new.backfilled and new.first_seen_at >= NOW


def day_of_prices(*symbols):
    return {"results": [dict(T=s, o=1, h=2, l=0.5, c=1.5, v=1000, n=10, vw=1.2) for s in symbols]}


def test_prices_cover_each_finished_day_once(sessions, settings, env, web, monkeypatch):
    monkeypatch.setattr(massive, "FEWEST_STOCKS", 2)
    settings.collectors["massive_prices"].lookback_days = 7
    holiday = next(d for i in range(2, 6) if (d := NOW.date() - timedelta(days=i)).weekday() < 5)
    web.add("/grouped/", day_of_prices("SPY", "ACME"))
    web.add(f"/stocks/{holiday}", {"resultsCount": 0})
    collect(sessions, settings, env, web, "massive_prices")
    days = [date.fromisoformat(r.url.path.rsplit("/", 1)[1]) for r in web.requests]
    assert days == sorted(days) and all(d.weekday() < 5 for d in days)
    assert all(r.url.params["adjusted"] == "false" for r in web.requests)
    assert len(rows(sessions, Bar)) == 2 * (len(days) - 1)
    before = len(web.requests)
    collect(sessions, settings, env, web, "massive_prices")
    assert [r.url.path[-10:] for r in web.requests[before:]] == [str(holiday)]


def test_prices_wait_for_the_latest_day_but_not_for_an_older_one(sessions, settings, env, web, monkeypatch):
    monkeypatch.setattr(massive, "FEWEST_STOCKS", 1)
    refused = httpx.Response(403, json={"status": "NOT_AUTHORIZED"})
    web.add("/grouped/", refused)
    assert run_collector(sessions, settings, env, "massive_prices", make_http=web).status == "failed"
    latest = max(NOW.date() - timedelta(days=i) for i in range(5)
                 if (NOW - timedelta(days=i)).weekday() < 5
                 and massive.new_york((NOW - timedelta(days=i)).date(), 20, 15) <= NOW)
    web.add("/grouped/", day_of_prices("SPY"))
    web.add(f"/stocks/{latest}", refused)
    collect(sessions, settings, env, web, "massive_prices")
    assert latest not in {b.start.date() for b in rows(sessions, Bar)}


def test_an_incomplete_day_of_prices_is_a_failure(sessions, settings, env, web):
    web.add("/grouped/", day_of_prices("SPY"))
    run = run_collector(sessions, settings, env, "massive_prices", make_http=web)
    assert run.status == "failed" and "only 1 stocks" in run.error and rows(sessions, Bar) == []


def test_splits_store_new_shares_per_old_share(sessions, settings, env, web):
    web.add("/stocks/v1/splits", {"results": [
        dict(ticker="ACME", execution_date="2026-12-10", split_from=20, split_to=1,
             adjustment_type="reverse_split")]})
    collect(sessions, settings, env, web, "massive_splits")
    (row,) = rows(sessions, Observation)
    assert (row.series, row.entity, row.value) == ("split", "ACME", Decimal("0.05"))


def test_tickers_are_listed_once(sessions, settings, env, web, monkeypatch):
    web.add("/v3/reference/tickers", {"results": [dict(ticker="ACME", name="Acme", type="CS",
                                                       primary_exchange="XNYS")]})
    assert run_collector(sessions, settings, env, "massive_tickers", make_http=web).status == "failed"
    monkeypatch.setattr(massive, "FEWEST_STOCKS", 1)
    collect(sessions, settings, env, web, "massive_tickers")
    assert collect(sessions, settings, env, web, "massive_tickers").added == 0
    assert [(a.symbol, a.kind) for a in rows(sessions, Asset)] == [("ACME", "CS")]


FILING = """<SEC-DOCUMENT>0000000007-26-000001.txt
<ACCEPTANCE-DATETIME>20261217163021
CONFORMED SUBMISSION TYPE:\t8-K
ITEM INFORMATION:\t\tRegulation FD Disclosure
ITEM INFORMATION:\t\tFinancial Statements and Exhibits
\t\tCOMPANY CONFORMED NAME:\t\t\tACME CORP
</SEC-HEADER>
<DOCUMENT>
<TYPE>8-K
<TEXT><html><body><p>See Exhibit 99.1.</p></body></html></TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-10.1
<TEXT>A long lease</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-99.1
<TEXT><p>Acme will restart its film line.</p></TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>GRAPHIC
<TEXT>begin 644 logo.jpg</TEXT>
</DOCUMENT>
"""


def sec_feed(*accessions):
    entries = "".join(f"""<entry><title>8-K - ACME CORP (0000000007) (Filer)</title>
        <link rel="alternate" type="text/html"
          href="https://www.sec.gov/Archives/edgar/data/7/{a.replace('-', '')}/{a}-index.htm"/>
        <updated>{ago(minutes=5)}</updated>
        <category scheme="https://www.sec.gov/" label="form type" term="8-K"/>
        <id>urn:tag:sec.gov,2008:accession-number={a}</id></entry>""" for a in accessions)
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Latest</title>{entries}</feed>'


def test_sec_filings_keep_the_main_document_and_the_press_release(sessions, settings, env, web):
    web.add("company_tickers.json", {"0": {"cik_str": 7, "ticker": "ACME", "title": "Acme"}})
    web.add("browse-edgar", sec_feed())
    web.add("type=8-K", sec_feed("0000000007-26-000001", "0000000007-26-000001"))
    web.add("0000000007-26-000001.txt", FILING)
    collect(sessions, settings, env, web, "sec_filings")
    collect(sessions, settings, env, web, "sec_filings")
    (row,) = rows(sessions, Evidence)
    assert row.title == "ACME CORP: 8-K (Regulation FD Disclosure; Financial Statements and Exhibits)"
    assert "restart its film line" in row.text and "See Exhibit" in row.text
    assert "lease" not in row.text and "logo" not in row.text
    assert row.tickers == ["ACME"]
    assert row.published_at == datetime(2026, 12, 17, 21, 30, 21, tzinfo=UTC)  # filed in New York time
    assert sum("000001.txt" in str(r.url) for r in web.requests) == 1  # not downloaded twice
    assert web.requests[0].headers["user-agent"] == "Test test@example.test"


def test_sec_download_stops_at_the_first_attachment_that_is_not_text():
    def chunks():
        yield FILING.encode()
        raise AssertionError("read past the text")
    http = Http(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=chunks())))
    assert http.get("https://a.test", stop=lambda t: b"<TYPE>GRAPHIC" in t).content == FILING.encode()


def test_sec_history_comes_from_the_daily_indexes(sessions, settings, env, web):
    day = NOW.date() - timedelta(days=7)
    day -= timedelta(days=max(0, day.weekday() - 4))
    web.add("company_tickers.json", {})
    web.add("/index.json", {"directory": {"item": [{"name": f"master.{day:%Y%m%d}.idx"}]}})
    web.add("master.", "Description: x\nCIK|Company Name|Form Type|Date Filed|File Name\n-----\n"
                       "7|ACME CORP|8-K|20261217|edgar/data/7/0000000007-26-000001.txt\n"
                       "8|OTHER|4|20261217|edgar/data/8/0000000008-26-000001.txt\n")
    web.add("0000000007-26-000001.txt", FILING)
    since = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)
    collect(sessions, settings, env, web, "sec_filings", since=since)
    (row,) = rows(sessions, Evidence)
    assert row.backfilled and row.first_seen_at == row.published_at


def test_sec_facts_are_public_the_day_after_filing(sessions, settings, env, web):
    settings.watchlist = ["ACME"]
    web.add("company_tickers.json", {"0": {"cik_str": 7, "ticker": "ACME", "title": "Acme"}})
    web.add("CIK0000000007.json", {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2026-07-01", "end": "2026-09-30", "val": -5, "accn": "a-1", "filed": "2026-10-29"}]}}}}})
    collect(sessions, settings, env, web, "sec_facts")
    (row,) = rows(sessions, Observation)
    assert (row.series, row.entity, row.value) == ("NetIncomeLoss:USD", "ACME", -5)
    assert row.first_seen_at == datetime(2026, 10, 30, 4, tzinfo=UTC)


def test_fred_keeps_every_revision(sessions, settings, env, web):
    settings.fred_series, settings.fred_market_series = ["PAYEMS"], []
    web.add("stlouisfed", {"count": 3, "observations": [
        {"date": "2026-10-01", "realtime_start": "2026-11-06", "realtime_end": "2026-12-03", "value": "100"},
        {"date": "2026-10-01", "realtime_start": "2026-12-04", "realtime_end": "9999-12-31", "value": "90"},
        {"date": "2026-11-01", "realtime_start": "2026-12-04", "realtime_end": "9999-12-31", "value": "."}]})
    collect(sessions, settings, env, web, "fred")
    first, revised = rows(sessions, Observation)
    assert (first.value, revised.value) == (Decimal(100), Decimal(90))
    assert first.first_seen_at < datetime(2026, 11, 8, tzinfo=UTC) < revised.first_seen_at


def rss(link, title):
    when = (NOW - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><item><title>{title}</title>'
            f"<link>{link}</link><pubDate>{when}</pubDate></item></channel></rss>")


def test_government_reads_feeds_and_the_federal_register(sessions, settings, env, web):
    web.add("press_all.xml", rss("https://www.federalreserve.gov/a.htm", "Rate decision"))
    web.add("press.xml", rss("https://www.sec.gov/b.htm", "New rule"))
    web.add("a.htm", "<html><nav>Menu</nav><div id='article'>The Committee decided.</div></html>")
    web.add("b.htm", "<html><main>The Commission voted.</main></html>")
    doc = dict(type="Presidential Document", title="Adjusting Tariffs", abstract=None, document_number="26-1",
               html_url="https://fr.test/1", pdf_url="https://www.govinfo.gov/content/pkg/FR-1/pdf/26-1.pdf",
               publication_date=(NOW - timedelta(days=1)).date().isoformat())
    web.add("documents.json", {"count": 0})  # the reply when nothing matches has no results
    web.add("PRESDOCU", {"results": [doc], "next_page_url": None})
    web.add("/FR-1/html/26-1.htm", "By the authority vested in me")
    collect(sessions, settings, env, web, "government")
    run = collect(sessions, settings, env, web, "government")
    found = rows(sessions, Evidence)
    assert run.received == 0
    told = {r.url.host for r in web.requests if "example.test" in r.headers["user-agent"]}
    assert told == {"www.sec.gov"}
    assert [(r.source, r.text) for r in found] == [
        ("federal_reserve", "The Committee decided."), ("sec_press", "The Commission voted."),
        ("federal_register", "By the authority vested in me")]


def test_gdelt_waits_for_a_day_to_settle(sessions, settings, env, web):
    settings.topics = {"tariffs": settings.topics["tariffs"]}
    day = NOW - timedelta(days=5)
    web.add("gdeltproject", {"timeline": [{"series": "Article Count", "data": [
        {"date": day.strftime("%Y%m%dT000000Z"), "value": 12, "norm": 3000},
        {"date": NOW.strftime("%Y%m%dT000000Z"), "value": 1, "norm": 50}]}]})
    run = collect(sessions, settings, env, web, "gdelt")
    assert "no data for" in run.error and str(day.date()) not in run.error
    assert [(r.series, r.entity, r.value, r.period_end) for r in rows(sessions, Observation)] == [
        ("articles", "tariffs", 12, day.date()), ("all_articles", "tariffs", 3000, day.date())]


def test_gdelt_plain_text_error_is_a_failure(sessions, settings, env, web):
    web.add("gdeltproject", "Your query was too short.")
    run = run_collector(sessions, settings, env, "gdelt", make_http=web)
    assert run.status == "failed" and "too short" in run.error


def test_gdelt_saves_the_other_topics_when_one_fails(sessions, settings, env, web):
    day = NOW - timedelta(days=5)
    good = {"timeline": [{"series": "Article Count", "data": [
        {"date": day.strftime("%Y%m%dT000000Z"), "value": 12, "norm": 3000}]}]}
    web.add("gdeltproject", ["Your query was too short.", good])
    run = run_collector(sessions, settings, env, "gdelt", make_http=web)
    assert run.status == "failed" and run.error.count("too short") == 1
    assert {r.entity for r in rows(sessions, Observation)} == set(list(settings.topics)[1:])


def test_gdelt_asks_again_only_for_topics_without_the_latest_day(sessions, settings, env, web):
    last = NOW - timedelta(days=1, hours=6)
    good = {"timeline": [{"series": "Article Count", "data": [
        {"date": (last - timedelta(days=i)).strftime("%Y%m%dT000000Z"), "value": 12, "norm": 3000}
        for i in range(3)]}]}
    web.add("gdeltproject", ["Too many requests.", good])
    assert run_collector(sessions, settings, env, "gdelt", make_http=web).status == "failed"
    asked = len(web.requests)
    run = run_collector(sessions, settings, env, "gdelt", make_http=web)
    assert len(web.requests) == asked + 1 and not run.error
    assert {r.entity for r in rows(sessions, Observation)} == set(settings.topics)


def test_share_counts_are_fetched_weekly_for_companies_in_the_chains(sessions, settings, env, web):
    settings.watchlist = ["ACME", "GONE"]
    web.add("tickers/ACME", {"results": {"weighted_shares_outstanding": 2_000, "share_class_shares_outstanding": 500}})
    web.add("tickers/GONE", {"results": {}})
    run = collect(sessions, settings, env, web, "massive_shares")
    assert run.error == "no share count for GONE"
    assert [(r.series, r.entity, r.value) for r in rows(sessions, Observation)] == [("shares_outstanding", "ACME", 2_000)]
    collect(sessions, settings, env, web, "massive_shares")
    assert [r.url.path for r in web.requests].count("/v3/reference/tickers/ACME") == 1


def test_short_interest_is_dated_by_publication(sessions, settings, env, web, monkeypatch):
    web.add("/short-interest", {"results": [dict(
        ticker="ACME", settlement_date="2026-11-30", short_interest=58_450_000,
        avg_daily_volume=9_000_000, days_to_cover=6.5)]})
    run = run_collector(sessions, settings, env, "massive_short_interest", make_http=web)
    assert "incomplete" in run.error and rows(sessions, Observation) == []
    monkeypatch.setattr(massive, "FEWEST_STOCKS", 1)
    collect(sessions, settings, env, web, "massive_short_interest")
    found = {r.series: r for r in rows(sessions, Observation)}
    assert found["short_shares"].value == 58_450_000 and found["days_to_cover"].value == Decimal("6.5")
    seen = found["short_shares"].first_seen_at.date()
    assert seen == massive.published_by(date(2026, 11, 30)) == date(2026, 12, 14)
    collect(sessions, settings, env, web, "massive_short_interest")
    assert web.requests[-1].url.params["settlement_date.gte"] == "2026-12-01"


def test_x_stays_inside_the_daily_cap_and_stores_no_identities(sessions, settings, env, web):
    settings.x_daily_post_cap = 25
    settings.collectors["x"].interval_minutes = 1440  # one run left today
    post = lambda i: dict(id=str(i), text=f"$ACME up, says @someone {i}", created_at=ago(hours=1), author_id="42")
    web.add("api.x.com", [{"data": [post(i) for i in range(20)], "meta": {}}, {"meta": {"result_count": 0}}])
    run = collect(sessions, settings, env, web, "x")
    assert run.billed_items == 20 and len(web.requests) == 1  # only 5 left, below X's smallest page
    assert web.requests[0].url.params["max_results"] == "25"
    row = rows(sessions, Evidence)[0]
    assert "@user" in row.text and "someone" not in row.text and row.author not in (None, "42")
    collect(sessions, settings, env, web, "x")
    assert len(web.requests) == 1


def test_x_counts_a_failed_call_against_the_cap(sessions, settings, env, web):
    settings.collectors["x"].interval_minutes = 1440
    web.add("api.x.com", httpx.Response(503))
    run = run_collector(sessions, settings, env, "x", make_http=web)
    assert run.status == "failed" and run.billed_items == 100 and len(web.requests) == 1


# --- Bluesky


def event(seq, body="ransomware hits a hospital", op="create", rkey="r1", age=0, **record):
    when = (datetime.now(UTC) - timedelta(seconds=age)).isoformat().replace("+00:00", "Z")
    payload = {"$type": "network.bsky.jetstream.subscribeEvents#commit", "did": "did:plc:abc", "seq": seq,
               "time": when, "operation": op, "collection": "app.bsky.feed.post", "rkey": rkey}
    if op != "delete":
        payload["record"] = {"text": body, "langs": ["en"]} | record
    return {"$type": "message", "payload": payload}


def test_bluesky_keeps_matching_posts_and_erases_deleted_ones(sessions, settings, env, web, monkeypatch):
    cursors = []

    def play(*events):
        monkeypatch.setattr(bluesky, "stream", lambda cursor: cursors.append(cursor) or iter(events))
        return collect(sessions, settings, env, web, "bluesky")

    play(event(1, age=60), event(2, "nothing relevant", rkey="r2", age=59),
         event(3, "ransomware ist da", rkey="r3", age=58, langs=["de"]), event(4, "cyberattacker", rkey="r4"))
    (row,) = rows(sessions, Evidence)
    assert row.topics == ["cyberattacks"] and "did:plc" not in f"{row.external_id}{row.author}{row.url}"
    play(event(4, "x", rkey="r5", age=30), event(5, op="delete", rkey="r1"))
    (row,) = rows(sessions, Evidence)
    assert row.text == "" and row.withdrawn_at and row.topics == ["cyberattacks"]
    assert cursors[1] == 4


def test_bluesky_reports_a_gap_it_could_not_replay(sessions, settings, env, web, monkeypatch):
    for events in ([event(1)], [event(900)]):
        monkeypatch.setattr(bluesky, "stream", lambda cursor, events=events: iter(events))
        run = collect(sessions, settings, env, web, "bluesky")
        with sessions.begin() as s:
            s.execute(text("update collector_states set state = state || jsonb_build_object('time', "
                           "to_char(now() - interval '3 hours', 'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"')) "
                           "where collector = 'bluesky'"))
    assert "no Bluesky data for" in run.error


def test_bluesky_stream_speaks_websocket(monkeypatch):
    paths = []

    def handler(socket):
        paths.append(socket.request.path)
        socket.send(json.dumps(event(7)))

    with serve(handler, "127.0.0.1", 0) as server:
        import threading
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(bluesky, "URL", f"ws://127.0.0.1:{server.socket.getsockname()[1]}/sub")
        assert next(bluesky.stream(5))["payload"]["seq"] == 7
        server.shutdown()
    assert "cursor=5" in paths[0] and "collections=app.bsky.feed.post" in paths[0]


# --- running, health and retention


def test_a_collector_cannot_overlap_itself(sessions, settings, env, web):
    with sessions() as other:
        other.execute(text("select pg_advisory_lock(hashtext('collector:gdelt'))"))
        with pytest.raises(AlreadyRunning):
            run_collector(sessions, settings, env, "gdelt", make_http=web)
    other.close()


def test_failure_keeps_the_old_starting_point(sessions, settings, env, web):
    web.add("/v2/reference/news", {"results": []})
    first = collect(sessions, settings, env, web, "massive_news")
    web.add("/v2/reference/news", httpx.Response(500))
    assert run_collector(sessions, settings, env, "massive_news", make_http=web).status == "failed"
    web.add("/v2/reference/news", {"results": []})
    third = collect(sessions, settings, env, web, "massive_news")
    assert third.since == first.started_at - timedelta(hours=1)


def test_only_social_text_can_be_erased(sessions, settings, env, web):
    web.add("/v2/reference/news", {"results": [news_item(1, "One")]})
    collect(sessions, settings, env, web, "massive_news")
    with sessions.begin() as s:
        assert withdraw_posts(s) == 0
    with pytest.raises(DBAPIError, match="cannot be changed"), sessions.begin() as s:
        s.execute(text("update evidence set title = '', text = '', withdrawn_at = now()"))


def test_old_posts_are_erased_on_schedule(sessions, settings, env, web, monkeypatch):
    old = event(1, age=8 * 86400)
    monkeypatch.setattr(bluesky, "stream", lambda c: iter([old, event(2, rkey="r2")]))
    collect(sessions, settings, env, web, "bluesky")
    assert health.erase_old_posts(sessions, settings) == 1
    assert [bool(r.text) for r in rows(sessions, Evidence)] == [False, True]


def record(sessions, name, hours_ago, status="succeeded", added=1):
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    with sessions.begin() as s:
        s.add(CollectorRun(collector=name, since=when, started_at=when, finished_at=when,
                           status=status, received=added, added=added))


def test_health_flags_silence_and_missing_keys(sessions, settings, env):
    env.fred_api_key = None
    record(sessions, "massive_news", 0.01)
    record(sessions, "gdelt", 30)                    # runs every 12 hours
    record(sessions, "sec_filings", 200)             # last time anything was new
    record(sessions, "sec_filings", 0.01, added=0)
    report = {r.name: r for r in health.check_health(sessions, settings, env)}
    assert set(report) == set(COLLECTORS) == set(settings.collectors)
    assert report["massive_news"].state == "ok"
    assert "no recent success" in report["gdelt"].detail
    assert "nothing new" in report["sec_filings"].detail
    assert (report["fred"].state, report["fred"].detail) == ("not set", "needs FRED_API_KEY")
    assert report["x"].state == "not set"


def test_due_respects_each_interval(sessions, settings, env):
    record(sessions, "massive_news", 1.2)
    record(sessions, "gdelt", 0.2)
    record(sessions, "fred", 1, status="failed")  # retried after a tenth of its 6 hours
    ready = health.due(sessions, settings, env)
    assert "massive_news" in ready and "fred" in ready and "gdelt" not in ready and "x" not in ready


def test_alerts_are_sent_once_per_change(sessions, settings, env, web):
    web.add("api.telegram.org", {"ok": True})
    record(sessions, "gdelt", 30)
    only = lambda: [r for r in health.check_health(sessions, settings, env) if r.name == "gdelt"]
    alert_on_changes(sessions, env, only(), web())
    alert_on_changes(sessions, env, only(), web())
    record(sessions, "gdelt", 0)
    alert_on_changes(sessions, env, only(), web())
    sent = [json.loads(r.content)["text"] for r in web.requests]
    assert len(sent) == 2 and "no recent success" in sent[0] and "working again" in sent[1]


def test_failed_alert_hides_the_token_and_is_tried_again(sessions, settings, env, web):
    record(sessions, "gdelt", 30)
    report = [r for r in health.check_health(sessions, settings, env) if r.name == "gdelt"]
    with pytest.raises(SourceError) as e:
        alert_on_changes(sessions, env, report, web())
    assert "k3y" not in str(e.value)
    web.add("api.telegram.org", {"ok": True})
    alert_on_changes(sessions, env, report, web())
    assert len(web.requests) == 2


def test_coverage_counts_rows_repeats_and_gaps(sessions, settings, env, web):
    web.add("/v2/reference/news", {"results": [news_item(1, "One")]})
    collect(sessions, settings, env, web, "massive_news")
    collect(sessions, settings, env, web, "massive_news")
    dates, table, summary = health.coverage(sessions, 5)
    assert len(dates) == 5 and sum(table["massive_news"].values()) == 1
    (row,) = summary
    assert (row.ok, row.received, row.added) == (2, 2, 1)


def test_coverage_uses_spy_bars_as_the_trading_calendar(sessions):
    starts = [datetime(2026, 12, day, 5, tzinfo=UTC) for day in (23, 24, 28)]
    with sessions.begin() as s:
        s.add_all(Bar(symbol="SPY", timeframe="1Day", feed="US", start=start, open=1, high=1, low=1, close=1,
                      volume=1, first_seen_at=start + timedelta(hours=16), backfilled=False) for start in starts)
    dates, table, _ = health.coverage(sessions, 2)
    assert dates == [date(2026, 12, 24), date(2026, 12, 28)]
    assert table["bars 1Day"] == {date(2026, 12, 24): 1, date(2026, 12, 28): 1}


def test_release_calendar_skips_daily_series_and_marks_moved_dates(sessions, settings, env, web):
    settings.fred_series = ["CPIAUCSL", "CPILFESL", "DGS10"]
    soon, later = (NOW.date() + timedelta(days=d) for d in (5, 9))
    web.add("series/release", {"releases": [{"id": 10, "name": "Consumer Price Index"}]})
    web.add("series_id=DGS10", {"releases": [{"id": 18, "name": "H.15"}]})
    web.add("release_id=18", {"release_dates": [
        {"release_id": 18, "date": str(NOW.date() + timedelta(days=d))} for d in range(20, 0, -1)]})
    web.add("release_id=10", [{"release_dates": [{"release_id": 10, "date": str(d)} for d in dates]}
                              for dates in ((soon, "2026-01-13"), (later, "2026-01-13"))])
    collect(sessions, settings, env, web, "fred_calendar")
    collect(sessions, settings, env, web, "fred_calendar")
    assert [(e.name, e.day, e.withdrawn_at is None) for e in rows(sessions, CalendarEvent)] == [
        ("Consumer Price Index", soon, False), ("Consumer Price Index", later, True)]


def test_a_daily_release_is_no_event_when_the_listed_year_ends_soon(sessions, settings, env, web):
    settings.fred_series = ["DFEDTARU", "CPIAUCSL"]
    web.add("series_id=DFEDTARU", {"releases": [{"id": 101, "name": "FOMC Press Release"}]})
    web.add("series_id=CPIAUCSL", {"releases": [{"id": 20, "name": "Consumer Price Index"}]})
    web.add("release_id=101", {"release_dates": [
        {"release_id": 101, "date": str(NOW.date() + timedelta(days=d))} for d in range(4, -40, -1)]})
    web.add("release_id=20", {"release_dates": [{"release_id": 20, "date": str(NOW.date() - timedelta(days=9))}]})
    run = collect(sessions, settings, env, web, "fred_calendar")
    assert rows(sessions, CalendarEvent) == []
    assert "Consumer Price Index" in run.error and "FOMC" not in run.error


def test_fomc_calendar_reads_the_decision_day(sessions, settings, env, web):
    year = NOW.year + 1
    meeting = ('<div class="fomc-meeting"><div class="fomc-meeting__month">{}</div>'
               '<div class="fomc-meeting__date">{}</div></div>')
    web.add("fomccalendars", f'<div class="panel"><h4>{year} FOMC Meetings</h4>'
            + meeting.format("January", "26-27") + meeting.format("Apr/May", "30-1*")
            + meeting.format("August", "22 (notation vote)") + "</div>")
    collect(sessions, settings, env, web, "fomc_calendar")
    assert sorted((e.day, e.name) for e in rows(sessions, CalendarEvent)) == [
        (date(year, 1, 27), "FOMC rate decision"), (date(year, 5, 1), "FOMC rate decision and projections")]


def test_annual_reports_are_fetched_once_and_dated_when_filed(sessions, settings, env, web):
    settings.watchlist = ["ACME"]
    raw = ("<ACCEPTANCE-DATETIME>20260225163000\nCONFORMED SUBMISSION TYPE:\t10-K\n"
           "COMPANY CONFORMED NAME:\tACME CORP\n<DOCUMENT>\n<TYPE>10-K\n<TEXT><p>Gridco is a customer.</p></TEXT>")
    web.add("company_tickers", {"0": {"cik_str": 7, "ticker": "ACME", "title": "Acme"}})
    web.add("submissions/CIK0000000007", {"sic": "3571", "sicDescription": "Computers", "filings": {"recent": {
        "accessionNumber": ["0000000007-26-000009", "0000000007-26-000002", "0000000007-25-000002"],
        "form": ["8-K", "10-K", "10-K"]}}})
    web.add("0000000007-26-000002.txt", raw)
    for _ in range(2):  # the second run is no longer a first run, and the date must still be the filing's
        collect(sessions, settings, env, web, "sec_annual")
    report, = rows(sessions, Evidence)
    assert (report.source, report.title, report.tickers) == ("sec_filings", "ACME CORP: 10-K", ["ACME"])
    assert report.backfilled and report.first_seen_at == report.published_at


# --- official feeds, world headlines and Hacker News


def feed_of(*items):
    return '<rss version="2.0"><channel>' + "".join(
        f"<item><title>{t}</title><link>https://a.example/{t}</link><pubDate>{d:%a, %d %b %Y %H:%M:%S} +0000</pubDate>"
        f"<description>{text}</description></item>" for t, d, text in items) + "</channel></rss>"


def test_a_feed_that_fails_does_not_stop_the_others(sessions, settings, env, web):
    settings.feeds = {"good": "https://good.example/feed", "bad": "https://bad.example/feed"}
    web.add("good.example", feed_of(("long", NOW - timedelta(hours=2), "word " * 100), ("short", NOW - timedelta(hours=3), "A teaser")))
    web.add("a.example/short", "<main>" + "The whole page. " * 40 + "</main>")
    run = run_collector(sessions, settings, env, "official_feeds", make_http=web)
    assert run.status == "succeeded" and run.added == 2 and "bad:" in run.error and "good" not in run.error
    texts = {e.title: e.text for e in rows(sessions, Evidence)}
    assert texts["long"].startswith("word") and texts["short"].startswith("The whole page")
    # What the broken feed published in the meantime is not lost once it works again.
    web.add("bad.example", feed_of(("late", NOW - timedelta(hours=5), "word " * 100)))
    assert run_collector(sessions, settings, env, "official_feeds", make_http=web).added == 1
    settings.feeds = {"gone": "https://gone.example/feed"}
    assert run_collector(sessions, settings, env, "official_feeds", make_http=web).status == "failed"


def article(title, site="a.example", lang="en", **changes):
    return {"date": ago(hours=2), "url": f"https://{site}/{title.replace(' ', '-')}", "domain": site, "title": title,
            "desc": "More.", "lang": lang} | changes


def listing(*articles):
    return httpx.Response(200, content=gzip.compress("\n".join(json.dumps(a) for a in articles).encode()))


def test_world_headlines_are_filtered_and_counted_once(sessions, settings, env, web):
    web.add("gdeltproject", listing(
        article("Insulin shortage hits clinics | Site A"), article("Insulin shortage hits clinics - Site B", "b.example"),
        article("Star shines at gala"), article("Falta de insulina shortage", lang="es"),
        article("Old shortage", date=ago(days=40)), article("Odd shortage", url="javascript:alert(1)")))
    run = collect(sessions, settings, env, web, "world_news")
    saved, = rows(sessions, Evidence)
    assert (saved.kind, saved.author, saved.text, run.added) == ("news", "a.example", "More.", 1)
    asked = len(web.requests)
    collect(sessions, settings, env, web, "world_news")
    assert len(web.requests) - asked <= 1  # it goes on where it stopped


def test_only_some_headlines_are_kept_widespread_and_lone_ones(sessions, settings, env, web):
    settings.news.stories_per_hour = 1  # so 24 for the first day
    many = [article(f"Shortage number {n}", f"s{n}.example") for n in range(200)]
    web.add("gdeltproject", listing(*many, *(article("Shortage number 7", f"x{i}.example") for i in range(9))))
    collect(sessions, settings, env, web, "world_news")
    titles = {e.title for e in rows(sessions, Evidence)}
    assert 20 <= len(titles) <= 24 and "Shortage number 7" in titles


def test_missing_world_news_files_are_a_failure(sessions, settings, env, web):
    web.add("gdeltproject", httpx.Response(404))
    assert run_collector(sessions, settings, env, "world_news", make_http=web).status == "failed"


def test_hacker_news_stories_are_saved_once(sessions, settings, env, web):
    web.add("algolia", {"hits": [{"objectID": "5", "title": "A new battery", "created_at_i": int(NOW.timestamp()) - 9000}]})
    assert collect(sessions, settings, env, web, "hacker_news").added == 1
    assert rows(sessions, Evidence)[0].url == "https://news.ycombinator.com/item?id=5"
    assert collect(sessions, settings, env, web, "hacker_news").added == 0


def test_one_failed_try_is_no_alert(sessions, settings, env, web):
    web.add("algolia", [{"hits": [{"objectID": "5", "title": "New", "created_at_i": int(NOW.timestamp()) - 9000}]}, "busy"])
    collect(sessions, settings, env, web, "hacker_news")
    assert run_collector(sessions, settings, env, "hacker_news", make_http=web).status == "failed"
    row, = [h for h in health.check_health(sessions, settings, env) if h.name == "hacker_news"]
    assert row.state == "problem" and not row.overdue


FORM_4 = """<?xml version="1.0"?><ownershipDocument><issuer><issuerCik>0000000{cik}</issuerCik></issuer>
<reportingOwner><reportingOwnerId><rptOwnerName>DOE JANE</rptOwnerName></reportingOwnerId><reportingOwnerRelationship>
<isDirector>1</isDirector><officerTitle>CEO</officerTitle></reportingOwnerRelationship></reportingOwner><aff10b5One>0</aff10b5One>
<nonDerivativeTable><nonDerivativeTransaction><transactionDate><value>2026-12-01</value></transactionDate>
<transactionCoding><transactionCode>P</transactionCode></transactionCoding><transactionAmounts>
<transactionShares><value>1,000</value></transactionShares><transactionPricePerShare><value>12.5</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
<postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
</nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
FORM_13G = """<edgarSubmission xmlns="http://www.sec.gov/edgar/schedule13g"><issuerCik>0000000320</issuerCik>
<eventDateRequiresFilingThisStatement>12/31/2025</eventDateRequiresFilingThisStatement>
<coverPageHeaderReportingPersonDetails><reportingPersonName>Fund Parent</reportingPersonName>
<reportingPersonBeneficiallyOwnedAggregateNumberOfShares>700</reportingPersonBeneficiallyOwnedAggregateNumberOfShares><classPercent>7.1</classPercent></coverPageHeaderReportingPersonDetails>
<coverPageHeaderReportingPersonDetails><reportingPersonName>Fund Child</reportingPersonName>
<reportingPersonBeneficiallyOwnedAggregateNumberOfShares>300</reportingPersonBeneficiallyOwnedAggregateNumberOfShares><classPercent>3</classPercent></coverPageHeaderReportingPersonDetails></edgarSubmission>"""


def test_sec_events(sessions, settings, env, web):
    with sessions.begin() as s:
        s.add(Watched(ticker="ACME", added_at=NOW))
    web.add("company_tickers", {"0": {"cik_str": 320, "ticker": "ACME", "title": "Acme"}})
    filings = [("1", "8-K", "2.02,9.01", ago(days=3)), ("2", "8-K", "5.02", ago(days=4)), ("3", "4", "", ago(days=5)), ("4", "4", "", ago(days=6)),
               ("5", "SCHEDULE 13G", "", ago(days=7)), ("6", "4", "", ago(days=8)), ("7", "8-K", "2.02", ago(days=4 * 366))]
    web.add("submissions/", {"sic": "3571", "sicDescription": "Computers", "filings": {"recent": {
        "accessionNumber": [f[0] for f in filings], "form": [f[1] for f in filings], "items": [f[2] for f in filings],
        "acceptanceDateTime": [f[3] for f in filings], "primaryDocument": ["xsl/doc.xml"] * len(filings)}}})
    web.add("/320/3/doc.xml", FORM_4.replace("{cik}", "320"))
    web.add("/320/4/doc.xml", FORM_4.replace("{cik}", "999"))  # this company's own holding in another one
    web.add("/320/5/doc.xml", FORM_13G)
    web.add("/320/6/doc.xml", "<html>broken")
    run = collect(sessions, settings, env, web, "sec_events")
    assert run.status == "succeeded" and "1 filings could not be read, such as 6" in run.error
    with sessions() as s:
        rows = {e.accession: e for e in s.scalars(select(CompanyEvent))}
    with sessions() as s:
        assert s.scalars(select(CompanyCode.code)).all() == [3571]
    assert {a: e.kind for a, e in rows.items()} == {"1": "results", "3": "insider", "4": "other", "5": "owner"}
    assert rows["3"].data == {"name": "DOE JANE", "role": "CEO", "plan": False, "trades": [
        {"day": "2026-12-01", "code": "P", "got": True, "shares": 1000, "price": 12.5, "left": 5000}]}
    assert rows["5"].data == {"name": "Fund Parent", "percent": 7.1, "shares": 700, "day": "2025-12-31", "active": False}

    before = len(web.requests)
    collect(sessions, settings, env, web, "sec_events")
    assert sum("doc.xml" in str(r.url) for r in web.requests[before:]) == 1  # only the broken one is tried again


def test_massive_dividends(sessions, settings, env, web):
    web.add("/stocks/v1/dividends", {"results": [
        {"ticker": "ACME", "ex_dividend_date": "2027-01-04", "pay_date": "2027-02-01", "cash_amount": 0.255, "currency": "USD", "frequency": 4},
        {"ticker": "NONE", "ex_dividend_date": "2027-01-04", "cash_amount": 0}]})
    for _ in range(2):
        assert collect(sessions, settings, env, web, "massive_dividends").status == "succeeded"
    with sessions() as s:
        paid = s.scalars(select(Dividend)).one()
    assert (paid.ticker, paid.ex_day, paid.amount, paid.a_year) == ("ACME", date(2027, 1, 4), Decimal("0.255"), 4)


def test_bank_of_canada(sessions, settings, env, web):
    web.add("FX_RATES_DAILY", {"observations": [{"d": "2026-12-23", "FXUSDCAD": {"v": "1.3702"}, "FXEURCAD": {"v": "1.6011"}},
                                                {"d": "2026-12-24", "FXUSDCAD": {"v": "1.3699"}, "FXEURCAD": {}}]})
    assert collect(sessions, settings, env, web, "bank_of_canada").status == "succeeded"
    with sessions() as s:
        rows = [(o.entity, o.period_end.day, float(o.value)) for o in s.scalars(select(Observation).order_by(Observation.entity, Observation.period_end))]
    assert rows == [("EUR", 23, 1.6011), ("USD", 23, 1.3702), ("USD", 24, 1.3699)]
    web.add("FX_RATES_DAILY", {"observations": []})
    assert run_collector(sessions, settings, env, "bank_of_canada", make_http=web).status == "failed"


def test_world_bank(sessions, settings, env, web):
    def reply(value):
        return httpx.Response(200, json=[{"page": 1}, [{"countryiso3code": "CAN", "date": "2025", "value": value}, {"countryiso3code": "CAN", "date": "2024", "value": None}]])
    web.add("api.worldbank.org", reply(1.5))
    assert collect(sessions, settings, env, web, "world_bank").added == 4
    assert collect(sessions, settings, env, web, "world_bank").added == 0
    web.add("NY.GDP.MKTP.KD.ZG", reply(1.7))  # a correction
    assert collect(sessions, settings, env, web, "world_bank").added == 1
    web.add("api.worldbank.org", httpx.Response(200, json=[{"message": "bad"}]))
    assert run_collector(sessions, settings, env, "world_bank", make_http=web).status == "failed"


def test_geopolitical_risk(sessions, settings, env, web):
    day = (NOW - timedelta(days=20)).date()
    web.add("ai_gpr_data_daily", httpx.Response(200, text=f"Date,GPR_AI,GPR_OIL\n1960-01-01,1,1\n{day},120.5,\n"))
    web.add("ai_gpr_country_monthly", httpx.Response(200, text=f"Date,GPR_AI,USA_all,USA_initiator\n{day},120,80.1,3\n"))
    collect(sessions, settings, env, web, "geopolitical_risk")
    with sessions() as s:
        assert {(o.series, o.entity, float(o.value)) for o in s.scalars(select(Observation))} == {("risk", "", 120.5), ("country_risk", "USA", 80.1)}


def test_shipping_lanes(sessions, settings, env, web):
    def page(day, more):
        return {"features": [{"attributes": {"date": day, "portid": "chokepoint1", "n_total": 50, "n_tanker": 9}}], "exceededTransferLimit": more}
    web.add("Daily_Chokepoints", [page("2026-12-01", True), page("2026-12-02", False)])
    assert collect(sessions, settings, env, web, "shipping_lanes").added == 4
    web.add("Daily_Chokepoints", {"error": {"code": 400, "message": "Cannot perform query"}})
    run = run_collector(sessions, settings, env, "shipping_lanes", make_http=web)
    assert run.status == "failed" and "Cannot perform query" in run.error


def deal_header(form, *parties):
    return httpx.Response(200, text="<pre>&lt;ACCEPTANCE-DATETIME&gt;20261222163605\n" + "".join(
        f"\n{role}:\n\tCOMPANY DATA:\n\t\tCOMPANY CONFORMED NAME:\t\t\t{name}\n\t\tCENTRAL INDEX KEY:\t\t\t<a>{cik:010}</a>\n\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tX [{sic}]\n"
        for role, name, cik, sic in parties) + "</pre>")


def test_sec_deals(sessions, settings, env, web):
    day = (NOW - timedelta(days=3)).strftime("%Y%m%d")
    web.add("company_tickers.json", {"0": {"cik_str": 11, "ticker": "ACME", "title": "Acme"}, "1": {"cik_str": 11, "ticker": "ACME-B", "title": "Acme"}})
    web.add("index.json", {"directory": {"item": [{"name": f"form.{day}.idx"}]}})
    web.add(f"form.{day}.idx", httpx.Response(200, text="""Form Type   Company Name      CIK     Date Filed  File Name
-------------
10-K             ACME INC              11     20261222    edgar/data/11/0000000001-26-000009.txt
425              ACME INC              11     20261222    edgar/data/11/0000000001-26-000001.txt
425              Buyer & Sons LLC      22     20261222    edgar/data/22/0000000001-26-000001.txt
SC TO-T/A        ACME INC              11     20261222    edgar/data/11/0000000001-26-000002.txt
425              A FUND                33     20261222    edgar/data/33/0000000001-26-000003.txt
"""))
    web.add("000000000126000001", deal_header("425", ("SUBJECT COMPANY", "ACME INC", 11, 3674), ("FILED BY", "Buyer &amp; Sons LLC", 22, 6770)))
    web.add("000000000126000002", httpx.Response(200, text="nothing of use"))
    run = collect(sessions, settings, env, web, "sec_deals")
    assert run.added == 1 and "0000000001-26-000002" in (run.error or "")
    with sessions() as s:
        filing = s.scalars(select(DealFiling)).one()
    assert (filing.form, filing.filed_at) == ("425", datetime(2026, 12, 22, 21, 36, 5, tzinfo=UTC))
    assert filing.parties == [{"cik": 11, "name": "ACME INC", "ticker": "ACME", "about": True, "shell": False},
                              {"cik": 22, "name": "Buyer & Sons LLC", "ticker": None, "about": False, "shell": True}]
    assert not any("26000003" in str(r.url) for r in web.requests)
    assert sum("/form." in str(r.url) for r in web.requests) == 1  # the other days have no index
    assert collect(sessions, settings, env, web, "sec_deals").added == 0
    web.add(f"form.{day}.idx", httpx.Response(200, text="Access denied"))
    assert run_collector(sessions, settings, env, "sec_deals", make_http=web).status == "failed"


def test_massive_crypto(sessions, settings, env, web):
    midnight = datetime(NOW.year, NOW.month, NOW.day, tzinfo=UTC)
    bars = [{"t": int((midnight - timedelta(days=d)).timestamp() * 1000), "c": 100.5 + d} for d in (2, 1, 0)]
    web.add("/v2/aggs/ticker/X:", {"results": bars})
    for added in (20, 0):  # today isn't over, so it is left out
        assert collect(sessions, settings, env, web, "massive_crypto").added == added
    web.add("/v2/aggs/ticker/X:", httpx.Response(403, json={"status": "NOT_AUTHORIZED"}))
    run = collect(sessions, settings, env, web, "massive_crypto")
    assert "currencies plan" in run.error
