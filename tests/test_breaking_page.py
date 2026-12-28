"""The app's page of breaking news, on sample data."""

from datetime import timedelta

from test_app import NOW, filled, open_app  # noqa: F401

from deskapp import queries as q
from tradingdesk.budget import NEW_YORK
from tradingdesk.evidence import add_evidence
from tradingdesk.tables import XPost


def test_the_page_shows_news_sources_and_what_happened(filled, settings):  # noqa: F811
    page = open_app(filled, settings).get("/news/breaking").text
    for text in ("Watching.", "Alert sent", "One source only", "Reported separately by several outlets", "Trading in the stock was stopped",
                 "All confirmed news", "the market", "right"):
        assert text in page, text
    assert "Cellwright stopped work" in open_app(filled, settings).get("/").text


def test_an_x_post_is_linked_but_never_quoted(sessions, settings):
    with sessions.begin() as s:
        item, _ = add_evidence(s, source="x_breaking", kind="social", external_id="5", url="https://x.com/i/status/5", title="", text="secret words",
                               published_at=NOW, first_seen_at=NOW)
        s.add(XPost(evidence_id=item, account="somebody", market="futures", direction="unclear", posted_at=NOW, seen_at=NOW,
                    links=[{"market": "futures", "symbol": "CL", "name": "Oil futures", "follows": "USO"}]))
    app = open_app(sessions, settings)
    page = app.get("/news/x").text
    assert "https://x.com/i/status/5" in page and "@somebody" in page and "/company/USO" in page and "secret words" not in page
    assert "The X feed is off" in page and "X_BEARER_TOKEN" in page
    assert "@somebody" in app.get("/news/x?market=futures").text and "@somebody" not in app.get("/news/x?market=crypto").text


def test_the_feed_says_who_was_right_and_what_cant_be_measured(filled, settings):  # noqa: F811
    page = open_app(filled, settings).get("/news/x").text
    for text in ("Who was right?", "@coin_harbor", "GLD", "can&#39;t be measured", "Alert sent", "Names nothing we could link"):
        assert text in page or text.replace("&#39;", "'") in page, text


def test_a_world_event_is_shown_with_its_companies_as_a_judgment(filled, settings):  # noqa: F811
    page = open_app(filled, settings).get("/news/breaking").text
    for text in ("World events", "A storm surge closed Port Calder", "judgment", "Its barges load in Port Calder", "/company/LGHT", "64 news sites", "Harbor Notes"):
        assert text in page, text


def test_a_price_from_before_an_event_is_noticed(filled):  # noqa: F811
    today = NOW.astimezone(NEW_YORK).date()
    with filled() as s:
        event = q.world_events(s, NOW)[0].at.astimezone(NEW_YORK).date()
        assert q.news_since(s, "LGHT", today - timedelta(days=4), NOW) == event and q.news_since(s, "WTTL", today - timedelta(days=4), NOW) is None
        assert q.news_since(s, "LGHT", today + timedelta(days=1), NOW) is None
