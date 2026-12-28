"""The X feed: what a post is about, its cost, its alerts and what followed."""

from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_breaking import NOW, every, go, market  # noqa: F401
from test_collectors import env, web  # noqa: F401

from tradingdesk import posts
from tradingdesk.aftermath import coin_move, post_moves, score_posts
from tradingdesk.breaking import Names, stocks
from tradingdesk.config import MonitorConfig
from tradingdesk.monitor import pace
from tradingdesk.tables import BreakingRead, Evidence, Observation, XPost

USER = {"data": [{"id": "42", "username": "Somebody"}]}


@pytest.fixture
def listed(settings):
    settings.monitor.x_accounts = {"futures": ["somebody"]}
    return settings


def about(sessions, settings, text, group):
    with sessions() as s:
        names = Names(s, settings, stocks(s, settings, NOW))
    found = posts.links(text, group, names, settings.benchmarks)
    return [(x["market"], x["symbol"]) for x in found], posts.side(text, found)


@pytest.mark.parametrize("group, text, linked, side", [
    ("crypto", "Long $BTC here", [("crypto", "BTC")], "bullish"),
    ("crypto", "$WIF looks strong", [("crypto", "WIF")], "unclear"),
    ("stocks", "Bitcoin and ETH are up $50, $5M in fees", [("crypto", "BTC"), ("crypto", "ETH")], "unclear"),
    ("futures", "Shorting $CL into the close", [("futures", "CL")], "bearish"),
    ("futures", "gold looks heavy, short MGC", [("futures", "GC")], "bearish"),
    ("stocks", "the gold standard of oil paintings", [], "unclear"),
    ("stocks", "Oil futures jump", [("futures", "CL")], "unclear"),
    ("stocks", "Watching /ES and /MNQ", [("futures", "ES"), ("futures", "NQ")], "unclear"),
    ("stocks", "Bought $ACME today", [("stocks", "ACME")], "bullish"),
    ("stocks", "Bought $ACME 50c for Friday", [("options", "ACME")], "bullish"),
    ("options", "$ACME puts", [("options", "ACME")], "bearish"),
    ("options", "sold $ACME puts", [("options", "ACME")], "unclear"),
    ("options", "$SPX 0dte calls", [("options", "SPY")], "bullish"),
    ("stocks", "Acme is a long term hold", [("stocks", "ACME")], "unclear"),
    ("stocks", "Not long $ACME", [("stocks", "ACME")], "unclear"),
    ("stocks", "Target price hit, nice", [], "unclear"),
    ("stocks", "Long $ACME, short $BOLT", [("stocks", "ACME"), ("stocks", "BOLT")], "unclear"),
])
def test_what_a_post_is_about(market, settings, group, text, linked, side):  # noqa: F811
    assert about(market, settings, text, group) == (linked, side)


def feed(web, count=1, text="@friend shorting $CL now", age=9):  # noqa: F811
    web.add("/2/users/by", USER)
    web.add("search/recent", {"data": [dict(id=str(i), text=text, created_at=(NOW - timedelta(minutes=age)).isoformat(), author_id="42") for i in range(count)]})


def test_x_never_pays_for_more_than_the_cap(market, listed, env, web):  # noqa: F811
    listed.monitor.x_daily_post_cap = 25
    feed(web, 14)
    assert go(market, listed, env, web, "x_breaking").billed_items == 2  # the name is looked up once
    run = go(market, listed, env, web, "x_breaking")
    asked = web.requests[1].url.params
    assert run.billed_items == 14 and asked["max_results"] == "23" and "from:Somebody" in asked["query"]
    row = every(market, Evidence)[0]
    assert "friend" not in row.text and row.author not in (None, "42", "Somebody")
    assert "limit of paid posts" in go(market, listed, env, web, "x_breaking").error and len(web.requests) == 2


def test_looking_up_names_respects_the_cap_too(sessions, listed, env, web):  # noqa: F811
    listed.monitor.x_daily_post_cap = 1
    assert "limit of paid posts" in go(sessions, listed, env, web, "x_breaking").error and not web.requests


def test_an_unknown_account_is_reported_and_not_paid_for_again(sessions, listed, env, web):  # noqa: F811
    web.add("/2/users/by", {"errors": [{"title": "Not Found Error"}]})
    go(sessions, listed, env, web, "x_breaking")
    run = go(sessions, listed, env, web, "x_breaking")
    assert "somebody" in run.error and run.billed_items == 0 and len(web.requests) == 1


def collected(market, listed, env, web, **changes):  # noqa: F811
    feed(web, **changes)
    go(market, listed, env, web, "x_breaking"), go(market, listed, env, web, "x_breaking")
    posts.link(market, listed, NOW + timedelta(minutes=1))


def test_a_post_becomes_an_alert_without_its_text(market, listed, env, web):  # noqa: F811
    collected(market, listed, env, web)
    sent = []
    assert posts.tell(market, listed, sent.append, NOW) == 1 and posts.tell(market, listed, sent.append, NOW) == 0
    assert "@Somebody" in sent[0] and "Oil futures (CL)" in sent[0] and "bearish" in sent[0] and "not confirmed" in sent[0] and "shorting" not in sent[0]
    (row,) = every(market, XPost)
    assert (row.market, row.direction, row.account) == ("futures", "bearish", "Somebody") and "shorting" not in str(row.links)
    assert not every(market, BreakingRead)  # it never went through the news


def test_alerts_keep_to_their_limit_markets_and_age(market, listed, env, web):  # noqa: F811
    collected(market, listed, env, web, count=3)
    listed.monitor.x_alerts_per_day, sent = 2, []
    assert posts.tell(market, listed, sent.append, NOW) == 2 and posts.tell(market, listed, sent.append, NOW) == 0
    listed.monitor.x_alerts_per_day, listed.monitor.x_alert_markets = 40, ["crypto"]
    assert posts.tell(market, listed, sent.append, NOW) == 0
    listed.monitor.x_alert_markets = ["futures"]
    assert posts.tell(market, listed, sent.append, NOW + timedelta(hours=2)) == 0


def test_an_account_taken_off_the_list_is_left_out(market, listed, env, web):  # noqa: F811
    feed(web)
    go(market, listed, env, web, "x_breaking"), go(market, listed, env, web, "x_breaking")
    listed.monitor.x_accounts = {}
    assert posts.link(market, listed, NOW + timedelta(minutes=1)) == 0


def test_accounts_are_few_and_in_one_group_each(settings):
    given = settings.monitor.model_dump()
    for groups in ({"crypto": ["a"], "stocks": ["A"]}, {"crypto": [f"a{i}" for i in range(21)]}, {"bonds": ["a"]}):
        with pytest.raises(ValidationError):
            MonitorConfig(**given | {"x_accounts": groups})


def test_the_feed_is_as_fast_at_night(settings):
    sunday = datetime.fromisoformat("2026-12-27T08:00:00+00:00")
    assert pace(settings, "x_breaking", sunday) < pace(settings, "headlines", sunday)


def test_a_coin_starts_at_the_first_close_after_the_post():
    closes = {date(2026, 12, d): float(p) for d, p in ((1, 90), (2, 100), (3, 110), (7, 80))}
    m = coin_move(datetime.fromisoformat("2026-12-02T15:00:00+00:00"), closes)
    assert m.start == date(2026, 12, 2) and round(m.before, 3) == .111 and {n: round(v[0], 2) for n, v in m.after.items()} == {1: .1, 5: -.2}
    assert coin_move(datetime.fromisoformat("2026-12-05T15:00:00+00:00"), closes) is None


def test_repeating_a_call_counts_once(sessions, settings):
    day = (NOW - timedelta(days=3)).date()
    link = {"market": "crypto", "symbol": "BTC", "name": "Bitcoin", "follows": "BTC"}
    at = datetime.combine(day, datetime.min.time(), NOW.tzinfo) + timedelta(hours=3)
    said = [XPost(id=i, account="a", market="crypto", links=[link], direction="bearish", posted_at=at, seen_at=at) for i in range(3)]
    with sessions.begin() as s:
        s.add_all(Observation(source="massive_crypto", series="crypto_close", entity="BTC", period_start=d, period_end=d, value=v, first_seen_at=NOW)
                  for d, v in ((day, 100), (day + timedelta(days=1), 90)))
    with sessions() as s:
        found = post_moves(s, said, NOW)
    (one,) = score_posts(said, found, settings)
    assert (one.days, one.count, one.right) == (1, 1, 1.0) and .09 < one.lead < .1
