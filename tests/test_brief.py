"""The home page's daily brief: what counts as news, how it leans, and which stocks and industries it names."""

from datetime import timedelta
from types import SimpleNamespace as Item

import pytest

from deskapp import brief, demo, queries
from tradingdesk.evidence import add_evidence
from tradingdesk.tables import AgentRun, Signal, Triage

from test_app import NOW, open_app


@pytest.fixture
def story(sessions):
    """Stores a tagged item."""
    def store(title, *, days=0.5, kind="news", published=None, duplicate_of=None, **tags):
        at = NOW - timedelta(days=days)
        with sessions.begin() as s:
            run = AgentRun(agent="triage", prompt_version="v", model="m", as_of=NOW, inputs={}, input_evidence_ids=[], cost_usd=0, status="succeeded")
            s.add(run)
            s.flush()
            id, _ = add_evidence(s, source="wire", kind=kind, title=title, text=title, first_seen_at=at, published_at=published, external_id=title,
                                 duplicate_of=duplicate_of)
            fields = dict(topics=[], tickers=[], rejected_tickers=[], event_type="other", real_world_action=False, relevance=2,
                          manipulation_risk="low", sentiment="bullish", industry="energy") | tags
            s.add(Triage(run_id=run.id, evidence_id=id, seen_at=NOW, **fields))
        return id
    return store


def read(sessions, days=14):
    with sessions() as s:
        return brief.stories(s, NOW, NOW - timedelta(days=days))


def marked(sentiment, tickers=(), **more):
    return Item(**dict(sentiment=sentiment, tickers=list(tickers), important=False, action=False, title="t", url=None) | more)


def test_only_news_that_matters_counts(sessions, story):
    first = story("Refinery shuts")
    story("Refinery shut, says wire", duplicate_of=first)
    story("Buy now, says a crowd", kind="social")
    story("This stock will explode", manipulation_risk="high")
    story("Routine notice", relevance=1)
    story("Found today, written last year", published=NOW - timedelta(days=300))
    story("Long ago", days=20)
    assert [i.title for i in read(sessions)] == ["Refinery shuts"]


def test_mood_counts_unmarked_news_as_unmarked():
    mood = brief.mood([marked("bullish")] * 3 + [marked("bearish"), marked("mixed"), marked(None), marked(None)])
    assert (mood.up, mood.down, mood.other, mood.marked, mood.unmarked) == (3, 1, 1, 5, 2)
    assert (mood.score, mood.word) == (40, "bullish")
    assert brief.mood([marked("bearish")] * 3).word == "bearish"
    assert brief.mood([marked("bearish"), marked("bullish"), marked("neutral")]).word == "balanced"
    few = brief.mood([marked("bullish")] * 2 + [marked(None)] * 9)
    assert few.score is None and few.word is None


def test_top_news_puts_important_first_and_spreads_companies():
    items = [marked("neutral", title="routine"), *(marked("bullish", ["ACME"], title=f"acme {n}") for n in range(3)),
             marked("bearish", ["OTHR"], title="big", important=True)]
    assert [i.title for i in brief.top_news(items)] == ["big", "acme 0", "acme 1", "routine"]
    assert [i.title for i in brief.top_news(items, "bearish")] == ["big"]


def test_industries_compare_shares_and_only_with_enough_days(sessions, story):
    for n in range(4):
        story(f"Oil {n}", sentiment="bearish")
        story(f"Bank {n}", industry="financials")
    story("Chips", industry="technology")
    story("Old tag", industry=None, sentiment=None)
    found = brief.industries(read(sessions), NOW)
    assert {i.key: (i.count, i.change) for i in found} == {"energy": (4, None), "financials": (4, None)}
    assert next(i for i in found if i.key == "energy").mood.word == "bearish" and found[0].fund in queries.SECTORS
    for n in range(4):  # last week was mostly about banks, on four days
        story(f"Earlier bank {n}", days=8.5 + n, industry="financials")
    story("Earlier oil", days=8.5)
    found = brief.industries(read(sessions), NOW)
    assert [i.key for i in found] == ["energy", "financials"]
    assert found[0].change == pytest.approx(4 / 9 - 1 / 5) and found[1].change == pytest.approx(4 / 9 - 4 / 5)


def test_topics_need_a_recent_and_clear_rise(sessions):
    def signals(at, **values):
        with sessions.begin() as s:
            s.add_all(Signal(as_of=at, entity_type="topic", entity=t, name="mention_z", source="wire", value=v,
                             detail={"count": 9, "expected": 2.5}) for t, v in values.items())
    signals(NOW - timedelta(days=9), old=8)
    with sessions() as s:
        assert brief.rising_topics(s, NOW) == []
    signals(NOW, copper_supply=5, quiet=.4, unknown=None)
    with sessions() as s:
        (topic,) = brief.rising_topics(s, NOW)
    assert (topic.name, topic.count, topic.usual) == ("Copper supply", 9, 2.5)


def test_stocks_to_watch_say_why(sessions):
    review = Item(verdict="pass", adjusted_probability=.61)
    view = dict(stance="bullish", probability=.7, review=review, versus="the market", days=3, horizon_days=60, id=1)
    forecasts = [Item(ticker="GOOD", **view), Item(ticker="DONE", **view | {"days": 60}), Item(ticker="NONE", **view | {"stance": "no_view"}),
                 Item(ticker="BAD", **view | {"review": Item(verdict="reject", adjusted_probability=.4)})]
    today = NOW.astimezone(brief.NEW_YORK).date()
    watching = [Item(ticker="ALRT", alerts=[Item(hit=Item(day=today)), Item(hit=None)]), Item(ticker="STAL", alerts=[Item(hit=Item(day=today - timedelta(days=20)))])]
    items = [marked("bearish", ["NEWS"], title="Plant burns", important=True), marked("bullish", ["A", "B", "C", "D"], title="A list of names")]
    with sessions() as s:
        found = brief.to_watch(s, items, NOW, forecasts=forecasts, watching=watching, held={"GOOD"},
                               movers=[Item(ticker="NEWS", day=-.08), Item(ticker="LONE", day=.3)])
    reasons = {x.ticker: [r.text for r in x.reasons] for x in found}
    assert list(reasons) == ["GOOD", "ALRT", "NEWS"] and found[0].held and found[0].price is None
    assert reasons["GOOD"] == ["Forecast to beat the market, 61% likely"]
    assert reasons["NEWS"] == ["Plant burns", "Fell 8.0% on its last trading day"]


def test_home_and_news_show_the_marks(sessions, settings, story):
    story("Tagged before marks", sentiment=None, industry=None)
    app = open_app(sessions, settings)
    page = app.get("/").text
    assert "isn't marked as bullish or bearish yet" in page and "Tagged before marks" in page and "leans" not in page
    with sessions.begin() as s:
        s.query(Triage).delete()
    demo.fill(sessions, settings, NOW)
    filled = app.get("/").text
    assert "The news leans bullish" in filled and "Trending industries" in filled and "Transformer shortage" in filled
    bearish = app.get("/?news=bearish").text
    news = bearish[bearish.index('id="stories"'):bearish.index('id="part-stocks"')]
    assert "tone bearish" in news and "tone bullish" not in news
    listed = app.get("/news?tone=bearish").text
    assert "tone bearish" in listed and "tone bullish" not in listed
    assert "About energy" in app.get("/news?industry=energy").text
