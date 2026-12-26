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
            "kind": str(p.get("role") or ""), "ask": [q.strip()[:500] for q in p.get("suggested_questions") or [] if isinstance(q, str) and q.strip()]}


def slot_time(code: str, day0: datetime) -> datetime | None:
    """A slot named by a code, "p-d3-1000": day 3 of the run at 10:00. The first day is day 0, as in the market's own events of practice run 1:
    a run that began on 22 December sent day 4 on the 26th and day 5 on the 27th (D117). The code itself goes back to the calendar."""
    m = re.search(r"(?:^|[-_])d(\d{1,3})[-_](\d{2}):?(\d{2})$", code)
    if not m or int(m.group(2)) > 23 or int(m.group(3)) > 59:
        return None
    start = day0.astimezone(timezone.utc).replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
    return start + timedelta(days=int(m.group(1)))


# ---- what code may act on alone (D115) --------------------------------------------------------------------------------
# Code acts on a customer's sentence only when it knows every word in it. One strange word ("another vendor", "last year") and it only asks
# or tells the owner. Lists of forbidden words can not be complete; with a list of known words, a word we never thought of leads to a question.
PLAIN = _PLAIN = frozenset("""a an the and or so also then now yes ok okay hi hello thanks thank you please we i us our me it is are be for to of in on at by with from this that your
let's lets go ahead start starting starts begin beginning order ordering book booking take run do get started proceed move forward ready happy glad want wants like would we'd i'd we'll i'll need
pilot standard week weeks next first one can could may will price listed brief's brief product agreed schedule arrange set up have call meeting jump hop us time slot submit submitting place placing month team person people calendar minute minutes grab find short quick brief technical overview demo chat intro introduction walkthrough talk""".split())
_ASKED = frozenset("""a an the and or so also then yes hi hello thanks please we i us our it is are there any be for to of in on at with your you do does did have has hold offer support
provide run runs running work works can could need needs require requires want must product service system solution tool version report option deployment deployed deploy installed install hosted
host sign signed certified certification certificate authorised authorized authorisation compliant compliance fully full before use sla uptime dedicated availability soc type available""".split())
_OWNERS = _PLAIN | frozenset("""pilots starts orders new any may must only customers clients fine good open possible available allowed welcome works free onboarding launch launches delivery
no not never cannot before until till than earlier later earliest latest sooner onwards after commit nothing closed as soon first
every each all order's pilot's orders' pilots'""".split())


def understood(text: str, known: frozenset[str] = _PLAIN, names: list[str] = ()) -> bool:
    """Every word is one we know: no other company, person, time or condition can hide in the sentence. Figures and product names count as known."""
    for n in sorted(filter(None, names), key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(n)}(?!\w)", " ", text, flags=re.I)
    text = re.sub(r"\b(weeks?)[ -](?:one|two|three|four|five|six|seven|eight|nine|ten)\b", r"\1", text, flags=re.I)
    return all(w in known for w in re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", text.replace("\u2019", "'").lower()))


# ---- what we do not have ---------------------------------------------------------------------------------------------
_MARK = re.compile(r"[A-Za-z0-9][\w.%-]*")
_NO = re.compile(r"\b(?:not|no|never|without|nor|cannot)\b|n't\b", re.I)
_NO_NEED = re.compile(r"\b(?:do not|don't|does not|doesn't|did not|didn't|no longer|never) (?:\w+ )?(?:need|require|want|use|care)\b|\bno need\b", re.I)
_OTHER_WORDS = {"on-prem": r"own (?:servers?|hardware|data ?cent(?:er|re)s?)\b|self[- ]host(?:ed|ing)?\b", "99.99%": r"four nines\b"}


def _marks(text: str) -> set[str]:
    """The words that name something exactly: with a figure, a hyphen, or a capital after the first letter (FedRAMP, on-prem, 99.99%)."""
    return {w.rstrip(".").lower() for w in _MARK.findall(text) if re.search(r"\d|\w-\w|\w[A-Z]", w)} - {"do", "not", "note", "saas", "we", "sla"}


def _forms(mark: str) -> str:
    if mark == "ii":
        return r"type[ -]?(?:ii|2)\b"
    loose = re.escape(mark).replace(r"\-", "[ -]?")
    exact = rf"(?<![\w.]){loose}" + (r"(?:ises?)?" if mark == "on-prem" else "") + r"(?![\w])"
    return rf"(?:{exact}|\b{_OTHER_WORDS[mark]})" if mark in _OTHER_WORDS else exact


def lacks(text: str, claims: list[str], limits: list[str]) -> tuple[str, bool] | None:
    """The sentence of a customer that names something the owner's limits say we do not have, and whether they plainly ask for it. None: nothing
    of the kind. Words that also stand in a claim do not count: "SOC 2" is there, "Type II" is not."""
    have = set().union(*map(_marks, claims)) if claims else set()
    missing = set().union(*map(_marks, limits)) - have if limits else set()
    named, words = None, frozenset(re.findall(r"[a-z]+", " ".join(limits).lower())) - {"not", "no"}
    for s in re.split(r"(?<=[.!?])\s+|\n", text.replace("\u2019", "'")):
        for part in re.split(r"[,;:]\s+", s):
            hit = [f for m in missing if re.search(f := _forms(m), part, re.I)]
            if not hit or _NO_NEED.search(part):
                continue
            rest = part
            for f in [*hit, *(_forms(m) for m in have)]:
                rest = re.sub(f, " ", rest, flags=re.I)
            if not _NO.search(part) and rest.strip(" .!?") and understood(rest, _ASKED | words):
                return s.strip(), True
            named = named or s.strip()
    return (named, False) if named else None


def refs(text: str, claims: list[dict[str, Any]], cited: list[str]) -> list[str]:
    """The evidence behind a message: what the writer cited, and every claim whose exact words stand in it. A bare figure names nothing: "week 2"
    brought the SOC 2 report into a message about an order (D122)."""
    said = {m for m in _marks(text) if not m.isdigit()}
    return [c["id"] for c in claims if c["id"] in cited or _marks(c["text"]) & said]


marks, forms, DENIES = _marks, _forms, _LIMIT        # also read by says.py (D120)


# ---- which product, and which size gets something free ----------------------------------------------------------------
def named_products(text: str, products: list[dict[str, Any]]) -> set[str]:
    """The products a customer names in a sentence about a pilot or an order. A question about another product orders nothing."""
    return {p["their_id"] for s in re.split(r"(?<=[.!?;])\s+|\n", text) if re.search(r"\b(?:pilots?|order(?:ing)?|buy|take|start)\b", s, re.I) for p in products
            for n in (p["name"], p.get("called"), p["their_id"]) if n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", s, re.I)}


_SIZE = re.compile(r"\b(\d{1,5})(?:\s*\+|\s*-?\s*(?:people|persons?|employees|staff|engineers|seats|heads))|\b(?:at least|minimum(?: of)?|over|more than|from|size(?: of| is)?)\s+(\d{1,5})\b(?!\s*%)", re.I)


def free_size(said: list[str]) -> int | None:
    """The smallest company that may get something free, from a rule of the owner's side; the strictest when there are several. None: no such rule."""
    return max((int(a or b) for t in said for s in re.split(r"(?<=[.!?])\s+|\n", t) if re.search(r"\bfree\b", s, re.I) and re.search(
        r"\b(?:compan|people|employees|staff|size|team|engineers)", s, re.I) for a, b in _SIZE.findall(s)), default=None)


# ---- when a pilot starts ----------------------------------------------------------------------------------------------
_COUNT = {w: n for n, w in enumerate("one two three four five six seven eight nine ten".split(), 1)}
_NTH = {w: n for n, w in enumerate("first second third fourth fifth sixth seventh eighth ninth tenth".split(), 1)}
_N = r"(?:\d{1,2}(?!\d|[.,]\d)|" + "|".join(_COUNT) + r")\b"
_WEEKS = re.compile(rf"\b(?:weeks?|wks?)[ -]?(?:no\.? ?|number )?({_N})((?:\s*(?:,\s*(?:and|or)|,|and|or|&|to|-|\u2013|through|/)\s*(?:weeks?[ -]?|wks?[ -]?)?{_N})*)", re.I)
_NTH_WEEK = re.compile(rf"\b({'|'.join(_NTH)}|\d{{1,2}}(?:st|nd|rd|th)) week\b(?! (?:of|in) )", re.I)
_CALENDAR = re.compile(rf"\b(?:calendar|iso) (?:week|wk)|\b(?:kw|cw)[ -]?\d|\bweeks? ?{_N} (?:of|in) (?:the (?:year|month)|(?:next|this) (?:month|year)|20\d\d|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", re.I)
_TOKEN = re.compile(r"<([\d ]+)>")
_ABOUT = r"\b(?:start|begin|kick|launch|onboard|pilot|order|works?\b|suits?\b|fine\b|prefer|best\b|better\b|agreed\b|make (?:it|that)\b|let'?s\b|go live)"
_SHORT = frozenset("then in for how about the from it is be to at so and would great good perfect thanks thank you sounds us we please yes ok okay no".split())
_NOT_THERE = re.compile(r"\b(?:leave|holidays?|vacation|away|closed|busy|fair|freeze|off|impossible|travel\w*|out|full|conference|offsite|blocked|unavailable|after|before|until|"
                        r"till|except|unless|if|earliest|latest|later|late|than|once|over|done|finished|but|anything|maybe|perhaps|when|while|other|another|colleague|vendor|competitor)\b", re.I)


def _weeks_as_tokens(text: str) -> str:
    """"weeks 2 to 4" and "the third week" as <2 3 4> and <3>, so that a list of weeks stays one thing."""
    n = lambda w: int(w) if w.isdigit() else _COUNT[w.lower()]

    def spell(m: re.Match) -> str:
        found, last = {n(m.group(1))}, n(m.group(1))
        for how, w in re.findall(rf"(to|-|\u2013|through|,|and|or|&|/)\s*(?:weeks?[ -]?|wks?[ -]?)?({_N})", m.group(2), re.I):
            found |= set(range(last, n(w) + 1)) if how.lower() in ("to", "-", "\u2013", "through") else {n(w)}
            last = n(w)
        return f"<{' '.join(map(str, sorted(found)))}>"
    text = re.sub(r"\bkick(s|ed|ing)?[ -]?offs?\b", r"start", text.replace("\u2019", "'"), flags=re.I)       # "off" alone means closed
    text = re.sub(r"\b(?:anything|everything|any week|any time|all) but\b", "except", text, flags=re.I)
    text = re.sub(rf"\bfirst ({_N}) weeks\b", lambda m: f"<{' '.join(map(str, range(1, n(m.group(1)) + 1)))}>", text, flags=re.I)
    text = _WEEKS.sub(spell, text)
    return _NTH_WEEK.sub(lambda m: f"<{_NTH.get(m.group(1).lower()) or int(re.match(r'[0-9]+', m.group(1)).group())}>", text)


def _parts(sentence: str) -> list[str]:
    return [p for p in re.split(r"[,;:]\s+|\s+(?:but|while|whereas)\s+|\s[\u2013-]\s", sentence) if p.strip()]


_MONTH_WEEKS = re.compile(r"\bweeks?\b[^.;\n]{0,40}\b(?:of|in) (?:a|any|every|each|the) (?:calendar )?month\b|\b(?:first|second|third|fourth|last) weeks? of (?:a|any|every|each|the) (?:calendar )?month\b", re.I)
_OF_A_MONTH = re.compile(r"\s+(?:of|in) (?:the )?(?:(?:next|this|coming|following) month|(?:january|february|march|april|may|june|july|august|september|october|november|december)\b)", re.I)


def weeks_of_the_month(said: list[str]) -> bool:
    """The owner's side counts weeks inside a calendar month ("the last week of any month"), so week 2 comes back every month (D157)."""
    return any(_MONTH_WEEKS.search(t) for t in said)


def read_week(messages: list[str], week_now: int, weeks: list[int] | None = None, monthly: bool = False) -> tuple[str | None, bool]:
    """The start week they named last, as "week-2", and True when they wrote about it but not clearly. One clear week, or we ask (D115): two weeks,
    or a "not" beside the only one, is a question to them and never a guess."""
    mentioned: set[int] = set()
    for n, text in reversed(list(enumerate(messages))):
        if monthly:         # "week 2 of next month" is this owner's own way to name a week (D157)
            text = re.sub(r"\b(weeks?[ -]?(?:\d|one|two|three|four))" + _OF_A_MONTH.pattern, r"\1", text, flags=re.I)
        if _CALENDAR.search(text):      # a week of the year or of a month, not of this run (D136)
            return None, True
        wrote = weeks[n] if weeks else week_now         # "next week" counts from the day they wrote it (D131)
        text = _weeks_as_tokens(text)
        if not re.search(r"\bwhy not\b", text, re.I):       # "week 3, not week 2" leaves one week
            text = re.sub(r"\b(?:not|instead of|rather than)\s+(?:in |for |from )?<[\d ]+>", " ", text, flags=re.I)
        parts = [p for s in re.split(r"(?<=[.!?])\s+|\n", text) for p in _parts(s)]
        named = {int(x) for p in parts for m in _TOKEN.findall(p) for x in m.split()}
        if not named:       # "next week" counts only where they write about the start
            soon = [m.group(1).lower() for p in parts if (m := re.search(r"\b(next|this) week\b", p, re.I))]
            clear = [p for p in parts if re.search(r"\b(?:next|this) week\b", p, re.I) and re.search(_ABOUT, p, re.I) and not _NO.search(p) and not _NOT_THERE.search(p)]
            if soon and len(set(soon)) == 1 and len(clear) == len(soon):
                week = wrote + (soon[0] == "next")
                if monthly and week > 4:        # the turn of a month: they are asked
                    return None, True
                return (None, True) if mentioned - {week} else (f"week-{week}", False)
            if soon or any(re.search(r"\b(?:in (?:a|\d+|two|three|four) weeks?|(?:a|\d+|two|three|four) weeks? from now)\b", p, re.I) and re.search(_ABOUT, p, re.I) for p in parts):
                return None, True
            continue
        clear = all(re.search(_ABOUT, p, re.I) and not _NO.search(p) and not _NOT_THERE.search(p) or understood(_TOKEN.sub(" ", p), _SHORT) for p in parts if _TOKEN.search(p))
        if len(named) == 1 and clear and not mentioned - named:
            return f"week-{named.pop()}", False
        if len(named) > 1 or clear or any(_TOKEN.search(p) and (_NO.search(p) or _NOT_THERE.search(p)) for p in parts):
            return None, True
        mentioned |= named      # "see you in week 2" changes nothing when week 2 was agreed before
    return None, bool(mentioned)


def week_tokens(text: str) -> list[list[str]]:
    """The weeks a text names, one list for each place."""
    return [m.split() for m in _TOKEN.findall(_weeks_as_tokens(text))]


def week_words(messages: list[str]) -> str | None:
    """The last sentence in which they named a week, for the owner to read with the order."""
    return next((s.strip() for t in reversed(messages) for s in re.split(r"(?<=[.!?])\s+|\n", t)
                 if _TOKEN.search(_weeks_as_tokens(s)) or re.search(r"\b(?:next|this) week\b", s, re.I)), None)


def start_week(messages: list[str], week_now: int) -> str | None:
    return read_week(messages, week_now)[0]


_ON_STARTS = re.compile(r"\b(?:open\b|start|begin|kick|pilot|onboard|launch|orders?\b|deliver|capacity|freeze|frozen|leave\b|holidays?\b|black|closed\b|slots?\b|projects?\b)", re.I)
_SHUT = re.compile(r"\b(?:no|not|never|cannot|nothing|nobody|none|closed|full|blocked|unavailable|black(?:ed)?[ -]?out|freeze|frozen|avoid|leave|holidays?|away|off|shut|busy|"
                   r"without|stopped|impossible)\b|n't\b", re.I)
_OPEN = re.compile(r"\b(?:start\w*|begin\w*|onboard\w*|kick\w*|launch\w*|earliest|next|first|fine|ok|okay|open|free|possible|works|good|available|allowed|welcome|yes)\b", re.I)
_HEDGED = re.compile(r"\b(?:unless|except|apart from|other than|besides|if|maybe|perhaps|probably|might|likely|ideally|prefer\w*|should|tight)\b", re.I)
_BEFORE_IT = [(kind, re.compile(rf"\b(?:{words})\s+$", re.I)) for kind, words in (
    ("from", r"no earlier than|not earlier than|not before|not until|no sooner than|never before"), ("to", r"no later than|not later than|by"),
    ("before", r"before|until|till|earlier than|sooner than|prior to"), ("past", r"later than|after"), ("on", r"from|as of|since|starting(?: in| from)?|beginning(?: in)?"))]
_AFTER_IT = [("on", re.compile(r"^\s*(?:or later|and later|onwards?|or after|and after|at the earliest|upwards)\b", re.I)), ("to", re.compile(r"^\s*(?:or earlier|or before|at the latest)\b", re.I))]


def _verdict_of(part: str, week: int, last: str | None, whole: str) -> str | None:
    """What one part of a sentence says about this week: "shut", "open", "unclear", or None when it says nothing about it. "Open" needs a
    part of which every word is known; a wrong "shut" costs a question to the customer, a wrong "open" an order that may not be."""
    m = _TOKEN.search(part)
    if m is None:
        return None
    if len(_TOKEN.findall(part)) > 1:
        return "unclear"
    weeks, pre, post = set(map(int, m.group(1).split())), part[:m.start()], part[m.end():]
    kind, rest = None, f"{pre} {post}"
    for k, r in _BEFORE_IT:
        if b := r.search(pre):
            kind, rest = k, f"{pre[:b.start()]} {post}"
            break
    for k, r in _AFTER_IT:
        if kind is None and (b := r.search(post)):
            kind, rest = k, f"{pre} {post[b.end():]}"
    if kind is None and (b := re.search(r"\b(earliest|latest)\b", rest, re.I)):
        kind = "from" if b.group(1).lower() == "earliest" else "to"
    shuts, known = _SHUT.findall(rest), "open" if understood(_TOKEN.sub(" ", part), _OWNERS) else "unclear"
    if _HEDGED.search(rest) or len(shuts) > 1 or (kind and len(weeks) > 1):
        return "unclear"
    if kind:
        n, neg = min(weeks), bool(shuts)
        if kind in ("from", "to") and neg:
            return "unclear"
        if kind == "before" and not neg and week == n:
            return "unclear"            # "until week 3": with or without week 3
        if kind == "on" and neg and week < n:
            return None                 # "no pilots from week 5" says nothing about week 2
        shut = {"from": week < n, "to": week > n, "before": week < n if neg else week > n, "past": week > n if neg else week <= n, "on": week >= n if neg else week < n}[kind]
        return "shut" if shut else known
    if weeks and week not in weeks and not shuts and not re.search(r"\b(?:only|must|just)\b", rest, re.I):
        return "unclear" if re.search(r"\b(?:start|begin|onboard|launch|new pilot|slot|capacity|earliest|free)", whole, re.I) else None
    only = bool(re.search(r"\b(?:only|must|just)\b", rest, re.I))
    if shuts:
        return "unclear" if only and week not in weeks else "shut" if week in weeks else None
    if only:
        return known if week in weeks else "shut"
    return known if _OPEN.search(rest) else last or "unclear"


def week_state(week: str, said: list[str]) -> tuple[str, str | None]:
    """May a pilot start in this week, by what the owner's side wrote? ("open", None), ("shut", their sentence), or ("unclear", their sentence)
    when code can not place it; then nobody guesses, and they are asked (D115)."""
    n, found = int(week.split("-")[1]), {}
    for s in (s.strip() for t in said for s in re.split(r"(?<=[.!?])\s+|\n", t)):
        if not _ON_STARTS.search(s) or not _TOKEN.search(marked := _weeks_as_tokens(s)):
            continue
        last = None
        for part in _parts(marked):
            v = _verdict_of(part, n, last, marked)
            last = v if v in ("shut", "open") else last
            if v:
                found.setdefault(v, s)
    state = next((v for v in ("shut", "open", "unclear") if v in found), "open")
    return state, None if state == "open" else found[state]


def closed_week(week: str, said: list[str]) -> str | None:
    state, words = week_state(week, said)
    return words if state == "shut" else None
