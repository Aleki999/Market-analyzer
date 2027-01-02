"""The trading job: an agent proposes, the risk limits decide, and approved orders are stored."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .agents import Client, run_agent
from .budget import NEW_YORK
from .calendar import last_trading_day, order_day
from .chains import live_themes, measure
from .config import Settings
from .goals import current_goals, with_goals
from .paper import (
    Position, Settled, sale, cash, day_loss, held_days, only_one, open_halts, positions, settle, split_ratio,
)
from .practice import is_on
from .records import ProposalReport
from .risk import Account, Holding, Idea, Market, decide_buy
from .signals import Prices
from .tables import AccountDay, AgentRun, Bar, Order, Proposal, RiskDecision, Thesis, Verdict

MAX_PROPOSALS = 3
ATR_DAYS = 14


class TradeError(RuntimeError):
    pass


@dataclass
class TradeResult:
    day: date
    settled: Settled
    decisions: list[tuple[Proposal, RiskDecision | None, Order | None]] = field(default_factory=list)  # none for a hold
    note: str = ""
    cost_usd: Decimal = Decimal(0)


def trade(sessions: sessionmaker[Session], settings: Settings, client: Client, mode: str, *,
          as_of: datetime | None = None, practice_round: Callable[[], None] | None = None) -> TradeResult:
    """Place practice orders for the next trading day. Running it again places nothing twice.

    `practice_round` brings the practice account at the broker and our books together, and sends what is due.
    Without it, the simulator fills the orders.
    """
    if mode != "paper":
        raise TradeError(f"TRADING_MODE is {mode}, but no broker is connected for real money. Only practice trading works so far")
    now = as_of or datetime.now(UTC)
    with sessions() as session:
        settings = with_goals(settings, current_goals(session))
        if practice_round is None and is_on(session):
            raise TradeError("new orders go to the practice account at Interactive Brokers, so a past day can't be replayed. "
                             "Turn that off first with `desk practice-off`")
    with only_one(sessions):
        if practice_round:
            practice_round()
        result = TradeResult(order_day(settings, now), settle(sessions, settings, now))
        with sessions() as session:
            session.expire_on_commit = False
            latest = session.scalar(select(func.max(AccountDay.day)))
            if latest != (expected := last_trading_day(settings, result.day)):
                raise TradeError(f"orders for {result.day} need the prices of {expected}, but the latest are from "
                                 f"{latest}. Run `desk collect massive_prices` once they are out")
            run_id = _earlier_run(session, result.day)
            held = positions(session, latest, now)
            ideas = usable_forecasts(session, settings, now, {p.entry.ticker for p in held})
            shown = _shown(session, settings, held, ideas, latest, now)
        if run_id is None:
            if not held and not any(t.stance == "bullish" for t, _ in ideas):
                result.note = "No bullish forecast passed review and nothing is held, so there is nothing to decide."
                return result
            about = {t.id: t.ticker for t, _ in ideas} | {p.entry.thesis_id: p.entry.ticker for p in held}
            cited = [c["evidence_id"] for t, v in ideas for c in (*t.claims, *(v.claims if v else ()))]
            reply = run_agent(
                sessions, settings, client, "portfolio_manager", ProposalReport,
                inputs={"order_day": result.day.isoformat()} | shown, evidence_ids=list(dict.fromkeys(cited)),
                as_of=now, text_chars=settings.macro.research_chars, check=lambda r: _check(r, about))
            run_id, result.cost_usd = reply.run_id, reply.cost_usd
        else:
            result.note = f"The proposals for {result.day} were already made."
        # From the stored reply, so a run that broke off here continues where it stopped.
        for proposal in _save_proposals(sessions, run_id, result.day, now):
            result.decisions.append(_decide(sessions, settings, proposal, latest, now))
        if practice_round:
            practice_round()
    return result


def _earlier_run(session: Session, day: date) -> int | None:
    return session.scalar(select(AgentRun.id).where(
        AgentRun.agent == "portfolio_manager", AgentRun.status == "succeeded",
        AgentRun.inputs["order_day"].astext == day.isoformat()).limit(1))


def usable_forecasts(session: Session, settings: Settings, now: datetime, held: set[str]
                     ) -> list[tuple[Thesis, Verdict | None]]:
    """The latest forecast of each company, if it is recent: bullish ones that passed review, and any
    about a stock that is held."""
    latest = select(func.max(Thesis.id)).where(Thesis.created_at <= now).group_by(Thesis.ticker)
    review = select(func.max(Verdict.id)).where(Verdict.created_at <= now).group_by(Verdict.thesis_id)
    found = session.execute(
        select(Thesis, Verdict).outerjoin(Verdict, (Verdict.thesis_id == Thesis.id) & Verdict.id.in_(review)).where(
            Thesis.id.in_(latest), Thesis.created_at > now - timedelta(days=settings.research.refresh_days))
        .order_by(Thesis.id)).all()
    return [(t, v) for t, v in found
            if t.ticker in held or (t.stance == "bullish" and v is not None and v.verdict != "reject")]


def _shown(session: Session, settings: Settings, held: list[Position], ideas, latest: date, now: datetime) -> dict:
    """Percentages only, since the agent must not size anything."""
    equity = session.scalars(select(AccountDay.equity).where(AccountDay.day == latest)).one()

    def forecast(t: Thesis, v: Verdict | None) -> dict:
        return {"thesis_id": t.id, "made_on": t.created_at.date().isoformat(),
                **{k: getattr(t, k) for k in (
                    "ticker", "theme_id", "stance", "trade_type", "probability", "benchmark", "horizon_days", "summary",
                    "catalysts", "counterargument", "invalidation", "crowding_risk", "claims")},
                "review": v and {"verdict": v.verdict, "probability": v.adjusted_probability, "reasons": v.reasons,
                                 "failed_claims": v.failed_claims}}

    return {
        "positions": [{
            "ticker": p.entry.ticker, "theme_id": p.theme_id, "bought_on": p.bought_on.isoformat(),
            "trading_days_held": held_days(settings, p.bought_on, latest), "sold_after": p.entry.max_days,
            "gain_pct": round(100 * (p.price / p.paid - 1), 1), "share_of_account_pct": round(100 * p.value / equity, 1),
            "above_stop_pct": round(100 * (p.price / p.stop - 1), 1),
            "forecast": forecast(session.get_one(Thesis, p.entry.thesis_id), None)} for p in held],
        "new_forecasts": [forecast(t, v) for t, v in ideas if t.id not in {p.entry.thesis_id for p in held}],
        "themes": [{k: getattr(t, k) for k in ("theme_id", "name", "summary", "stage", "direction", "change")}
                   for t in live_themes(session, now)],
        "owner_goals": (goals := current_goals(session)) and goals.model_dump(exclude_defaults=True)}


def _check(report: ProposalReport, about: dict[int, str]) -> None:
    if sum(p.action != "hold" for p in report.proposals) > MAX_PROPOSALS:
        raise ValueError(f"more than {MAX_PROPOSALS} buys and sells")
    if wrong := [p.thesis_id for p in report.proposals if about.get(p.thesis_id) != p.ticker]:
        raise ValueError(f"forecasts that were not supplied, or are about another company: {wrong}")
    if len({p.ticker for p in report.proposals}) < len(report.proposals):
        raise ValueError("two proposals for one company")


def _save_proposals(sessions, run_id: int, day: date, now: datetime) -> list[Proposal]:
    """Sales first, since they free money and room, then by priority."""
    with sessions.begin() as session:
        session.expire_on_commit = False
        found = session.scalars(select(Proposal).where(Proposal.run_id == run_id)).all()
        if not found:
            report = ProposalReport.model_validate(session.get_one(AgentRun, run_id).output)
            found = [Proposal(run_id=run_id, day=day, created_at=now, **p.model_dump(mode="json"))
                     for p in report.proposals]
            session.add_all(found)
    return sorted(found, key=lambda p: (p.action != "sell", p.priority, p.id))


# --- the decision, in plain code


def _decide(sessions, settings: Settings, proposal: Proposal, latest: date, now: datetime
            ) -> tuple[Proposal, RiskDecision | None, Order | None]:
    if proposal.action == "hold":
        return proposal, None, None
    with sessions.begin() as session:
        session.expire_on_commit = False
        if done := session.scalar(select(RiskDecision).where(RiskDecision.proposal_id == proposal.id)):
            return proposal, done, session.get(Order, done.order_id) if done.order_id else None
        held = positions(session, latest, now)
        if proposal.action == "sell":
            order, reasons, detail = _sell(session, proposal, held, now)
        else:
            order, reasons, detail = _buy(session, settings, proposal, held, now)
        if order:
            session.add(order)
            session.flush()
        decision = RiskDecision(proposal_id=proposal.id, approved=order is not None, reasons=reasons, detail=detail,
                                order_id=order and order.id, created_at=now)
        session.add(decision)
    return proposal, decision, order


def _sell(session: Session, proposal: Proposal, held: list[Position], now: datetime):
    position = next((p for p in held if p.entry.ticker == proposal.ticker), None)
    if position is None:
        return None, ["not held"], {}
    if session.scalar(select(Order.id).where(Order.entry_id == position.entry.id, Order.status == "open")):
        return None, ["already being sold"], {}
    return sale(position, "exit", proposal.day, "sold on the portfolio manager's proposal", now), [], {}


def _buy(session: Session, settings: Settings, proposal: Proposal, held: list[Position], now: datetime):
    thesis = session.get_one(Thesis, proposal.thesis_id)
    if (goals := current_goals(session)) and thesis.ticker in goals.never_buy:
        return None, ["your goals say never to buy it"], {}
    verdict = session.scalars(select(Verdict).where(Verdict.thesis_id == thesis.id)
                              .order_by(Verdict.id.desc()).limit(1)).first()
    account = account_now(session, settings, held, proposal.day)
    market = market_now(session, settings, thesis.ticker, now)
    decision = decide_buy(
        Idea(thesis.ticker, thesis.theme_id, thesis.stance, thesis.trade_type, verdict and verdict.verdict,
             verdict and verdict.adjusted_probability), account, market, settings.limits, settings.trading)
    detail = {"market": asdict(market), "caps_usd": decision.caps_usd, "decided_by": decision.decided_by}
    if decision.refusals:
        return None, decision.refusals, detail
    days = thesis.horizon_days
    if thesis.trade_type == "sentiment":
        days = min(days, settings.limits.sentiment_max_holding_days)
    return Order(
        client_order_id=f"{proposal.day:%Y%m%d}-{thesis.ticker}-buy", mode="paper", thesis_id=thesis.id,
        ticker=thesis.ticker, kind="entry", day=proposal.day, quantity=decision.quantity,
        limit_price=decision.limit_price, stop_price=decision.stop_price, max_days=days,
        small_risky=decision.small_risky, reason=f"forecast #{thesis.id}", status="open", created_at=now,
        venue="ibkr" if is_on(session) else "simulator"), [], detail


def account_now(session: Session, settings: Settings, held: list[Position], day: date) -> Account:
    """The account with open buy orders counted as if they were filled at their limit."""
    orders = session.execute(select(Order, Thesis.theme_id).join(Thesis, Order.thesis_id == Thesis.id).where(
        Order.kind == "entry", Order.status == "open")).all()
    money = cash(session)
    return Account(
        equity=money + sum(p.value for p in held),
        cash=money - sum(o.quantity * o.limit_price + settings.trading.commission_min_usd for o, _ in orders),
        holdings=[*(Holding(p.entry.ticker, p.theme_id, p.value) for p in held),
                  *(Holding(o.ticker, theme, o.quantity * o.limit_price) for o, theme in orders)],
        new_today=session.scalar(select(func.count(Order.id)).where(Order.kind == "entry", Order.day == day)),
        halts=[*open_halts(session), *filter(None, [day_loss(session, settings)])])


def market_now(session: Session, settings: Settings, ticker: str, now: datetime) -> Market:
    prices = Prices(session, settings, now, [ticker])
    measured = measure(session, ticker, prices, settings, now)
    return Market(measured["close"], average_range(session, ticker, prices.calendar, now), measured["dollar_volume"],
                  measured["market_value"], prices.change(ticker, 5))


def average_range(session: Session, ticker: str, calendar: list[date], now: datetime) -> float | None:
    """The average true range of the past 14 trading days, or null if the stock missed one of them."""
    days = calendar[-ATR_DAYS - 1:]
    bars = {b.start.astimezone(NEW_YORK).date(): b for b in session.scalars(select(Bar).where(
        Bar.symbol == ticker, Bar.timeframe == "1Day", Bar.first_seen_at <= now,
        Bar.start > now - timedelta(days=40)))}
    if len(days) <= ATR_DAYS or any(d not in bars for d in days):
        return None
    ranges, before = [], None
    for d in days:
        ratio = split_ratio(session, ticker, d, days[-1], now)
        high, low, close = (v / ratio for v in (bars[d].high, bars[d].low, bars[d].close))
        if before is not None:
            ranges.append(max(high, before) - min(low, before))
        before = close
    return sum(ranges) / len(ranges)
