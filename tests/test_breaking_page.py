"""The app's page of breaking news, on sample data."""

from test_app import NOW, filled, open_app  # noqa: F401

from tradingdesk.evidence import add_evidence
from tradingdesk.tables import BreakingRead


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
        s.add(BreakingRead(evidence_id=item, read_at=NOW, dropped="a post on X, which is only shown", companies=[{"ticker": "ACME", "direction": "unclear"}]))
    page = open_app(sessions, settings).get("/news/breaking").text
    assert "https://x.com/i/status/5" in page and "ACME" in page and "secret words" not in page and "hasn't run yet" in page
