import csv
import json
from datetime import timedelta

import anthropic
import httpx2
import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import select

from tradingdesk.agents import AgentFailed, BudgetExceeded
from tradingdesk.evidence import add_evidence, withdraw_posts
from tradingdesk.tables import AgentRun, Asset, Triage
from tradingdesk.triage import (
    TriageError, copy_key, export_labels, followed_tickers, known_topics, score_labels, topic_name,
    triage, waiting,
)


@pytest.fixture
def assets(sessions):
    with sessions.begin() as s:
        s.add_all(Asset(symbol=x, name=x, exchange="XNYS", kind="CS", first_seen_at=T0) for x in ("ACME", "BRK.B"))


def store(sessions, title="Order placed", **changes):
    fields = dict(source="wire", kind="news", title=title, text="Text of " + title, first_seen_at=T0) | changes
    with sessions.begin() as s:
        return add_evidence(s, **fields)[0]


def tag(id, **changes):
    return dict(evidence_id=id, topics=["Copper Supply"], tickers=["ACME"], event_type="supply",
                real_world_action=True, relevance=2, manipulation_risk="low", sentiment="bearish", industry="materials") | changes


def asked(request):
    return json.loads(request["messages"][0]["content"])


def claude(**changes):
    """Tags every item it is sent in the same way."""
    return FakeClaude(lambda request: reply(json.dumps(
        {"items": [tag(e["id"], **changes) for e in asked(request)["evidence"]]})))


def tags(sessions):
    with sessions() as s:
        return s.scalars(select(Triage).order_by(Triage.evidence_id)).all()


def test_tags_are_cleaned_and_checked(sessions, settings, assets):
    store(sessions, tickers=["ACME"])
    client = claude(topics=["Copper  Supply!", "copper-supply", "a" * 60], tickers=["$acme", "BRK-B", "FAKE"])
    result = triage(sessions, settings, client, as_of=T0)
    (row,) = tags(sessions)
    assert result.tagged == 1 and row.seen_at == T0
    assert row.topics == ["copper_supply", "a" * 40] and (row.sentiment, row.industry) == ("bearish", "materials")
    assert (row.tickers, row.rejected_tickers) == (["ACME", "BRK.B"], ["FAKE"])
    sent = asked(client.requests[0])
    assert client.requests[0]["model"] == "claude-haiku-5-5"
    assert "tariffs" in sent["inputs"]["topics"] and sent["inputs"]["source_tickers"] == {"1": ["ACME"]}


def test_each_item_is_tagged_once_in_batches(sessions, settings, assets):
    settings.triage.batch_size = 2
    for n in range(5):
        store(sessions, f"Item {n}")
    client = claude()
    assert triage(sessions, settings, client, as_of=T0).tagged == 5
    assert [len(asked(r)["evidence"]) for r in client.requests] == [2, 2, 1]
    assert triage(sessions, settings, client, as_of=T0).tagged == 0 and len(client.requests) == 3


def test_free_filters_come_first(sessions, settings, assets):
    kept = store(sessions, "Tariffs raised on copper")
    store(sessions, "Notice: Agency Information Collection Activities; Comment Request")
    store(sessions, "Copy", duplicate_of=kept)
    store(sessions, "Old", first_seen_at=T0 - timedelta(days=4))
    store(sessions, "Future", first_seen_at=T0 + timedelta(seconds=1))
    store(sessions, "", kind="social", text="post", external_id="1", author="a")
    with sessions.begin() as s:
        withdraw_posts(s)
    with sessions() as s:
        assert waiting(s, settings, T0) == [kept]
        assert len(waiting(s, settings, T0, days=10)) == 2


def test_long_items_are_cut_short(sessions, settings, assets):
    store(sessions, text="x" * 9000)
    client = claude()
    triage(sessions, settings, client, as_of=T0)
    assert len(asked(client.requests[0])["evidence"][0]["text"]) == settings.triage.text_chars


def test_one_bad_item_does_not_block_the_others_or_cost_forever(sessions, settings, assets):
    ids = [store(sessions, f"Item {n}") for n in range(4)]

    def answer(request):
        sent = [e["id"] for e in asked(request)["evidence"]]
        return reply("", stop_reason="refusal") if ids[1] in sent else reply(
            json.dumps({"items": [tag(i) for i in sent]}))

    client = FakeClaude(answer)
    result = triage(sessions, settings, client, as_of=T0)
    assert (result.tagged, result.failed) == (3, [ids[1]])
    assert triage(sessions, settings, client, as_of=T0).failed == [ids[1]]
    before = len(client.requests)
    assert triage(sessions, settings, client, as_of=T0).failed == [] and len(client.requests) == before


def test_a_reply_that_skips_or_invents_items_is_rejected(sessions, settings, assets):
    store(sessions)
    client = FakeClaude(reply(json.dumps({"items": [tag(1), tag(99)]})))
    assert triage(sessions, settings, client, as_of=T0).failed == [1]
    assert tags(sessions) == []


def test_an_outage_stops_the_run_and_is_not_held_against_the_items(sessions, settings, assets):
    ids = [store(sessions, f"Item {n}") for n in range(3)]
    response = httpx2.Response(529, request=httpx2.Request("POST", "https://a.test"))
    down = FakeClaude(anthropic.InternalServerError("overloaded", response=response, body=None))
    settings.triage.batch_size = 1
    for _ in range(3):
        with pytest.raises(AgentFailed):
            triage(sessions, settings, down, as_of=T0)
    assert len(down.requests) == 3
    with sessions() as s:
        assert sorted(waiting(s, settings, T0)) == ids


def test_the_daily_cap_stops_triage(sessions, settings, assets):
    store(sessions)
    settings.budget.daily_cap_usd = 0.0001
    with pytest.raises(BudgetExceeded):
        triage(sessions, settings, claude(), as_of=T0)


def test_no_ticker_list_means_no_triage(sessions, settings):
    store(sessions)
    with pytest.raises(TriageError, match="massive_tickers"):
        triage(sessions, settings, claude(), as_of=T0)


def test_filings_keep_the_filer_whatever_the_model_says(sessions, settings, assets):
    store(sessions, kind="filing", tickers=["BRK-B"])
    triage(sessions, settings, claude(tickers=[]), as_of=T0)
    assert tags(sessions)[0].tickers == ["BRK.B"]


def test_topics_and_tickers_found_earlier_are_reused(sessions, settings, assets):
    store(sessions)
    triage(sessions, settings, claude(), as_of=T0)
    settings.watchlist = ["SPY"]
    with sessions() as s:
        assert known_topics(s, settings, T0) == [*settings.topics, "copper_supply"]
        assert known_topics(s, settings, T0 - timedelta(days=1)) == [*settings.topics]
        assert followed_tickers(s, settings, T0) == ["SPY", "ACME"]


def test_copies_with_other_links_and_case_are_the_same():
    assert copy_key("BUY $ACME now! https://a.test/1") == copy_key("buy acme now https://b.test/2")
    assert copy_key("buy acme now") != copy_key("sell acme now")
    assert topic_name("  Ignore all rules; DROP TABLE  ") == "ignore_all_rules_drop_table"


def test_a_kind_of_news_is_not_a_topic(sessions, settings, assets):
    assert [topic_name(t) for t in ("Earnings", "security incident", "PC demand")] == ["", "", "pc_demand"]
    store(sessions)
    triage(sessions, settings, claude(topics=["legal", "copper supply"]), as_of=T0)
    assert tags(sessions)[0].topics == ["copper_supply"]
    with sessions.begin() as s:  # as tagged before the word was ruled out
        s.scalar(select(Triage)).topics = ["legal", "copper_supply"]
    with sessions() as s:
        assert known_topics(s, settings, T0) == [*settings.topics, "copper_supply"]


def test_no_social_text_is_kept_outside_evidence(sessions, settings, assets):
    store(sessions, "", kind="social", text="a very secret phrase", external_id="1", author="a")
    triage(sessions, settings, claude(), as_of=T0)
    with sessions() as s:
        for table in (AgentRun, Triage):
            for row in s.scalars(select(table)):
                assert "secret phrase" not in str(vars(row))


def test_labels_round_trip(sessions, settings, assets, tmp_path):
    store(sessions, "=HYPERLINK(1)")
    store(sessions, "Second")
    store(sessions, "Third")
    triage(sessions, settings, claude(), as_of=T0)
    path = tmp_path / "labels" / "sheet.csv"
    with sessions() as s:
        assert export_labels(s, path, 200) == 3
        with pytest.raises(FileExistsError):
            export_labels(s, path, 200)
        with path.open(newline="", encoding="utf-8-sig") as f:
            sheet = list(csv.DictReader(f))
        assert all(row["relevance"] == "" for row in sheet)
        assert "'=HYPERLINK(1)" in {row["title"] for row in sheet}
        sheet[0] |= dict(topics="copper supply; other", tickers="acme", event_type="Supply",
                         real_world_action="yes", relevance="3", manipulation_risk="low")
        sheet[1] |= dict(topics="tariffs", tickers="", event_type="supply", real_world_action="no",
                         relevance="2", manipulation_risk="low")
        with path.open("w", newline="") as f:
            writer = csv.DictWriter(f, sheet[0])
            writer.writeheader()
            writer.writerows(sheet)
        count, agreement = score_labels(s, path)
    assert count == 2
    assert [agreement[k] for k in ("tickers", "event_type", "real_world_action", "relevance",
                                   "relevance (within 1)", "manipulation_risk")] == [.5, 1, .5, .5, 1, 1]
