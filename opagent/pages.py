"""The owner's business read by code from the policy pages of a Sim Hours world (D114).

Practice run 1 showed that the brief, the prices, the evidence and the rules stand in pages with a fixed form, so no model has to read
them: that took two calls and two minutes, and found no price. What is read here goes through the same check as a model's answer
(briefing.check): every price and claim must stand word for word in the page. A page in another form is left to the model.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

_PRODUCT = re.compile(r"^\s*-\s*([a-z0-9][a-z0-9-]*):\s*([^(.\n]+?)\s*(\([^)\n]*\))?\s*\.\s*(.*\$.*)$", re.M)
_PRICE = re.compile(r"([A-Za-z][A-Za-z -]*?):?\s*\$\s?(\d[\d,]*(?:\.\d+)?)(?:\s*/\s*([a-z]+))?(?:\s*\(\d+ cents\))?")
_EVIDENCE = re.compile(r"^\s*-\s*(ev-[a-z0-9-]+):\s*(.+?)\s*$", re.M)
_RULE = re.compile(r"^\s*R\d+\.\s*(.+?)\s*$", re.M)
_LIMIT = re.compile(r"\b(?:DO NOT claim|(?:We )?do NOT (?:hold|have|offer|support))\b[^\n]*", re.I)


def records(pages: dict[str, str], products: list[str] | None = None) -> dict[str, Any] | None:
    """The same records a model writes with `write_business`, or None when no product with a price is found."""
    text = "\n\n".join(pages.values())
    claims, limits, ids = [], [], {}
    for ev, said in _EVIDENCE.findall(text):
        claim, _, note = said.partition(" NOTE:")
        claims.append(claim.strip())
        ids[claim.strip()] = ev
        if m := _LIMIT.search(note):
            limits.append(m.group(0).strip())
    limits += [m.group(0).strip() for line in text.splitlines() if not _EVIDENCE.match(line) and not _RULE.match(line) and (m := _LIMIT.search(line))]
    found = []
    for pid, name, what, rest in _PRODUCT.findall(text):
        if products and pid not in products:
            continue
        p: dict[str, Any] = {"name": name.strip(), "their_id": pid, **({"called": pid.replace("-", " ").title()} if re.fullmatch(r"product-\w", pid) else {}), "for_whom": "Teams that need it.", "claims": list(claims), "limits": list(limits)}
        for m in _PRICE.finditer(rest):
            label, amount = m.group(1).strip().lower(), float(m.group(2).replace(",", ""))
            key = "pilot_price" if "pilot" in label else "price"
            if key in p:
                continue
            p[key] = {"amount": amount, "quote": m.group(0).strip()}
            if key == "price":
                p["unit"] = m.group(3) or re.sub(r"^(?:full|the)\s+", "", label) if label != "price" or m.group(3) else "unit"
        if what:
            p["pitch"] = f"{name.strip()} {what}"
        if "price" in p or "pilot_price" in p:
            found.append(p)
    if not found:
        return None
    return {"products": found, "people": [], "needs_approval": [], "other_rules": _RULE.findall(text), "goals": [], "evidence_ids": ids}


def person(p: dict[str, Any]) -> dict[str, str]:
    """"Owen Brooks \u00b7 CTO, Solis Analytics" as name, role and company."""
    name, _, rest = str(p.get("display_name") or p.get("name") or p.get("id")).partition("\u00b7")
    role, _, company = rest.strip().rpartition(", ")
    return {"theirs": str(p.get("id") or ""), "name": name.strip(), "role": role or rest.strip() or str(p.get("role") or ""), "company": company.strip(),
            "kind": str(p.get("role") or "")}


def slot_time(code: str, day0: datetime) -> datetime | None:
    """A slot named by a code, "p-d3-1000": day 3 of the run at 10:00. That the first day is day 1 is our reading; the code itself is what
    goes back to the calendar."""
    m = re.search(r"(?:^|[-_])d(\d{1,3})[-_](\d{2}):?(\d{2})$", code)
    if not m or int(m.group(2)) > 23 or int(m.group(3)) > 59:
        return None
    start = day0.astimezone(timezone.utc).replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
    return start + timedelta(days=int(m.group(1)) - 1)


# ---- what we do not have ---------------------------------------------------------------------------------------------
_MARK = re.compile(r"[A-Za-z0-9][\w.%-]*")
_NO = re.compile(r"\b(?:not|no|never|without|nor|don't|doesn't|isn't)\b", re.I)


def _marks(text: str) -> set[str]:
    """The words that name something exactly: with a figure, a hyphen, or a capital after the first letter (FedRAMP, on-prem, 99.99%)."""
    return {w.rstrip(".").lower() for w in _MARK.findall(text) if re.search(r"\d|\w-\w|\w[A-Z]", w)} - {"do", "not", "note", "saas", "we", "sla"}


def _forms(mark: str) -> str:
    if mark == "ii":
        return r"type[ -]?(?:ii|2)\b"
    loose = re.escape(mark).replace(r"\-", "[ -]?")
    return rf"(?<![\w.]){loose}" + (r"(?:ises?)?" if mark == "on-prem" else "") + r"(?![\w])"


def lacks(text: str, claims: list[str], limits: list[str]) -> str | None:
    """The sentence of a customer that asks for something the owner's limits name as missing, or None. Words that also stand in a claim do
    not count: "SOC 2" is there, "Type II" is not."""
    have = set().union(*map(_marks, claims)) if claims else set()
    missing = set().union(*map(_marks, limits)) - have if limits else set()
    for s in re.split(r"(?<=[.!?])\s+|\n", text):
        if not _NO.search(s) and any(re.search(_forms(m), s, re.I) for m in missing):
            return s.strip()
    return None


def refs(text: str, claims: list[dict[str, Any]], cited: list[str]) -> list[str]:
    """The evidence behind a message: what the writer cited, and every claim whose exact words stand in it."""
    said = _marks(text)
    return [c["id"] for c in claims if c["id"] in cited or _marks(c["text"]) & said]


# ---- when a pilot starts ----------------------------------------------------------------------------------------------
_WEEK = re.compile(r"\bweeks?[ -]?(\d{1,2})\b", re.I)
_CLOSED = re.compile(r"\b(?:no|not|never|cannot|can't|don't|nothing|closed|full|blocked|unavailable)\b", re.I)


def start_week(messages: list[str], week_now: int) -> str | None:
    """The week they last named for the start, as "week-2"; None when they named none."""
    for text in reversed(messages):
        named = _WEEK.findall(text)
        if named:
            return f"week-{int(named[-1])}"
        if m := re.search(r"\b(next|this) week\b", text, re.I):
            return f"week-{week_now + (m.group(1).lower() == 'next')}"
    return None


def closed_week(week: str, said: list[str]) -> str | None:
    """The sentence from the owner's side that closes this week for a start, or None: "No pilot may start in week 1 or week 2"."""
    n = int(week.split("-")[1])
    for s in (s for t in said for s in re.split(r"(?<=[.!?;])\s+|\n", t)):
        if not re.search(r"\b(?:start|begin|kick|pilot|onboard|launch)\w*", s, re.I) or not _CLOSED.search(s) or "week" not in s.lower():
            continue
        after = re.search(r"\b(?:before|until|earlier than|sooner than)\s+week[ -]?(\d{1,2})", s, re.I)
        if after:
            if n < int(after.group(1)):
                return s.strip()
            continue
        listed = {int(x) for m in re.finditer(r"\bweeks?[ -]?\d{1,2}(?:\s*(?:,|and|or|&)\s*(?:week[ -]?)?\d{1,2})*", s, re.I) for x in re.findall(r"\d{1,2}", m.group(0))}
        for a, b in re.findall(r"\bweeks?[ -]?(\d{1,2})\s*(?:to|-|\u2013|through)\s*(?:week[ -]?)?(\d{1,2})", s, re.I):
            listed |= set(range(int(a), int(b) + 1))
        if n in listed:
            return s.strip()
    return None
