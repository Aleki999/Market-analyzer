"""Reading and writing evidence without letting an agent see the future."""

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime

from pydantic import BaseModel
from rapidfuzz import fuzz, process
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .tables import Evidence

# Typography that differs between a web page and a model's copy of it.
_TYPOGRAPHY = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
                             "\u2013": "-", "\u2014": "-"})
MIN_QUOTE_CHARS = 12


class FutureEvidenceError(ValueError):
    pass


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHY)
    return re.sub(r"\s+", " ", text).strip()


def add_evidence(session: Session, **fields) -> tuple[int, bool]:
    """Insert one item and return its id and whether it is new.

    An exact repeat from the same source keeps the first row. Social posts are the exception: the
    same words from two accounts are two posts, which is how copied campaigns are spotted.
    """
    body = normalize(fields["title"]) + "\n" + normalize(fields["text"])
    if fields["kind"] == "social":
        body += "\n" + fields["external_id"]
    fields["content_hash"] = hashlib.sha256(body.encode()).hexdigest()
    new_id = session.scalar(
        insert(Evidence).values(**fields)
        .on_conflict_do_nothing(index_elements=["source", "content_hash"])
        .returning(Evidence.id))
    if new_id is not None:
        return new_id, True
    return session.scalars(select(Evidence.id).where(
        Evidence.source == fields["source"],
        Evidence.content_hash == fields["content_hash"])).one(), False


def withdraw_posts(session: Session, *conditions) -> int:
    """Erase the text of matching social posts, keeping the row so that counts stay right."""
    return session.execute(
        update(Evidence)
        .where(Evidence.kind == "social", Evidence.withdrawn_at.is_(None), *conditions)
        .values(title="", text="", withdrawn_at=func.now())).rowcount


def fingerprint(title: str, text: str) -> str:
    return normalize(f"{title} {text}")[:500].lower()


def find_near_duplicate(item: str, earlier: dict[int, str]) -> int | None:
    """Return the id of an earlier fingerprint saying nearly the same thing with the same numbers."""
    if len(item) < 60:
        return None
    match = process.extractOne(item, earlier, scorer=fuzz.token_sort_ratio, score_cutoff=92)
    if match and re.findall(r"\d+", match[0]) == re.findall(r"\d+", item):
        return match[2]
    return None


def load_evidence(session: Session, ids: Iterable[int], as_of: datetime) -> Sequence[Evidence]:
    """Load the given rows, refusing any that was not yet known at as_of."""
    wanted = set(ids)
    rows = session.scalars(select(Evidence).where(Evidence.id.in_(wanted)).order_by(Evidence.id)).all()
    if missing := wanted - {r.id for r in rows}:
        raise ValueError(f"evidence not found: {sorted(missing)}")
    if late := [r.id for r in rows if r.first_seen_at > as_of]:
        raise FutureEvidenceError(f"evidence first seen after {as_of.isoformat()}: {late}")
    if gone := [r.id for r in rows if r.withdrawn_at]:
        raise ValueError(f"evidence withdrawn: {gone}")
    return rows


def drop_unsupported_claims(output: BaseModel, evidence: Sequence[Evidence]) -> list[dict]:
    """Remove, in place, every claim whose quote is not in its cited evidence. Returns those removed."""
    texts = {e.id: (normalize(e.title), normalize(e.text)) for e in evidence}
    dropped: list[dict] = []

    def problem(claim) -> str | None:
        if claim.evidence_id not in texts:
            return "evidence was not supplied to this agent"
        quote = normalize(claim.quote)
        if len(quote) < MIN_QUOTE_CHARS:
            return "quote is too short to verify"
        if not any(quote in part for part in texts[claim.evidence_id]):
            return "quote does not appear in the evidence"
        return None

    def visit(value) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, BaseModel):
            for name in type(value).model_fields:
                child = getattr(value, name)
                if name != "claims":
                    visit(child)
                    continue
                kept = []
                for claim in child:
                    if reason := problem(claim):
                        dropped.append({**claim.model_dump(), "reason": reason})
                    else:
                        kept.append(claim)
                setattr(value, name, kept)

    visit(output)
    return dropped
