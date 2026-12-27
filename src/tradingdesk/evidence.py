"""Reading and writing evidence without letting an agent see the future."""

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import select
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


def add_evidence(session: Session, **fields) -> int:
    """Insert one item and return its id. An exact repeat from the same source keeps the first row."""
    body = normalize(fields["title"]) + "\n" + normalize(fields["text"])
    fields["content_hash"] = hashlib.sha256(body.encode()).hexdigest()
    new_id = session.scalar(
        insert(Evidence).values(**fields)
        .on_conflict_do_nothing(index_elements=["source", "content_hash"])
        .returning(Evidence.id))
    if new_id is not None:
        return new_id
    return session.scalars(select(Evidence.id).where(
        Evidence.source == fields["source"],
        Evidence.content_hash == fields["content_hash"])).one()


def load_evidence(session: Session, ids: Iterable[int], as_of: datetime) -> Sequence[Evidence]:
    """Load the given rows, refusing any that was not yet known at as_of."""
    wanted = set(ids)
    rows = session.scalars(select(Evidence).where(Evidence.id.in_(wanted)).order_by(Evidence.id)).all()
    if missing := wanted - {r.id for r in rows}:
        raise ValueError(f"evidence not found: {sorted(missing)}")
    if late := [r.id for r in rows if r.first_seen_at > as_of]:
        raise FutureEvidenceError(f"evidence first seen after {as_of.isoformat()}: {late}")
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
