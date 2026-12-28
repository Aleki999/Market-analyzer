"""Answers the owner's questions from the database. Claude may look things up, and code checks what it says."""

import logging
import re
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Literal

import anthropic
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from tradingdesk.agents import AgentFailed, BudgetExceeded, Client, run_agent
from tradingdesk.config import Env, Settings
from tradingdesk.goals import current_goals
from tradingdesk.plan import PlanClaude, PlanUnavailable
from tradingdesk.records import Claim, Record
from tradingdesk.tables import Evidence, Question, Thesis

from . import queries as q

log = logging.getLogger("deskapp")
LONGEST_QUESTION = 1000


class LookUp(Record):
    kind: Literal["company", "theme", "forecast", "news", "economy"]
    what: str


class Point(Record):
    text: str
    records: list[str] = Field(description="Names of the records it rests on")
    claims: list[Claim]


class Reply(Record):
    look_up: list[LookUp] = Field(description="At most 4. Empty when you answer.")
    answer: list[Point] = Field(description="At most 6. Empty when you look something up.")


def open_client(env: Env) -> Client:
    if env.claude_billing == "plan":
        client = PlanClaude(timeout=600)
        client.check()
        return client
    if env.anthropic_api_key is None:
        raise PlanUnavailable("CLAUDE_BILLING is api, so ANTHROPIC_API_KEY has to be set in .env.")
    return anthropic.Anthropic(api_key=env.anthropic_api_key.get_secret_value())


class Asker:
    """Answers one question at a time, in the background."""

    def __init__(self, sessions: sessionmaker[Session], settings: Settings, client: Callable[[], Client]):
        self.sessions, self.settings, self.client = sessions, settings, client
        self._lock, self.current = threading.Lock(), None

    def ask(self, text: str, chat_id: int | None) -> int | None:
        """Store the question, start on it and return its chat, or none if another is being answered."""
        with self._lock:
            if self.current is not None:
                return None
            with self.sessions.begin() as s:
                row = Question(chat_id=chat_id, asked_at=datetime.now(UTC), text=text, status="working", run_ids=[])
                s.add(row)
                s.flush()
                self.current = row.id
        self.thread = threading.Thread(target=self._work, args=(row_id := self.current,), daemon=True)
        self.thread.start()
        return chat_id or row_id

    def _work(self, question_id: int) -> None:
        done = {"status": "failed", "error": "Something went wrong. The app's window in Terminal shows the details."}
        try:
            done = {"status": "answered", "answer": answer(self.sessions, self.settings, self.client(), question_id)}
        except (PlanUnavailable, BudgetExceeded) as e:
            done["error"] = str(e)[:1].upper() + str(e)[1:]
        except AgentFailed as e:
            log.error("question %s: %s", question_id, e)
            done["error"] = "Claude gave no usable answer. Please ask again."
        except Exception:
            log.exception("question %s", question_id)
        finally:
            try:
                with self.sessions.begin() as s:
                    row = s.get_one(Question, question_id)
                    row.finished_at = datetime.now(UTC)
                    for name, value in done.items():
                        setattr(row, name, value)
            finally:
                self.current = None


# --- one question


def answer(sessions: sessionmaker[Session], settings: Settings, client: Client, question_id: int) -> dict:
    rules, now = settings.ask, datetime.now(UTC)
    with sessions() as s:
        question = s.get_one(Question, question_id)
        text, before = question.text, earlier(s, question, rules.remembered)
        records = standing(s, settings, now)
    evidence: list[int] = []
    for left in range(rules.rounds - 1, -1, -1):
        written: list[Point] = []

        def check(reply: Reply) -> None:
            if not reply.answer and not (reply.look_up and left):
                raise ValueError("neither an answer nor something to look up")
            written[:] = [p.model_copy(deep=True) for p in reply.answer]  # before claims are dropped

        result = run_agent(
            sessions, settings, client, "ask", Reply, evidence_ids=evidence[:rules.max_evidence],
            inputs={"question": text, "earlier": before, "lookups_left": left, "records": records},
            text_chars=rules.text_chars, check=check, as_of=now)
        with sessions.begin() as s:
            row = s.get_one(Question, question_id)
            row.run_ids = [*row.run_ids, result.run_id]
        if result.output.answer:
            return checked(result.output.answer, written, records, text)
        with sessions() as s:
            for wish in result.output.look_up[:4]:
                name, found, cited = look_up(s, settings, wish, now)
                records[name] = found
                evidence = list(dict.fromkeys([*cited, *evidence]))  # the newest wish first, since the list is cut
    raise AssertionError("the last round always answers or fails")


def earlier(s: Session, question: Question, count: int) -> list[dict]:
    if question.chat_id is None or not count:
        return []
    rows = s.scalars(select(Question).where(
        or_(Question.id == question.chat_id, Question.chat_id == question.chat_id), Question.id < question.id,
        Question.status == "answered").order_by(Question.id.desc()).limit(count)).all()
    return [{"question": r.text, "answer": " ".join(p["text"] for p in r.answer["points"])} for r in reversed(rows)]


def checked(points: list[Point], written: list[Point], records: dict, question: str) -> dict:
    """Keep what holds up, and mark what rests on nothing or has a number that the data doesn't show."""
    kept, left_out = [], 0
    known = numbers_in(records) | numbers_in(question)
    for point, before in zip(points, written, strict=True):
        if before.claims and not point.claims:
            left_out += 1
            continue
        names = [n for n in dict.fromkeys(point.records) if n in records]
        said = known | numbers_in([c.quote for c in point.claims])
        kept.append({"text": point.text, "records": names, "claims": [c.model_dump() for c in point.claims],
                     "unknown_numbers": [shown for shown, value, digits in numbers(point.text)
                                         if value > 10 and not any(abs(value - x) <= .5 * 10 ** -digits + 1e-9 for x in said)]})
    return {"points": kept, "left_out": left_out}


SIZES = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9, "t": 1e12, "trillion": 1e12}
INDEXES = re.compile(r"S&P 500|Nasdaq 100|Russell 2000")
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?(?:\s?(?:thousand|million|billion|trillion)\b|[KMBT]\b)?")


def numbers(text: str) -> Iterable[tuple[str, float, int]]:
    """Each number in a text as written, its value, and how many digits after the point it was given with."""
    for match in NUMBER.finditer(INDEXES.sub("", text)):
        digits = re.match(r"[\d,.]+", shown := match[0])[0].rstrip(",.")
        size = SIZES.get(shown[len(digits):].strip(" ,.").lower(), 1)
        after = len(digits.partition(".")[2])
        yield shown.rstrip(",. "), float(digits.replace(",", "")) * size, after - len(str(int(size))) + 1


def numbers_in(value) -> set[float]:
    if isinstance(value, bool) or value is None:
        return set()
    if isinstance(value, int | float):
        return {abs(float(value))}
    if isinstance(value, str):
        return {number for _, number, _ in numbers(value)}
    parts = [*value, *value.values()] if isinstance(value, dict) else value
    return set().union(*map(numbers_in, parts))


# --- what it is shown. Percentages are given as such, so that Claude has nothing to work out


def pct(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(100 * value, digits)


def standing(s: Session, settings: Settings, now: datetime) -> dict:
    """What every question starts from: the account, the goals, and the themes and forecasts in brief."""
    account, goals = q.account(s, now), current_goals(s)
    records = {
        "goals": goals.model_dump(exclude_defaults=True) if goals else "none saved yet",
        "themes": [{"id": t.id, "name": t.name, "stage": t.stage, "direction": t.direction, "summary": t.summary,
                    "changed": t.change, "companies": t.companies} for t in q.themes(s, now)],
        "forecasts": [brief(f) for f in q.forecasts(s, now, limit=40)]}
    if watching := q.watchlist(s, now):
        records["watchlist"] = [{"ticker": w.ticker, "company": w.name, "price_usd": w.price, "past_day_pct": pct(w.day),
                                 "past_month_pct": pct(w.month)} for w in watching]
    if account is None:
        records["account"] = "practice trading has not started"
    else:
        risk = q.risk(s, account, now)
        records["account"] = {
            "simulated": True, "as_of": account.day.isoformat(), "value_usd": round(account.equity, 2),
            "started_with_usd": account.start, "opened": account.opened.isoformat(), "gain_pct": pct(account.gain_pct, 2),
            "cash_usd": round(account.cash, 2), "cash_pct": pct(account.cash / account.equity),
            "new_trades": "paused" if q.halts(s) else "on",
            "positions": [{"ticker": p.ticker, "company": p.name, "value_usd": round(p.value, 2),
                           "share_of_account_pct": pct(p.value / account.equity), "gain_pct": pct(p.gain_pct),
                           "bought_on": p.bought_on.isoformat(), "sold_below_pct_from_now": pct(p.stop / p.price - 1) if p.price else None,
                           "theme_id": p.theme_id, "forecast_id": p.thesis_id} for p in account.positions]}
        records["risk"] = {m.name: f"{m.shown}. {m.about}" for m in risk.measures} | ({"not_measured": risk.missing} if risk.missing else {})
        records["limits"] = [{"name": m.name, "used_pct": round(m.used, 1), "limit_pct": m.most}
                             for m in q.limits(s, settings, account)]
        records["goal_checks"] = [{"goal": c.name, "met": c.met, "now": c.now} for c in q.goal_checks(s, goals, account)]
    if readings := q.broker(s):
        records["broker"] = [{
            "read_at": r.read_at.isoformat(), "practice_account": r.practice, "currency": r.currency, "value": round(r.equity, 2),
            "cash": round(r.cash, 2), "positions": r.positions} for r in readings]
    return records


def brief(f) -> dict:
    return {"id": f.id, "ticker": f.ticker, "company": f.name, "made_on": f.at.date().isoformat(), "stance": f.stance,
            "against": f.benchmark, "trading_days": f.horizon_days, "probability_pct": pct(f.probability, 0),
            "review": f.review and f.review.verdict, "reviewed_probability_pct": f.review and pct(f.review.adjusted_probability, 0),
            "ahead_of_benchmark_so_far_pct": pct(f.lead)}


def look_up(s: Session, settings: Settings, wish: LookUp, now: datetime) -> tuple[str, object, list[int]]:
    """The record's name, what it holds and the evidence behind it."""
    what = " ".join(wish.what.split())[:60]
    name = f"{wish.kind}: {what}".removesuffix(": ")
    found = {"company": _company, "theme": _theme, "forecast": _forecast, "news": _news, "economy": _economy}[wish.kind](
        s, settings, what, now)
    return (name, "not found", []) if found is None else (name, *found)


def _company(s: Session, settings: Settings, what: str, now: datetime):
    match = q.search(s, what, limit=1)
    c = q.company(s, match[0].ticker, "1y", now) if match else None
    if c is None:
        return None
    news = [n.id for n in c.news]
    return {"ticker": c.ticker, "company": c.name, "price_usd": c.price, "price_day": c.day and c.day.isoformat(),
            "moves_pct": {k: pct(v) for k, v in c.moves}, "lowest_close_usd": c.low, "highest_close_usd": c.high,
            "company_value_usd": c.value and round(c.value), "accounts_of_the_past_year": reported(c.ratios), "shares_bet_against_pct": c.short,
            "linked_to": [{"theme": r.theme, "because": r.mechanism, "direction": "gains" if r.bullish else "loses"} for r in c.reasons],
            "ties": [{"kind": t.kind, "company": t.name} for t in c.ties],
            "forecasts": [brief(f) | {"case": f.summary} for f in c.forecasts], "news_evidence_ids": news}, news


def reported(r) -> dict | None:
    """What the company's own reports say, with percentages ready-made."""
    def rounded(value: float | None) -> float | None:
        return value if value is None else round(value, 1)

    return None if r.until is None else {
        "year_until": r.until.isoformat(), "sales_usd": r.sales, "profit_usd": r.profit, "sales_growth_pct": pct(r.growth),
        "profit_of_sales_pct": pct(r.margin), "price_to_profit": rounded(r.price_to_profit), "price_to_sales": rounded(r.price_to_sales),
        "price_to_free_cash": rounded(r.price_to_cash), "debt_to_equity": rounded(r.debt_to_equity)}


def _theme(s: Session, settings: Settings, what: str, now: datetime):
    t = q.theme(s, int(what), now) if what.isdecimal() and len(what) < 10 else None
    if t is None:
        return None
    links = t.chain.links if t.chain else []
    return {"name": t.name, "summary": t.summary, "stage": t.stage, "direction": t.direction, "confidence_pct": pct(t.confidence, 0),
            "gains": t.gains, "loses": t.loses, "signs_to_expect": t.expected_signs, "would_disprove_it": t.disproof, "changed": t.change,
            "companies": [{"company": k.company, "ticker": k.ticker, "because": k.mechanism, "gains": k.bullish,
                           "past_month_pct": pct(k.month)} for k in links],
            "claims": plain_claims(t.claims)}, [c.evidence_id for c in (*t.claims, *(c for k in links for c in k.claims))]


def _forecast(s: Session, settings: Settings, what: str, now: datetime):
    f = q.forecast(s, int(what), settings, now) if what.isdecimal() and len(what) < 10 else None
    if f is None:
        return None
    size = q.size(s, settings, s.get_one(Thesis, f.id), f.review, now)
    return brief(f) | {
        "case": f.summary, "what_could_move_it": f.catalysts, "case_against": f.counterargument, "wrong_if": f.invalidation,
        "ends": f.ends.isoformat(), "theme": f.theme, "reviewer_found": f.review.reasons if f.review else None,
        "claims": plain_claims(f.claims), "replaced_by_newer": bool(f.newer),
        "limits_would_refuse_because": size.refusals if size else None}, [c.evidence_id for c in (*f.claims, *f.review_claims)]


def _news(s: Session, settings: Settings, what: str, now: datetime):
    words = [w for w in re.findall(r"[\w&'-]+", what) if len(w) > 1][:3]
    if not words:
        return None
    rows = s.scalars(select(Evidence).where(
        Evidence.kind.in_(q.KINDS), Evidence.duplicate_of.is_(None), Evidence.first_seen_at <= now,
        Evidence.first_seen_at > now - timedelta(days=45),
        *(or_(Evidence.title.icontains(w, autoescape=True), Evidence.text.icontains(w, autoescape=True)) for w in words))
        .order_by(Evidence.first_seen_at.desc()).limit(12)).all()
    return ({"evidence_ids": [e.id for e in rows]}, [e.id for e in rows]) if rows else None


def _economy(s: Session, settings: Settings, what: str, now: datetime):
    return {"figures": [{"name": f.name, "value": f.value, "note": f.note, "date": f.day.isoformat()} for f in q.figures(s, settings, now)],
            "coming_up": [{"day": e.day.isoformat(), "event": e.name} for e in q.calendar(s, settings, now)]}, []


def plain_claims(claims) -> list[dict]:
    return [{"statement": c.statement, "evidence_id": c.evidence_id} for c in claims]
