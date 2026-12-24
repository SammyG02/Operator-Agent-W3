"""Kinds of customers an owner never sells to, read from their own words by code (D100).

"We never sell to supermarkets" names no company, so a list of names cannot hold it. Two questions are answered here, without a model:
which kinds the owner's side excludes, and whether a company is that kind or only mentions it. "Two supermarkets in Lisbon" is one;
"they sell cakes to supermarkets" is not. When it is clear, nothing is sent and the owner is asked. When it is not, the owner reads it
beside the first message. A kind is never guessed: other words for the same thing ("betting" for gambling) are left to the research agent.
"""

from __future__ import annotations

import json
import re
from typing import Any

PREFIX = "excluded-"
_NOT = r"(?:never|do not|don't|does not|doesn't|will not|won't|can ?not|can't|must not|mustn't|should not|shouldn't|not to|no longer|refuse to|avoid|stopped|nor)"
_DEAL = (r"(?:(?:sell(?:ing)?|pitch(?:ing)?|offer(?:ing)?|market(?:ing)?)(?: (?:anything|this|it|our \w+))? to|(?:work(?:ing)?|deal(?:ing)?|do(?:ing)? business|trad(?:e|ing)) with|work(?:ing)? for|"
         r"serv(?:e|ing)|supply(?:ing)?|approach(?:ing)?|contact(?:ing)?|writ(?:e|ing) to|target(?:ing)?|tak(?:e|ing) on|accept(?:ing)?)")
_NEVER = re.compile(rf"\b{_NOT}\b(?: (?:ever|want to|wish to|like to|knowingly|currently|be|please|also|even)){{0,2}} {_DEAL} (.+)", re.I)
_BUT_NOT = re.compile(rf"\b{_DEAL}\b.*?\b(?:but not|not|never|except) (?:to |with |for )?(.+)", re.I)
_BARE = re.compile(r"^(?:and |also |please |strictly |absolutely )?no ((?:[\w'-]+(?:,? (?:or|and|nor) |, | )?){1,6})$", re.I)
_OFF = re.compile(r"^(.+?) (?:are|is) (?:off[- ]limits|excluded|not (?:our |a |my )?(?:customers?|clients?)|out of bounds|a no-go)\b", re.I)
_AGAIN = re.compile(rf"\b(?:may|can|now|again|allowed to|ok to|okay to|fine to|happy to)\b.{{0,25}}?\b{_DEAL} (.+)", re.I)
_NEGATIVE = re.compile(r"\b(?:never|not|no|avoid|except|refuse|exclud\w+|off[- ]limits|stay away|nobody|cannot)\b|n't\b", re.I)
_CUT = re.compile(r"\s*(?:,? (?:because|since|unless|without|before|after|until|even if|as customers|as clients|as they|any ?more|at all|ever|for now|again|right now|at the moment|"
                  r"this (?:year|month|week|quarter)|either|please|under any|whatever|no matter)\b.*| - .*|[:(].*)$", re.I)
_GROUP = r"(?:companies|company|businesses|business|firms?|organi[sz]ations?|teams?|customers?|clients?|people|persons?|anyone|anybody|someone|somebody|everyone|shops|stores|places|industry|industries|sectors?)"
_DOES = re.compile(rf"^(?:any |all |other )?{_GROUP} (?:that|who|which) (?:are|is|sell|sells|make|makes|run|runs|do|does|own|owns|work in|works in|deal in|deals in|trade in|promote|promotes) (?:in |with )?|^{_GROUP} (?:in|from) the (?=\w+ (?:industry|sector|business|trade))", re.I)
_LEADING = re.compile(r"^(?:to|with|for|any|all|other|the|a|an|such as|like|even|also)\s+", re.I)
_TRAILING = re.compile(r"\s+(?:companies|company|businesses|business|firms?|organi[sz]ations?|teams?|customers?|clients?|people|industry|industries|sectors?|trade|world)$", re.I)
# Not a kind of customer: a rule about time, number, method, place or paper.
_OTHER_RULE = re.compile(r"^(?:on|at|in|by|over|under|outside|inside|within|via|through|from|if|when|who|that|which|with|more|less|fewer|twice|once|only|before|after|it|this|them|us|him|her)\b|\d|"
                         r"\b(?:my|our|his|their|your|more than|less than|fewer than|at least|two|three|four|five|six|seven|eight|nine|ten|twice|once|same|weekends?|sundays?|saturdays?|nights?|"
                         r"invoices?|cash|che(?:que|ck)s?|payments?|contracts?|credit|discounts?|prices?|refunds?|exceptions?|calls?|e-?mails?|messages?|attachments?|links?|follow-ups?|emojis?|jargon|spam|"
                         r"promises?|guarantees?|templates?|spreadsheets?|paper|hurry|rush|problem|worries|hype|excuses?|surprises?|reminders?|commission|fees?|holidays?|trials?|pilots?)\b", re.I)
_SIZE = {"large", "big", "small", "tiny", "huge", "private", "public", "state", "local", "foreign", "international"}
_LINK = {"that", "who", "which", "with", "are", "is", "part", "of", "a", "an", "the", "in", "to", "and", "have", "has", "own", "run", "by"}


def _norm(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"').replace("\u2013", "-").replace("\u2014", " - ")


def _stem(w: str) -> str:
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if re.search(r"(?:ch|sh|x|ss|z)es$", w):
        return w[:-2]
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w


def _stems(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[^\W_]+", text)]


def clean(raw: str) -> str | None:
    """"any gambling companies" -> "gambling"; None when it is no kind of customer (a name, a time, a number, a way of working)."""
    k, old = re.sub(r"[\"*_`]", "", raw).strip(" .,;!"), None
    while k != old:
        old = k
        k = _LEADING.sub("", _DOES.sub("", k)).strip(" .,;!")
        if not re.search(r"\b(?:that|who|which)\b", k):
            k = _TRAILING.sub("", k)
    if not k or re.fullmatch(_GROUP, k, re.I) or re.match(rf"{_GROUP}\b", k, re.I) or _OTHER_RULE.search(k) or len(k) < 3 or len(k.split()) > 8:
        return None
    return None if re.match(r"[A-Z][a-z]", k.split()[-1]) else k       # "Grimsby Mills" is a company: other code leaves it alone


def _split(tail: str) -> list[str]:
    parts = re.split(r",\s*(?:and |or |nor )?|\s+(?:or|nor|and)\s+", _CUT.sub("", tail))
    return [k for p in parts if (k := clean(p))]


def said(text: str) -> list[tuple[str, str]]:
    """The kinds the owner's side excludes, each with its sentence, in order. A later "we may sell to schools again" takes one out."""
    found: dict[str, tuple[str, str]] = {}
    for s in re.split(r"(?<=[.!?;])\s+|\n+", _norm(text)):
        s = re.sub(r"^[\s\-*#>\d.)]+", "", s).strip()
        if not s or s.endswith("?"):
            continue
        body = s.rstrip(" .!;")
        m = _NEVER.search(body) or _BARE.search(body) or _OFF.search(body) or _BUT_NOT.search(body)
        if m:
            tail = m.group(1)
            if m.re is _OFF:    # the capital of a sentence is not the capital of a name
                tail = tail[:1].lower() + tail[1:] if " " in tail or tail.endswith("s") else tail
            for k in _split(tail):
                found.setdefault(" ".join(_stems(k)), (k, s))
        elif (m := _AGAIN.search(body)) and not _NEGATIVE.search(body):
            for k in _split(m.group(1)):
                found.pop(" ".join(_stems(k)), None)
    return list(found.values())


def same(sign: str, kind: str) -> bool:
    """A sign that only repeats an excluded kind. As a sign against it would also count for a company that merely mentions the kind (D102)."""
    return set(_stems(kind)) <= set(_stems(sign)) and len(_stems(sign)) <= len(_stems(kind)) + 3


def breakers(texts: list[str], proposed: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Entries for a product's dealbreakers. `proposed`: the model's reading, kept only when the kind stands in a "never" sentence of theirs."""
    whole = "\n".join(texts)
    found = said(whole)
    flat = re.sub(r"\s+", " ", _norm(whole)).lower()
    for p in proposed:
        k, quote = clean(str(p.get("kind", ""))), re.sub(r"\s+", " ", _norm(str(p.get("quote", "")))).strip()
        if k and quote.lower().rstrip(".") in flat and _NEGATIVE.search(quote) and set(_stems(k)) <= set(_stems(quote)) and \
                not any(set(_stems(k)) <= set(_stems(f)) or set(_stems(f)) <= set(_stems(k)) for f, _ in found) and not _taken_back(k, whole):
            found.append((k, quote))
    out = {}
    for k, quote in found:
        i = PREFIX + re.sub(r"[^a-z0-9]+", "-", k.lower()).strip("-")[:40].strip("-")
        out.setdefault(i, {"id": i, "kind": k, "question": f"Are they {k}? The owner's side says: \"{quote[:200]}\""})
    return list(out.values())


def _taken_back(kind: str, text: str) -> bool:
    return any(set(_stems(kind)) & set(_stems(m.group(1))) for s in re.split(r"(?<=[.!?;])\s+|\n+", _norm(text))
               if (m := _AGAIN.search(s)) and not _NEGATIVE.search(s))


# ---- is this company one of them? ---------------------------------------------------------------------------------
_ARE = {"is", "are", "am", "re", "be", "run", "operate", "own", "manage", "sell", "make", "produce", "import", "distribute", "offer", "grow", "as", "call", "it"}
_WHO = {"we", "they", "i", "it", "who", "she", "he", "that", "which"}
_BETWEEN = {"to", "for", "with", "by", "from", "in", "at", "near", "next", "beside", "behind", "about", "against", "between", "opposite", "of", "on", "like", "than", "used", "former",
            "customer", "client", "user", "buyer", "audience", "partner", "supplier", "market", "former", "old", "every", "other", "some", "many", "visit", "help", "support", "serve"}
_PART_OF = re.compile(r"\b(?:chain|group|network|office|branch|headquarters|association|federation|operator|owner|part|string|family)s? of(?: (?:a|an|the|\d+|two|three|four|five|six|\w+ty|small|large|local|private|independent|national))*$", re.I)
_AFTER = {"in", "for", "with", "and", "or", "that", "which", "who", "based", "open", "serving", "near", "since", "of", "on", "at", "from", "by", "outside", "inside", "selling", "founded", "run", "owned", "to",
          "company", "companie", "business", "firm", "site", "website", "operator", "group", "chain", "brand", "shop", "store", "platform", "app", "house", "agency", "provider", "service", "industry",
          "sector", "retailer", "office", "network", "club", "as", "too", "also", "ourselve", "myself", "now", "here", "today", "organisation", "organization", "association", "maker", "producer", "manufacturer", "seller", "online", "retail", "startup"}
_IN_PASSING = re.compile(r"\b(?:used to|no longer|if|unless|whether|might|maybe|perhaps|formerly|previously|last (?:year|month|week)|would|could)\b", re.I)
_FIELD = re.compile(r"industry|sector|type|category|segment|vertical|kind|tags?$|line_of_business", re.I)
_NAME = re.compile(r"^(?:name|company|company_name|title|brand)$", re.I)
_SKIP = re.compile(r"contact|people|person|e-?mail|phone|url|website|domain|address|timezone|stage|status|(?:^|_)id$|source|owner|created|updated|size|headcount", re.I)


def _pieces(source: str) -> list[tuple[str, str]]:
    """The source as (what sort of text, text): "is" for a field that says what they are, "name", or "text"."""
    out: list[tuple[str, str]] = []

    def walk(key: str, v: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if not _SKIP.search(str(k)):
                    walk(str(k), x)
        elif isinstance(v, list):
            for x in v:
                walk(key, x)
        elif isinstance(v, str) and v.strip():
            out.extend([("is", p) for p in re.split(r"\s*[/,&|;]\s*|\s+and\s+", v)] if _FIELD.search(key) else [("name" if _NAME.search(key) else "text", v)])

    plain = []
    for line in source.splitlines():
        try:
            data = json.loads(line) if line.strip()[:1] in "{[" and line.strip() else None
        except ValueError:
            data = None
        if data is None:
            plain.append(line)
        else:
            walk("", data)
    return [("text", "\n".join(plain)), *out]


def _one(sentence: str, words: list[str], letter: bool) -> str | None:
    """"yes" when this sentence says that they are it, "maybe" when it only mentions it."""
    toks = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[^\W_]+", sentence)]
    stems, best = [_stem(t[0]) for t in toks], None
    for i in range(len(toks) - len(words) + 1):
        if stems[i:i + len(words)] != words:
            continue
        before, end = sentence[:toks[i][1]], toks[i + len(words) - 1][2]
        clause = re.split(r"[,:;(]\s*|\s-\s", before)[-1] if not letter else before
        pre = _stems(clause.lower())
        if re.search(r"\b(?:not|no|never|isn't|aren't|nor)\b|n't\b", clause, re.I):
            continue        # "we are not a supermarket"
        after = re.match(r"\s+([^\W_]+)", sentence[end:])
        good_after = after is None and not sentence[end:].startswith(("'s ", "-")) or after is not None and _stem(after.group(1)) in _AFTER
        verbs = [w for w in pre if w in _ARE]
        subject = next((k for k, w in enumerate(pre) if w in _WHO), None)
        start = pre[-1 - next((k for k, w in enumerate(reversed(pre)) if w in _ARE), len(pre) - 1 if pre else 0):] if verbs else pre
        said_so = bool(re.search(r"\b(?:we|i)(?:'re|'m| are| am| run| own| operate| manage)\b", clause, re.I)) if letter else (
            bool(verbs) or subject is None and not re.match(r"\s*[^\W_]+(?:[^s\W_]s|ing)\s", re.sub(r"^\s*(?:leading|growing)\s", " ", clause + " "), re.I))
        of = _PART_OF.search(clause.rstrip() + "")
        clear = said_so and (of or not _BETWEEN & set(start)) and len(start) <= 7 and good_after and not _IN_PASSING.search(sentence) and "?" not in sentence
        if clear and not ({"customer", "client", "user", "buyer", "audience"} & set(pre)):
            return "yes"
        best = "maybe"
    return best


def reads(source: str, kind: str, *, letter: bool = False) -> tuple[str, str] | None:
    """("yes", their words) when they are this kind of customer, ("maybe", their words) when they only mention it, else None.
    `letter`: what they wrote to us, where only "we are …" counts."""
    head, *rest = re.split(r"\s+(?:that|who|which|with)\s+", kind, maxsplit=1)
    words, more = _stems(head), [w for w in _stems(" ".join(rest)) if w not in _LINK]
    while len(words) > 1 and words[0] in _SIZE:
        more.append(words.pop(0))
    if not words:
        return None
    lines = "\n".join(x for x in source.splitlines() if not x.lstrip().startswith(">"))
    whole, maybe = set(_stems(lines)), None
    for sort, text in ([("text", lines)] if letter else _pieces(lines)):
        for s in re.split(r"(?<=[.!?;])\s+|\n+", _norm(text)):
            if (r := _one(s, words, letter)) is None:
                continue
            quote = re.sub(r"\s+", " ", s).strip()[:200]
            if r == "yes" and sort != "name" and set(more) <= whole:
                return "yes", quote
            maybe = maybe or ("maybe", quote)
    return maybe
