"""What our own message states as a fact, clause by clause (D120): that we hold something, what costs what, that a week is settled. Used for messages
that go out without the owner seeing them. What code finds wrong here goes back to the writer once, with the reason, and then to the owner."""

from __future__ import annotations

import re
from typing import Any, Callable

from . import pages

_NEG = re.compile(r"\b(?:not|no|never|none|neither|nor|cannot|without|isn't|lacks?|lacking|missing)\b|n't\b", re.I)
_NO_TROUBLE = re.compile(r"\b(?:no|not an?) (?:problem|issue|worries|trouble|doubt|question)\b|^\W*no\b\s*(?:,|(?=(?:we|it|i)\b))|\bnot only\b", re.I)
# Their words or their wish said back, or something that is still to be found out: nothing is claimed there.
_THEIR_WORDS = re.compile(r"\b(?:you|your \w+|your) (?:\w+ )?(?:asked?|asking|need(?:ed|s)?|mention(?:ed)?|wrote|require[ds]?|requirements?|questions?|want(?:ed)?|said|request(?:ed)?|prefer(?:red)?|named|"
                          r"would like|have (?:asked|chosen))\b|\b(?:question|request|requirement|need|wish|order) (?:about|on|for|is|of|to)\b|\b(?:ask(?:ed)?|asking) (?:\w+ )?(?:about|for)\b|^\W*(?:about|regarding|on|as for) \S+(?: \S+){0,4}\W*$", re.I)
# ... unless the same clause also says that it is so: "your requirement for FedRAMP is met", "your order for week 2 is confirmed".
_IS_SO = re.compile(r"\b(?:we|it|our \w+|that) (?:\w+ )?(?:do|does|have|has|hold|holds|support|supports|offer|offers|meet|meets|cover|covers|run|runs|provide|provides|include|includes)\b"
                    r"|\b(?:is|are|was|were|been|be|got) (?:\w+ )?(?:met|cover\w*|support\w*|includ\w*|available|confirmed|booked|reserved|scheduled|secured|locked|set|placed|approved|fixed|agreed|in place|yours|done|"
                    r"possible|fine|open|free|ok|okay|satisfied|fulfilled|no problem)\b", re.I)
_OPEN_YET = re.compile(r"\b(?:if|whether|once|when|until|unless|as soon as|before|after|(?:will|to|must|let me|i'll|we'll|need to|have to) (?:\w+ )?(?:check|ask|find out|confirm|look|see|come back|be confirmed))\b", re.I)
_SPLIT = re.compile(r"(?<=[;:])\s+|,\s+(?=(?:and |but |so |which |yes |no )?(?:we|it|our|i|you|the|week|your|this|that|and|but|so|then|from|once)\b)|\s+(?=but\b|however\b)|\s+(?=and (?:we|it|i|week|you|your|the)\b)|\s[\u2013\u2014-]\s", re.I)


def _t(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text.replace("\u2019", "'").replace("\u2011", "-").replace("\u00a0", " ").replace("\u202f", " "))


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", _t(text)) if re.search(r"\w", s)]


def stated(text: str) -> list[str]:
    """The clauses that say something is so: no question, no "not", nothing that is still to be found out, and not their own words."""
    out = []
    for s in sentences(text):
        if s.endswith("?") or re.match(r"\W*(?:if|once|when|as soon as|until|after|unless|before)\b", s, re.I):
            continue
        for c in _SPLIT.split(s):
            bare = _NO_TROUBLE.sub(" ", c)
            if re.search(r"\w", c) and not _NEG.search(bare) and not _OPEN_YET.search(c) and (not _THEIR_WORDS.search(c) or _IS_SO.search(c)):
                out.append(c.strip())
    return out


def not_ours(text: str, claims: list[str], limits: list[str]) -> str | None:
    """A clause that says we have what the owner's evidence says we do not: "yes, we hold SOC 2 Type II"."""
    denied = [m.group(0) for x in limits if (m := pages.DENIES.search(x))]
    if not denied:
        return None
    have, missing = set().union(*map(pages.marks, claims)) if claims else set(), set().union(*map(pages.marks, denied))
    return next((c for c in stated(text) for m in missing - have if re.search(pages.forms(m), c, re.I)), None)


_AIM = re.compile(r"\b(?:targets?|aims?|goals?|objectives?)\b", re.I)
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|percent\b|per cent\b)", re.I)
_CUT = re.compile(r"\b(?:discount|off|reduc\w+|cheaper|lower|less|price|pilot|plan|fee|invoice|credit|refund|rebate|save|saving)\b|[$\u20ac\u00a3]|\bUSD\b", re.I)


def _content(s: str) -> set[str]:
    return {w[:6] for w in re.findall(r"[a-z]{4,}", s.lower())} - {"with", "that", "this", "from", "have", "your", "offer", "were", "their"}


def measured(text: str, claims: list[str], limits: list[str] = ()) -> set[float]:
    """The percentages in a message that are a figure of our evidence and no discount: "99.5% service availability". The figure and what it is about
    must stand together in one claim, and the sentence may not speak of money. Also a figure that we say, truly, we do not offer."""
    ok, no = set(), set()
    for s in sentences(text):
        for p in map(float, _PCT.findall(s)):
            fits = not _CUT.search(s) and any(p in map(float, _PCT.findall(c)) and len(_content(s) & _content(c)) >= 2 for c in claims)
            fits = fits or not _CUT.search(s) and bool(_NEG.search(_NO_TROUBLE.sub(" ", s))) and any(pages.DENIES.search(x) and p in map(float, _PCT.findall(x)) for x in limits)
            (ok if fits else no).add(p)
    return ok - no


def aim_as_fact(text: str, claims: list[str]) -> str | None:
    """A target of ours, told as if it were reached: "we have 99.5% availability"."""
    for s in sentences(text):
        for p in map(float, _PCT.findall(s)):
            if not _AIM.search(s) and any(_AIM.search(c) and p in map(float, _PCT.findall(c)) for c in claims) and not _CUT.search(s):
                return s
    return None


_FOR_THEM = re.compile(r"\b(?:you|your (?:\w+ )?(?:team|company|engineers|developers|people|time))\b[^.!?]*\b(?:will|can|could|would|should|cuts?|saves?|gets?|sees?)\b|\byou'll\b|\bexpect\b", re.I)


def result_as_promise(text: str, claims: list[str]) -> str | None:
    """What one customer reached, told as what they will reach: "your team will cut review time by 42%"."""
    have = {p for c in claims for p in map(float, _PCT.findall(c))}
    return next((s for s in sentences(text) if have & set(map(float, _PCT.findall(s))) and _FOR_THEM.search(s)), None)


_AMOUNT = re.compile(r"(?:USD|US\$|\$)\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s?(?:USD|dollars?\b)", re.I)


def price_of_the_other(text: str, pilot: float | None, price: float | None, unit: str) -> str | None:
    """The right amount beside the wrong thing: the plan's name with the pilot's price, or the other way round."""
    if not pilot or not price or pilot == price:
        return None
    words = [w for w in re.findall(r"[a-z]{4,}", unit.lower()) if w != "pilot"]
    for s in sentences(text):
        for c in _SPLIT.split(s):
            amounts = {float((a or b).replace(",", "")) for a, b in _AMOUNT.findall(c)}
            is_pilot, is_plan = bool(re.search(r"\bpilots?\b", c, re.I)), bool(words) and all(w in c.lower() for w in words)
            if amounts and is_pilot != is_plan and (pilot if is_pilot else price) not in amounts and amounts & {pilot, price}:
                return c.strip()
    return None


_SETTLED = re.compile(r"\b(?:confirmed|booked|reserved|scheduled|locked(?: in)?|secured|guaranteed|all set|set|in place|placed|approved|blocked|fixed|yours|agreed|final|done|held|saved|allocated)\b"
                      r"|\b(?:reserve|book|block|secure|hold|lock|save|confirm|schedule)(?:d|ed)?\b", re.I)
_START = re.compile(r"\b(?:start(?:s|ing)?|begin(?:s|ning)?|pilots?|orders?|place|spot|slot|kick[- ]?off|onboard(?:ing)?)\b", re.I)
_CALL = re.compile(r"\b(?:call|meeting|talk|chat|slot|speak)\b", re.I)


_NOTED = re.compile(r"\b(?:noted|written down|wrote down|passed (?:it|this|that|your \w+)|have your (?:order|wish|request))\b", re.I)      # taken in, and nothing said about it


def week_promised(text: str, ordered: Callable[[int], bool], may_start: Callable[[int], bool]) -> str | None:
    """A clause that tells them a start is settled although nothing is ordered, or that they can start in a week that nobody here has cleared.
    `ordered(n)`: their order for week n stands (0: any week); `may_start(n)`: everybody was asked and nobody closed it."""
    named = [int(x) for m in pages.week_tokens(text) for x in m]
    for c in stated(text):
        weeks = [int(x) for m in pages.week_tokens(c) for x in m]
        settled = _SETTLED.search(c)
        if settled and not weeks and named and re.match(r"\W*(?:(?:and|so|yes|but|then)\W+)*(?:it|that|this|your (?:week|place|date))\b", c, re.I) and not _CALL.search(text):
            weeks = named       # "You asked for week 2, and it is confirmed."
        if not weeks and (not _START.search(c) or not settled or _CALL.search(c)):
            continue
        if settled:
            if not all(map(ordered, weeks or [0])):
                return c
        elif not _NOTED.search(c) and not all(ordered(n) or may_start(n) for n in weeks):
            return c
    return None


def without_weeks(text: str) -> str:
    """The text without "week 3": which week it is, is checked by week_promised; it is no figure about us."""
    return re.sub(r"\bweeks? \d{1,2}\b", "week", text, flags=re.I)
