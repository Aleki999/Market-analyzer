"""Official announcements: the Fed, the SEC, and the Federal Register for everything else.

Treasury, USTR, Commerce and the White House offer no press-release feed that could be confirmed,
so their actions come from the Federal Register, which prints them a day or more later. Same-day
coverage comes from the news collector. Full texts come from govinfo.gov, the government's official
copy, because federalregister.gov puts an "are you human" page in front of its own.
Docs: https://www.federalreserve.gov/feeds, https://www.federalregister.gov/developers
"""

import re
from calendar import timegm
from datetime import UTC, date, datetime

import feedparser
from bs4 import BeautifulSoup

from ..budget import NEW_YORK
from ..http import SourceError
from .base import Context, collector, html_to_text, new_york

FEEDS = {
    "federal_reserve": "https://www.federalreserve.gov/feeds/press_all.xml",
    "sec_press": "https://www.sec.gov/rss/news/press.xml",
}
AGENCIES = ("trade-representative-office-of-united-states", "commerce-department",
            "industry-and-security-bureau", "international-trade-administration", "treasury-department")


@collector("government", "sec_user_agent")
def government(ctx: Context) -> None:
    http = ctx.make_http(min_interval=0.5)
    # The owner's contact details go to the SEC, which asks for them, and to nobody else.
    sec = ctx.make_http(min_interval=0.5, headers={"User-Agent": ctx.env.sec_user_agent})
    for source, url in FEEDS.items():
        site = sec if source == "sec_press" else http
        feed = feedparser.parse(site.get(url).content)
        if not feed.entries:
            raise SourceError(f"{source}: the feed is empty or unreadable")
        for entry in feed.entries:
            published = datetime.fromtimestamp(timegm(entry.published_parsed), UTC)
            if published < ctx.since or ctx.has_evidence(entry.link, source):
                continue
            page = html_to_text(site.get(entry.link).text)
            ctx.save_evidence(source=source, kind="macro", external_id=entry.link, url=entry.link,
                              title=html_to_text(entry.title), text=page,
                              published_at=published, public_at=published)

    for condition in ({"conditions[type][]": "PRESDOCU"}, {"conditions[agencies][]": AGENCIES}):
        url = "https://www.federalregister.gov/api/v1/documents.json"
        params = {**condition, "per_page": 100, "order": "oldest",
                  "conditions[publication_date][gte]": ctx.since.astimezone(NEW_YORK).date().isoformat(),
                  "fields[]": ["title", "type", "abstract", "document_number", "html_url",
                               "pdf_url", "publication_date"]}
        while url:
            page = http.json(url, params=params)
            for doc in page.get("results", []):
                if ctx.has_evidence(doc["document_number"], "federal_register"):
                    continue
                text = doc["abstract"]
                if not text:  # .../pdf/2026-1.pdf is also there as .../html/2026-1.htm
                    page_url = doc["pdf_url"].replace("/pdf/", "/html/").removesuffix(".pdf") + ".htm"
                    text = html_to_text(http.get(page_url).text)
                published = new_york(date.fromisoformat(doc["publication_date"]), 8, 45)
                ctx.save_evidence(source="federal_register", kind="macro", text=text,
                                  external_id=doc["document_number"], url=doc["html_url"],
                                  title=f"{doc['type']}: {doc['title']}",
                                  published_at=published, public_at=published)
            url, params = page.get("next_page_url"), None  # that link already holds the parameters


@collector("fomc_calendar")
def fomc_calendar(ctx: Context) -> None:
    """The last day of each Federal Reserve rate meeting, when the decision is announced."""
    page = ctx.make_http().get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm").text
    events = []
    for panel in BeautifulSoup(page, "lxml").select(".panel"):
        year = re.match(r"(\d{4}) FOMC Meetings", panel.get_text(" ", strip=True))
        for meeting in panel.select(".fomc-meeting") if year else ():
            month = meeting.select_one(".fomc-meeting__month").get_text(strip=True).split("/")[-1]
            days = meeting.select_one(".fomc-meeting__date").get_text(strip=True)
            if found := re.fullmatch(r"(?:\d+-)?(\d+)(\*?)", days):  # others are votes held in writing
                day = datetime.strptime(f"{month[:3]} {found[1]} {year[1]}", "%b %d %Y").date()
                events.append((day, "FOMC rate decision" + (" and projections" if found[2] else "")))
    if not any(day >= ctx.now.astimezone(NEW_YORK).date() for day, _ in events):
        raise SourceError("no future FOMC meeting found on the page")
    ctx.save_calendar(events)
