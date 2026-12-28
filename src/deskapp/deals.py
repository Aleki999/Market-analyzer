"""Mergers and takeovers, worked out from the filings that name the companies. Plain functions, no database.

A filing says which companies it concerns, but not reliably who buys whom, so the app doesn't say it either.
"""

import math
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace as Item

# How far a deal has come, by its filings: rank and what the form means.
STAGES = {"425": (1, "Announced"), "S-4": (2, "New shares being registered to pay for it"), "F-4": (2, "New shares being registered to pay for it"),
          "PREM14A": (3, "Shareholder vote being prepared"), "SC 14D9": (4, "Offer to shareholders, answered by the board"),
          "DEFM14A": (4, "Shareholders have been called to vote"), "SC TO-T": (5, "Offer to shareholders is open or has just ended")}
# These can also concern something else, such as exchanging a company's own bonds.
UNSURE = ("S-4", "F-4")
SHELL = re.compile(r"\bAcquisitions? (Corp|Co|Company|Ltd|Limited|Inc|Holdings)\b", re.IGNORECASE)  # some shells are filed under another trade


def company(name: str) -> str:
    """Names in capitals are written the usual way."""
    name = name.split(" /")[0].split("/")[0].strip()
    return " ".join(w if len(w) < 4 and w not in ("INC", "LTD", "CO", "THE") else w.capitalize() for w in name.split()) if name.isupper() else name


def group(filings: Sequence[Item]) -> list[Item]:
    """One entry per deal, the latest first. `filings` have accession, form, filed_at and parties."""
    groups: dict[frozenset, list[Item]] = {}
    for f in filings:
        groups.setdefault(frozenset(p["cik"] for p in f.parties), []).append(f)
    # A filing with one company belongs to the deal that names it with others, if there is just one.
    for alone in [k for k in groups if len(k) == 1]:
        deals = [k for k in groups if alone < k]
        if len(deals) == 1:
            groups[deals[0]] += groups.pop(alone)
    found = []
    for rows in groups.values():
        rows.sort(key=lambda f: f.filed_at)
        forms = {f.form.removesuffix("/A") for f in rows}
        if forms <= set(UNSURE):
            continue
        parties = {p["cik"]: p for f in rows for p in f.parties}
        subjects = {p["cik"] for f in rows for p in f.parties if p["about"]}
        ordered = sorted(parties.values(), key=lambda p: (p["cik"] not in subjects, p["ticker"] is None, p["name"]))
        rank, stage = max(STAGES[form] for form in forms)
        last = rows[-1]
        found.append(Item(companies=[Item(name=company(p["name"]), ticker=p["ticker"]) for p in ordered], stage=stage, rank=rank, count=len(rows), first=rows[0].filed_at,
                          last=last.filed_at, shell=any(p["shell"] or SHELL.search(p["name"]) for f in rows for p in f.parties),
                          url=f"https://www.sec.gov/Archives/edgar/data/{last.parties[0]['cik']}/{last.accession.replace('-', '')}/{last.accession}-index.htm"))
    return sorted(found, key=lambda d: d.last, reverse=True)


def reading(price: float, offer: float, before: float, days: int) -> Item:
    """What a price says about a cash offer, if the stock would fall back to its earlier price without the deal."""
    gain = offer / price - 1
    chance = (price - before) / (offer - before) if offer > before else None
    return Item(gain=gain, yearly=math.exp(growth) - 1 if (growth := math.log(offer / price) * 365 / days) < 3 else None,  # beyond that it says nothing
                lose=before / price - 1, chance=chance if chance is not None and 0 <= chance <= 1 else None)


def recent(deal: Item, now: datetime) -> bool:
    return deal.last > now - timedelta(days=45)
