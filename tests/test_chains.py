import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from conftest import T0, FakeClaude, reply
from sqlalchemy import delete, select, update

from tradingdesk.agents import AgentFailed
from tradingdesk.chains import ChainError, _pick, check_chain, map_chains, rank_candidates, supported
from tradingdesk.collectors.base import new_york
from tradingdesk.companies import TickerCheck, company_key, known_ties, passages, read_reports, states
from tradingdesk.config import load_settings
from tradingdesk.evidence import add_evidence
from tradingdesk.records import ChainLink as LinkRecord
from tradingdesk.tables import (
    AgentRun, Asset, Bar, Candidate, ChainLink, CompanyRelation, Evidence, Observation, Theme, ThemeChain,
    ThemeUpdate, Thesis, Triage,
)

TEXT = ("Example Utility ordered 40 transformers from Coilworks Inc. Coilworks earns 62% of its revenue from "
        "transformers. Coilworks buys its electrical steel from Sheetmill Corp.")


def claim(quote="ordered 40 transformers from Coilworks", evidence_id=1):
    return {"statement": "s", "evidence_id": evidence_id, "quote": quote}


def link(key, parent=None, hop=1, company="Coilworks", ticker="COIL", claims=None, **changes):
    return {"key": key, "parent_key": parent, "hop": hop, "need": "power", "product": "transformers",
            "company": company, "ticker": ticker, "mechanism": "Utilities pay for transformers.",
            "direction": "bullish", "revenue_exposure_pct": None, "effect": "results", "confidence": 0.8,
            "claims": [claim()] if claims is None else claims} | changes


def tie(company="Coilworks", ticker="COIL", relation="supplier", other="Sheetmill Corp.", other_ticker="SHTM",
        quote="buys its electrical steel from Sheetmill", evidence_id=1, **changes):
    return {"company": company, "ticker": ticker, "relation": relation, "other": other,
            "other_ticker": other_ticker, "revenue_pct": None, "claims": [claim(quote, evidence_id)]} | changes


def report(*links, relations=()):
    return reply(json.dumps({"links": list(links), "relations": list(relations)}))


STEEL = link("b", "a", 2, "Sheetmill Corp.", "SHTM", [claim("electrical steel from Sheetmill")], confidence=0.5)


@pytest.fixture
def world(sessions):
    """Two listed companies, and one theme that rests on one article, as of T0."""
    with sessions.begin() as s:
        s.add_all([Asset(symbol="COIL", name="Coilworks Inc. Common Stock", first_seen_at=T0),
                   Asset(symbol="SHTM", name="Sheetmill Corporation", first_seen_at=T0)])
        run = AgentRun(agent="macro_themes", prompt_version="x", model="m", as_of=T0, inputs={},
                       input_evidence_ids=[], cost_usd=0, status="succeeded", started_at=T0)
        s.add(run)
        add_evidence(s, source="wire", kind="news", title="Order", text=TEXT, first_seen_at=T0 - timedelta(hours=1))
        s.flush()
        s.add(Triage(run_id=run.id, evidence_id=1, seen_at=T0, topics=["power_grid"], tickers=["COIL"],
                     rejected_tickers=[], event_type="demand", real_world_action=True, relevance=3,
                     manipulation_risk="low"))
    return sessions


def add_theme(sessions, stage="emerging", as_of=T0, theme_id=None, rank=1, name="Transformers run short"):
    with sessions.begin() as s:
        if theme_id is None:
            theme = Theme(run_id=1, name=name, first_seen_at=as_of)
            s.add(theme)
            s.flush()
            theme_id = theme.id
        run = AgentRun(agent="macro_themes", prompt_version="x", model="m", as_of=as_of, inputs={},
                       input_evidence_ids=[], cost_usd=0, status="succeeded", started_at=as_of)
        s.add(run)
        s.flush()
        s.add(ThemeUpdate(theme_id=theme_id, run_id=run.id, as_of=as_of, rank=rank, name=name, summary="s",
                          stage=stage, direction="bullish", gains=[], loses=[], expected_signs=[], disproof="",
                          change="", horizon_days=60, confidence=0.6, claims=[claim()]))
    return theme_id


def rows(sessions, table):
    with sessions() as s:
        return s.scalars(select(table).order_by(table.id)).all()


def shown(client, n=-1):
    return json.loads(client.requests[n]["messages"][0]["content"])


# --- the chain


def test_a_theme_becomes_linked_companies_and_ties(world, settings):
    add_theme(world)
    client = FakeClaude(report(link("a", revenue_exposure_pct=62,
                                    claims=[claim(), claim("earns 62% of its revenue")]), STEEL, relations=[tie()]))
    job = map_chains(world, settings, client, as_of=T0)
    first, second = rows(world, ChainLink)
    assert (first.ticker, first.revenue_exposure_pct, first.parent_link_id) == ("COIL", 62, None)
    assert (second.ticker, second.hop, second.parent_link_id) == ("SHTM", 2, first.id)
    saved, = rows(world, CompanyRelation)
    assert (saved.company_key, saved.relation, saved.other_key, saved.other_ticker) == (
        "coilworks", "supplier", "sheetmill", "SHTM")
    assert rows(world, ThemeChain)[0].stage == "emerging" and job.done[0].ties == 1
    assert len(client.requests) == 1 and "tools" not in client.requests[0]


def test_only_new_or_changed_themes_are_traced(world, settings):
    theme_id = add_theme(world)
    client = FakeClaude(report(link("a"), relations=[tie()]))
    map_chains(world, settings, client, as_of=T0)
    day2, day3 = T0 + timedelta(days=1), T0 + timedelta(days=2)
    add_theme(world, as_of=day2, theme_id=theme_id)
    assert map_chains(world, settings, client, as_of=day2).done == [] and len(client.requests) == 1
    add_theme(world, "building", as_of=day3, theme_id=theme_id)
    assert len(map_chains(world, settings, client, as_of=day3).done) == 1
    inputs = shown(client)["inputs"]
    assert inputs["previous_links"][0]["company"] == "Coilworks"
    assert inputs["company_map"][0]["other"] == "Sheetmill Corp."
    # The latest chain replaces the first one, so the company is counted once.
    assert len(rows(world, ChainLink)) == 2 and len(rank_candidates(world, settings, day3)) == 1


def test_themes_beyond_the_daily_number_or_budget_wait(world, settings):
    settings.chains.themes_per_day = 1
    add_theme(world)
    with world.begin() as s:  # a second theme in the same overview
        theme = Theme(run_id=1, name="Second", first_seen_at=T0)
        s.add(theme)
        s.flush()
        first = s.get(ThemeUpdate, 1)
        s.add(ThemeUpdate(**{c.key: getattr(first, c.key) for c in ThemeUpdate.__table__.columns if c.key != "id"}
                          | {"theme_id": theme.id, "rank": 2, "name": "Second"}))
    client = FakeClaude(report(link("a")))
    assert map_chains(world, settings, client, as_of=T0).waiting == ["Second"]
    assert map_chains(world, settings, client, as_of=T0).done[0].theme == "Second"
    settings.budget.daily_cap_usd = 0
    with world.begin() as s:
        s.execute(update(ThemeUpdate).values(stage="building"))
    job = map_chains(world, settings, client, as_of=T0)
    assert job.done == [] and "daily cap" in job.stopped_by and len(job.waiting) == 2
    settings.budget.daily_cap_usd = 8
    with world.begin() as s:  # an earlier stage goes first, whatever its rank
        s.execute(delete(ThemeChain))
        s.scalar(select(ThemeUpdate).where(ThemeUpdate.rank == 1)).stage = "crowded"
        s.scalar(select(ThemeUpdate).where(ThemeUpdate.rank == 2)).stage = "building"
    assert map_chains(world, settings, client, as_of=T0).done[0].theme == "Second"


def test_a_refused_theme_is_reported_and_tried_again(world, settings):
    add_theme(world)
    job = map_chains(world, settings, FakeClaude(reply("", stop_reason="refusal")), as_of=T0)
    assert len(job.failed) == 1 and rows(world, ThemeChain) == []


def test_no_or_old_themes_stop_the_run(world, settings):
    client = FakeClaude(report())
    with pytest.raises(ChainError, match="no themes"):
        map_chains(world, settings, client, as_of=T0)
    add_theme(world)
    with pytest.raises(ChainError, match="latest themes are from"):
        map_chains(world, settings, client, as_of=T0 + timedelta(days=5))
    map_chains(world, settings, client, as_of=T0 + timedelta(hours=1))
    with pytest.raises(ChainError, match="separate database"):
        map_chains(world, settings, client, as_of=T0)


def test_an_unsupported_link_takes_what_follows_with_it(world, settings):
    add_theme(world)
    fake = [claim("ordered 900 transformers from Coilworks")]
    result = map_chains(world, settings, FakeClaude(report(link("a", claims=fake), STEEL)), as_of=T0).done[0]
    assert result.links == [] and len(result.unsupported) == 2 and "follows" in result.unsupported[1]
    assert rows(world, ChainLink) == []


def test_an_exposure_that_no_quote_shows_becomes_unknown():
    kept, _ = supported([LinkRecord(**link("a", revenue_exposure_pct=80)),
                         LinkRecord(**link("b", revenue_exposure_pct=62, claims=[claim("earns 62% of its revenue")]))])
    assert [k.revenue_exposure_pct for k in kept] == [None, 62]
    assert states(1200, ["sales of 1,200 units"]) and not states(6, ["earns 62%"])


@pytest.mark.parametrize("links", [
    [link("a"), link("a")], [link("a", hop=2)], [link("b", "a", 2), link("a")], [link("a"), link("b", "a", 3)]])
def test_a_broken_chain_is_rejected(sessions, settings, links):
    with pytest.raises(AgentFailed):
        check_chain(sessions, settings, FakeClaude(
            lambda r: reply("Notes.") if "tools" in r else report(*links)), "x", [])


def test_wrong_and_unlisted_tickers_are_rejected(world):
    with world() as s:
        check = TickerCheck(s)
    assert check("coil", "Coilworks, Inc.") == "COIL"
    assert check("SHTM", "Coilworks") is None and check("NOPE", "Nope") is None and check(None, "x") is None
    assert "belongs to Sheetmill" in check.rejected[0] and "not listed" in check.rejected[1]


def test_known_chains_are_compared_without_telling_the_agent_or_saving(world, settings):
    client = FakeClaude(lambda r: reply("Notes.") if "tools" in r else report(
        link("a", claims=[]), link("b", company="Sheetmill")))
    with world.begin() as s:
        eid, _ = add_evidence(s, source="web", kind="web", title="t", text=TEXT, first_seen_at=T0)
    check = check_chain(world, settings, client, "Transformers run short", ["COIL", "Unfindable Corp"])
    assert (check.found, check.missed) == ([], ["COIL", "Unfindable Corp"])
    assert len(check.unsupported) == 2  # no evidence was supplied, so neither quote can be verified
    assert not any("Unfindable" in json.dumps(r["messages"]) for r in client.requests)
    assert rows(world, ChainLink) == rows(world, ThemeChain) == []


# --- the company map


def test_the_map_reaches_two_steps_and_hides_the_future(world):
    def store(s, a, b, seen, ea=1):
        s.add(CompanyRelation(run_id=1, evidence_id=ea, company=a, company_key=company_key(a), relation="supplier",
                              other=b, other_key=company_key(b), quote="q", first_seen_at=seen))
    with world.begin() as s:
        for a, b, seen in (("A Inc", "B Corp", T0), ("B", "C", T0), ("C", "D", T0), ("A", "Late", T0 + timedelta(1))):
            store(s, a, b, seen)
    with world() as s:
        ties = {(t["company"], t["other"]) for t in known_ties(s, [], ["A"], T0, 10)}
    assert ties == {("A Inc", "B Corp"), ("B", "C")}


def test_passages_keep_the_parts_about_customers():
    filler = "Nothing to see. " * 200
    text = f"{filler}Our principal customer is unnamed.{filler}Gridco accounted for 34% of our net sales.{filler}"
    found = passages(text, 5000)
    assert found.index("34%") < found.index("principal customer") and len(found) < 2500
    assert all(part in text for part in found.split("\n\n[...]\n\n"))


def test_annual_reports_fill_the_map_once(world, settings):
    settings.watchlist = ["COIL"]
    body = "Intro. " * 2000 + "Gridco accounted for 34% of our net sales in 2025."
    with world.begin() as s:
        for n, year in enumerate((2024, 2025)):
            eid, _ = add_evidence(s, source="sec_filings", kind="filing", title="COILWORKS INC: 10-K", tickers=["COIL"],
                                  author="COILWORKS INC", text=f"{year} {body}", external_id=str(n), backfilled=True,
                                  published_at=T0.replace(year=year), first_seen_at=T0.replace(year=year))
    customer = tie(relation="customer", other="Gridco", other_ticker=None, revenue_pct=34, evidence_id=eid,
                   quote="Gridco accounted for 34% of our net sales")
    client = FakeClaude(reply(json.dumps({"relations": [customer, customer | {
        "other": "Other", "claims": [claim("Other accounted for 90% of sales", eid)]}]})))
    result = read_reports(world, settings, client, as_of=T0)
    assert (result.read, result.ties, result.dropped) == (1, 1, 1)
    saved, = rows(world, CompanyRelation)
    assert (saved.other, saved.revenue_pct, saved.source_date.year) == ("Gridco", 34, 2025)
    assert len(shown(client)["evidence"][0]["text"]) < 2000
    assert read_reports(world, settings, client, as_of=T0).read == 0 and len(client.requests) == 1


# --- ranking


def trade(sessions, symbol, closes, volume=1_000_000, shares=None):
    """Daily bars up to 16 December, the last trading day before T0."""
    days, day = [], T0.date() - timedelta(days=1)
    while len(days) < len(closes):
        if day.weekday() < 5:
            days.insert(0, day)
        day -= timedelta(days=1)
    with sessions.begin() as s:
        s.add_all(Bar(symbol=symbol, timeframe="1Day", feed="US", start=new_york(d), open=c, high=c, low=c, close=c,
                      volume=volume, first_seen_at=new_york(d, 20, 15)) for d, c in zip(days, closes))
        if shares:
            s.add(Observation(source="sec_facts", series="EntityCommonStockSharesOutstanding:shares", entity=symbol,
                              period_start=days[0], period_end=days[0], value=shares, first_seen_at=T0 - timedelta(5)))


def wobble(price, last=0.0):
    prices = [price * (1.01 if i % 2 else 1) for i in range(60)]
    return prices[:-1] + [prices[-1] * (1 + last)]


def ranked(sessions, settings, *links):
    add_theme(sessions)
    map_chains(sessions, settings, FakeClaude(report(*links)), as_of=T0)
    return {c.ticker: c for c in rank_candidates(sessions, settings, T0)}


def test_ranking_uses_confidence_exposure_room_and_liquidity(world, settings):
    settings.chains.indirect_per_day = 0
    settings.chains.candidates_per_day = 1
    trade(world, "SPY", [100.0] * 60)
    trade(world, "COIL", wobble(50), shares=100_000_000)
    trade(world, "SHTM", wobble(50), shares=100_000_000)
    found = ranked(world, settings, link("a", revenue_exposure_pct=62, claims=[claim("earns 62% of its revenue")]), STEEL)
    coil, steel = found["COIL"], found["SHTM"]
    assert (coil.rank, coil.selected, steel.rank, steel.selected) == (1, True, 2, False)
    assert steel.score / coil.score == pytest.approx(0.5 * 0.4)  # half as sure, and unknown exposure
    assert not coil.small_risky and coil.detail["market_value"] == pytest.approx(5.05e9)
    assert coil.detail["weights"]["liquidity"] == 1
    assert rows(world, Candidate)[0].detail["since_theme"] == 0


def test_only_a_few_companies_of_one_theme_are_selected(world, settings):
    settings.chains.candidates_per_theme = 1
    trade(world, "SPY", [100.0] * 60)
    for ticker in ("COIL", "SHTM"):
        trade(world, ticker, wobble(50), shares=100_000_000)
    found = ranked(world, settings, link("a"), STEEL)
    assert (found["COIL"].selected, found["SHTM"].selected) == (False, True)  # the kept place goes first
    with world.begin() as s:
        s.add(Thesis(run_id=1, theme_id=1, ticker="COIL", stance="bullish", trade_type="event", probability=0.5,
                     benchmark="SPY", horizon_days=5, catalysts=[], counterargument="", invalidation="",
                     crowding_risk="low", claims=[], created_at=T0))
    later = T0 + timedelta(minutes=1)
    # Its forecast fills the theme's place until it is a week old.
    assert not any(c.selected for c in rank_candidates(world, settings, later))
    settings.chains.candidates_per_theme = 2
    found = {c.ticker: c for c in rank_candidates(world, settings, later + timedelta(minutes=1))}
    assert (found["COIL"].selected, found["SHTM"].selected) == (False, True) and "forecast_made" in found["COIL"].detail


def picks(*options, views=(), **rules):
    """Tickers picked from (ticker, theme, direction, hop), best score first."""
    settings = load_settings()
    for name, value in rules.items():
        setattr(settings.chains, name, value)
    ranked = [Candidate(ticker=t, theme_id=theme, direction=side, detail={"hop": hop}) for t, theme, side, hop in options]
    return [c.ticker for c in _pick(ranked, Counter(views), settings)]


def test_research_goes_mostly_to_gainers_and_one_place_to_an_indirect_one():
    losers = [(f"L{i}", i, "bearish", 1) for i in range(4)]
    direct = [(f"D{i}", i, "bullish", 1) for i in range(4)]
    # The far one has the lowest score of all, and still gets the place kept for it.
    assert picks(*losers, *direct, ("FAR", 9, "bullish", 3)) == ["FAR", "D0", "D1", "L0"]
    # Without enough gainers, places stay empty and don't go to losers.
    assert picks(*losers, ("D", 1, "bullish", 1)) == ["D", "L0"]
    assert picks(*losers, *direct, bearish_per_day=0, indirect_per_day=0) == ["D0", "D1", "D2", "D3"]
    assert picks(*losers, *direct, candidates_per_day=1) == ["D0"]


def test_one_side_of_a_theme_fills_up_but_no_view_takes_no_place():
    same = [(f"S{i}", 1, "bullish", 1) for i in range(3)]
    assert picks(*same, ("L", 1, "bearish", 1)) == ["S0", "S1", "L"]
    assert picks(*same, views=[(1, "bullish")]) == ["S0"]
    assert picks(*same, views=[(1, "no_view"), (1, "no_view")]) == ["S0", "S1"]


def test_a_company_keeps_its_ticker_under_its_everyday_name(world, settings):
    with world.begin() as s:
        s.add_all([Asset(symbol="MILL", name="Consolidated Rolling Works Inc.", first_seen_at=T0),
                   Asset(symbol="TWOA", name="Twinco Class A Common Stock", first_seen_at=T0),
                   Asset(symbol="TWOB", name="Twinco Class B Common Stock", first_seen_at=T0)])
    with world() as s:
        check = TickerCheck(s, {"MILL": ["RollCo"], "GONE": ["Goneco"]})
    assert check("MILL", "RollCo") == "MILL" and check("COIL", "RollCo") is None
    assert check.find("RollCo") == "MILL" and check.find("Coilworks") == "COIL"
    # Two share classes, an unlisted company and a merely similar name are left alone.
    assert [check.find(n) for n in ("Twinco", "Goneco", "Coilworks Europe")] == [None] * 3


def test_stored_links_get_the_ticker_that_was_left_out(world, settings):
    add_theme(world)
    map_chains(world, settings, FakeClaude(report(link("a", company="RollCo", ticker=None))), as_of=T0)
    assert rows(world, ChainLink)[0].ticker is None
    settings.known_as = {"COIL": ["RollCo"]}
    map_chains(world, settings, FakeClaude(report()), as_of=T0 + timedelta(minutes=1))
    assert rows(world, ChainLink)[0].ticker == "COIL"


def test_share_counts_prefer_massive_and_odd_ones_are_flagged(world, settings):
    trade(world, "SPY", [100.0] * 60)
    trade(world, "COIL", wobble(50), shares=4_000_000)
    assert "25% of the company" in ranked(world, settings, link("a"))["COIL"].detail["check"]
    with world.begin() as s:
        s.add(Observation(source="massive_shares", series="shares_outstanding", entity="COIL", value=100_000_000,
                          period_start=T0.date(), period_end=T0.date(), first_seen_at=T0))
    detail = rank_candidates(world, settings, T0 + timedelta(minutes=1))[0].detail
    assert detail["market_value"] == pytest.approx(5.05e9) and "check" not in detail
    assert detail["shares_from"].startswith("Massive")


def test_a_stock_that_already_ran_and_a_thin_one_score_less(world, settings):
    trade(world, "SPY", [100.0] * 60)
    trade(world, "COIL", wobble(50, last=0.4), shares=100_000_000)
    trade(world, "SHTM", wobble(50), volume=20, shares=100_000_000)
    found = ranked(world, settings, link("a"), link("b", company="Sheetmill", ticker="SHTM"))
    assert found["COIL"].detail["weights"]["room"] < 0.3 and found["COIL"].detail["weights"]["liquidity"] == 1
    assert found["SHTM"].detail["weights"]["liquidity"] < 0.03


def test_cheap_and_unmeasured_stocks_are_labelled_not_dropped(world, settings):
    trade(world, "SPY", [100.0] * 60)
    trade(world, "COIL", wobble(2), shares=1_000_000)
    found = ranked(world, settings, link("a"), STEEL)
    assert found["COIL"].small_risky and found["COIL"].selected
    assert found["COIL"].detail["small_risky_because"] == ["price under $5", "small market value"]
    steel = found["SHTM"]
    assert (steel.score, steel.rank, steel.selected, steel.detail["missing"]) == (None, None, False, "no recent prices")
    assert steel.detail["small_risky_because"] == ["market value unknown"]
