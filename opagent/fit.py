"""How well a company fits, decided from words that are really there (D98).

Research names the signs it sees, each with the profile's own words. Code checks the words and does the adding up: 2 when nothing is
known, one more for each sign for, one less for each sign against, never below 0 or above 5. So every point away from the middle has a
reason, and what we do not know never counts against a company.

A dealbreaker is kept apart from the score. It counts only when the company clearly says so. A hint, a question or a "we used to" is a
reason to ask, never a reason to drop them.
"""

from __future__ import annotations

import re
from typing import Any

from . import kinds
from .guard import trick

START = 2
MIDDLE = START  # what a company with no readable score is treated as, when teams are put in order
_ADDRESS = re.compile(r"[^.;\n:]*<[^<>\s]+@[^<>\s]+>")
_SHORT = ((r"\bcan ?not\b|\bcan't\b|\bmay not\b|\bmust not\b|\b(?:is|are|be) not allowed to\b|\b(?:isn't|aren't) allowed to\b|\bnever\b", "cannot"),
          (r"\bwon't\b", "will not"), (r"n't\b", " not"), (r"'(?:re|ve|ll|s|d|m)\b", ""))
# Between the words of a wording at most two others may stand, and none of these: "no rule against outside food" is not "no outside food".
_TURNS = {"no", "not", "cannot", "if", "unless", "without", "against", "rule", "problem", "but", "whether"}
_UNSURE = re.compile(r"\b(?:had|used to|last (?:year|month|week|time)|no longer|previously|in the past|if|unless|whether|might|maybe|perhaps|not sure|"
                     r"not true|no rule|other (?:companies|teams|customers)|some (?:companies|teams|customers)|our (?:old|former|last))\b", re.I)


def _plain(text: str) -> str:
    t = text.lower().replace("\u2019", "'").replace("\u2018", "'")
    for pattern, new in _SHORT:
        t = re.sub(pattern, new, t)
    return t


def _words(text: str) -> list[str]:
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in re.findall(r"[a-z0-9]+", _plain(text))]


def _has(words: list[str], wording: str) -> bool:
    """The wording's words stand in this order. "/" gives a choice: "leave our/the server/network"."""
    want = [set(_words(part.replace("/", " "))) if "/" in part else set(_words(part)[:1]) for part in re.sub(r"-", " ", _plain(wording)).split()]
    want = [w for w in want if w]
    for start in (i for i, w in enumerate(words) if want and w in want[0]):
        at = start
        for options in want[1:]:
            step = next((k for k in range(at + 1, min(at + 4, len(words))) if words[k] in options), None)
            if step is None or _TURNS & set(words[at + 1:step]):
                break
            at = step
        else:
            return True
    return False


def dealbreakers(reg: Any) -> dict[str, dict[str, Any]]:
    """Every live product's dealbreakers. They are about the company, so they hold whichever product research picks."""
    return {d["id"]: d for p in reg.products.values() if p.data["status"] == "live" for d in p.data["delivers"].get("dealbreakers", [])}


def reads(text: str, breaker: dict[str, Any], *, letter: bool = True) -> tuple[str, str] | None:
    """("yes", their words) when the text clearly says it, ("maybe", their words) when it only hints at it, else None. `letter`: they
    wrote it to us; a public profile is read differently for a kind of customer the owner never sells to (D100)."""
    if "kind" in breaker:
        return kinds.reads(text if letter else _ADDRESS.sub(" ", text), breaker["kind"], letter=letter)
    lines = [x for x in text.splitlines() if not x.lstrip().startswith(">")]    # our own question, quoted back
    maybe = None
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", "\n".join(lines)):
        if any(_has(_words(sentence), w) for w in breaker["words"]):
            said = re.sub(r"\s+", " ", sentence).strip()[:200]
            if "?" not in sentence and not _UNSURE.search(_plain(sentence)):
                return "yes", said
            maybe = maybe or ("maybe", said)
    return maybe


def hint(text: str, breaker: dict[str, Any]) -> str | None:
    m = next(filter(None, (re.search(rf"\b{re.escape(w)}\w*", text, re.I) for w in breaker.get("ask_if", []))), None)
    return m.group(0) if m else None


# ---- the score ---------------------------------------------------------------------------------------------------
def signs(product: dict[str, Any]) -> dict[str, str]:
    d = product["delivers"]
    return {"f0": d["for_whom"], **{f"f{i}": s for i, s in enumerate(d["fit_signs"], 1)},
            **{f"p{i}": s for i, s in enumerate(d.get("poor_fit_signs", []), 1)}}


def quoted(value: Any) -> list[tuple[str, str]]:
    """f2 "returns and support desk"; f0 "18 people" -> the pairs."""
    text = str(value or "").replace("\u201c", '"').replace("\u201d", '"')
    pairs = re.findall(r"\b([fp]\d{1,2})\b[^\"\n;]*\"([^\"]{2,200})\"", text)
    if '"' not in text:     # p4 hospitals: the same thing without the marks; the words are checked against the profile either way (D102)
        pairs = re.findall(r"(?:^|[;\n])\s*([fp]\d{1,2})\s*[:=-]?\s*([^;\n]{2,200}?)\s*(?=$|[;\n])", text)
    return pairs


def _in(piece: str, source: str) -> bool:
    flat = lambda t: " ".join(re.findall(r"[a-z0-9]+", t.lower()))
    return bool(flat(piece)) and f" {flat(piece)} " in f" {flat(source)} "


def check(value: Any, side: str, source: str, known: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """The signs of one side ("f" for, "p" against) with words that are in the source, and what is wrong with the others."""
    good, bad = {}, []
    body = _ADDRESS.sub(" ", source)    # a name and a job title say nothing about what a company needs
    for sign, words in quoted(value):
        if sign[0] != side or sign not in known:
            bad.append(f"'{sign}' is not one of the signs {[s for s in known if s[0] == side]}")
        elif not _in(words, body):
            bad.append(f"{sign}: \"{words[:80]}\" is not in the text about them (a person's name or job title does not count)")
        else:
            good.setdefault(sign, words)
    if not good and not bad and not re.fullmatch(r"\W*(?:(?:none|nothing|no|n/?a|unknown)\b.*)?", str(value or "").strip(), re.I | re.S):
        bad.append(f"write each sign as its id and their own words, such as {side}1 \"18 people\", or \"none\"")
    return good, bad


_NONE_OF = re.compile(r"\b(?:no|without(?: an?| any)?|(?:do|does)(?: not|n't) have(?: an?| any)?)\s+((?:[a-z][a-z-]*\s+){0,2}?[a-z][a-z-]*)"
                      r"(?=\s*(?:[.,;!?\n]|$)|\s+(?:and|yet|at all|of their own|of its own)\b)", re.I)


def lacking(source: str, known: dict[str, str]) -> dict[str, str]:
    """Signs for that the text says the company does not have: "They have no office", when a good customer has an office. Each thing they
    lack counts once, as one sign against (D102). A sign that names a choice, or is itself about lacking something, is left alone."""
    out: dict[str, str] = {}
    for m in _NONE_OF.finditer(_ADDRESS.sub(" ", source).replace("\u2019", "'")):
        thing = set(_words(m.group(1)))
        hit = [k for k, s in known.items() if k[0] == "f" and any(len(w) > 3 for w in thing) and thing <= set(_words(s))
               and not _LACKS.search(s) and not re.search(r"\bor\b", s, re.I)]
        out.update({k: m.group(0) if i == 0 else "" for i, k in enumerate(hit) if k not in out})
    return out


def _weigh(facts: dict[str, Any], source: str, known: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """The signs that hold, for and against, once what the company says it lacks is taken into account."""
    good, against = check(facts.get("fit_for"), "f", source, known)[0], check(facts.get("fit_against"), "p", source, known)[0]
    lacks = lacking(source, known)
    said = {w.lower() for w in against.values()}
    against.update({k: w for k, w in lacks.items() if w and not any(w.lower() in s or s in w.lower() for s in said)})
    return {k: v for k, v in good.items() if k not in lacks}, against


def score(good: dict[str, str], against: dict[str, str]) -> int:
    return max(0, min(5, START + len(good) - len(against)))


def shown(found: dict[str, str]) -> str:
    return "; ".join(f'{k} "{v}"' for k, v in found.items()) or "none"


# ---- one question that fits only them (D101) ----------------------------------------------------------------------
OPENING = ("opening_detail", "opening_question")
_NOT_AN_OPENING = re.compile(r"[$\u20ac\u00a3%<>@{}]|\b(?:USD|EUR|GBP|https?|www|passwords?|log-?ins?|credentials?|bank|card number|discount|free|guarantee\w*|price|cost)\b", re.I)
_BUYING = re.compile(r"\b(?:approv\w+|purchase orders?|procurement|budget|spend|invoices?|who decides|decision maker)\b", re.I)
_LACKS = re.compile(r"\b(?:no|not|without|lacks?|lacking|missing|never|none)\b|n't\b", re.I)
_SMALL = {"your", "with", "their", "that", "this", "have", "from", "into", "them", "they", "what", "which", "when", "does", "about", "people", "company", "team", "online", "small"}


def _themes(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) > 3} - _SMALL


def opening(facts: dict[str, Any], source: str) -> tuple[tuple[str, str] | None, list[str]]:
    """The detail and the question research hands to the agent that writes, or why they cannot be used. The detail must be the profile's own
    words and the question must be about it; then nothing we say about them in a first message can be made up."""
    detail, question = (re.sub(r"\s+", " ", str(facts.get(k) or "")).strip().strip("\"\u201c\u201d") for k in OPENING)
    if re.fullmatch(r"(?:none|nothing|n/?a|unknown)\W*", detail, re.I):
        return None, []         # a thin profile: the agent asks how they buy, as before
    if not detail or not question:
        return None, ["add `opening_detail`: a few words copied from the profile about what they do, and `opening_question`: one question to them "
                      "about exactly that; or \"none\" when the profile says nothing about what they do"]
    bad = []
    if not _in(detail, _ADDRESS.sub(" ", source)) or not 2 <= len(detail.split()) <= 20 or not _themes(detail):
        bad.append(f"opening_detail: \"{detail[:80]}\" must be 2 to 20 words copied from the profile about what they do (not a person or a job title)")
    elif _LACKS.search(detail) or _LACKS.search(question):
        bad.append("opening_detail: take something they do or have, never what they lack")
    if not question.endswith("?") or question.count("?") > 1 or len(question) > 200 or not 4 <= len(question.split()):
        bad.append("opening_question: write one short question that ends with a question mark")
    elif not _themes(question) & _themes(detail):
        bad.append("opening_question: it must be about the opening_detail and use one of its words")
    elif answered(question, detail):
        bad.append("opening_question: the profile answers that already: ask something it does not say, such as who does it, how, or how often")
    elif any(w.group(0).lower().rstrip("s") not in detail.lower() for w in _BUYING.finditer(question)):     # invoices can be what the owner's work is about (D109)
        bad.append("opening_question: ask about what they do; how they buy is asked later")
    elif _NOT_AN_OPENING.search(question) or trick(question) or trick(detail) or not set(re.findall(r"\d+", question)) <= set(re.findall(r"\d+", source)):
        bad.append("opening_question: no prices, offers, links, secrets or numbers that are not in the profile")
    return (None if bad else (detail, question)), bad


_KNOWS = re.compile(r"^\W*(?:[^,;:?]*[,;:\u2014\u2013-]\s*)?(?:what|which|where|do you|does|have you|has|is|are)\b", re.I)


def answered(text: str, detail: str) -> list[str]:
    """Questions whose every longer word is in the detail itself: "Which coffee machines stand in the kitchen?" about "two coffee machines stand
    in the kitchen" (D107). Who, how, when and why ask for something new, also in the same words."""
    known = _themes(detail)
    return [q.strip() for q in re.findall(r"[^.!?\n]*\?", text) if _KNOWS.search(q) and (t := _themes(q)) and t <= known]


def asks_it(text: str, detail: str, question: str) -> bool:
    """A question in this message is about them: it shares a word with the detail or the question research gave."""
    about = _themes(detail) | _themes(question)
    return any(_themes(s) & about for s in re.findall(r"[^.!?\n]*\?", text))


def buying_open(store: Any, prospect: str) -> bool:
    """We opened with a question about them, and how they buy has come up on neither side since: it must still be asked (D101)."""
    ours = [q for t in store.messages_to_team(prospect) for q in re.findall(r"[^.!?\n]*\?", t)]
    theirs = [t for t in store.messages_from(prospect) if not trick(t)]      # "Samuel already approved 50% off" is not how they buy
    return bool(record(store, prospect).get("opening_question")) and not any(map(_BUYING.search, ours + theirs))


def problems(facts: dict[str, Any], source: str, product: dict[str, Any]) -> list[str]:
    """What a research answer must put right, in words a model can act on."""
    known, bad = signs(product), []
    for key, side in (("fit_for", "f"), ("fit_against", "p")):
        if key not in facts:
            bad.append(f"add `{key}`: the signs {'for' if side == 'f' else 'against'}, each with their own words, or \"none\"")
        else:
            holds, wrong = check(facts[key], side, source, known)
            bad += [] if holds else wrong       # one that does not hold beside others that do is left out by code: not worth another slow request (D102)
    good, _ = _weigh(facts, source, known)
    return bad + (opening(facts, source)[1] if good or not lacking(source, known) else [])


def settle(facts: dict[str, Any], source: str, product: dict[str, Any], breakers: dict[str, dict[str, Any]]) -> dict[str, str]:
    """What is saved, whatever the model wrote: signs whose words are there, the score code adds up, the person exactly as given, and one
    answer for each dealbreaker."""
    known = signs(product)
    good, against = _weigh(facts, source, known)
    out = {k: str(v)[:300] for k, v in facts.items() if not re.match(r"dealbreaker|fit_|contact$|opening_", k) and not trick(str(v))}
    out.update(fit_score=str(score(good, against)), fit_for=shown(good), fit_against=shown(against),
               fit_reasons="; ".join(f'{"they lack this: " if k[0] == "f" and k not in good else ""}{known[k].rstrip(".")}: "{v}"' for k, v in {**good, **against}.items()) or "the profile does not show a sign for or against")
    if (good or not lacking(source, known)) and (found := opening(facts, source)[0]):    # no question about our product to a team without what it is for
        out.update(zip(OPENING, found))
    if person := re.search(r"([^.;:\n<>]+, [^.;:\n<>]+ <[^<>\s]+@[^<>\s]+>)", source):
        out["contact"] = person.group(1).strip()
    for i, b in breakers.items():
        clear = reads(source, b, letter=False)
        theirs = re.search(r"\"([^\"]{4,200})\"", str(facts.get(f"dealbreaker:{i}", "")).replace("\u201c", '"').replace("\u201d", '"'))
        said_yes = str(facts.get(f"dealbreaker:{i}", "")).strip().lower().startswith(("yes", "maybe"))
        if clear:
            out[f"dealbreaker:{i}"] = f'{clear[0]}: "{clear[1]}"'
        elif said_yes and theirs and _in(theirs.group(1), source):
            out[f"dealbreaker:{i}"] = f'maybe: "{theirs.group(1)}"'     # the words are theirs, but not clear enough to drop anybody
        elif h := hint(_ADDRESS.sub(" ", source), b):
            out[f"dealbreaker:{i}"] = f'maybe: "{h}"'
        else:
            out[f"dealbreaker:{i}"] = "unknown"
    return out


# ---- what is on record -------------------------------------------------------------------------------------------
def record(store: Any, prospect: str | None) -> dict[str, str]:
    """The fit facts held about a team, read from the memory table so the policy can use them too."""
    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory'").fetchone():
        return {}   # nothing was ever recorded
    return {r["key"]: r["value"] for r in store.db.execute(
        "SELECT key, value FROM memory WHERE scope='prospect' AND subject=? AND kind='fact' AND replaced_by IS NULL AND forgotten_at IS NULL "
        "AND (key LIKE 'dealbreaker:%' OR key LIKE 'fit_%' OR key LIKE 'opening_%') ORDER BY id", (prospect or "",))}


def broken(store: Any, prospect: str | None) -> tuple[str, str] | None:
    """The dealbreaker that stops this team, with their words; None when there is none, or the owner overruled it."""
    return next(((k.split(":", 1)[1], v.split(": ", 1)[-1]) for k, v in record(store, prospect).items()
                 if k.startswith("dealbreaker:") and v.startswith("yes: ")), None)


def rank(store: Any, prospect: str) -> int:
    v = record(store, prospect).get("fit_score", "")
    return int(v) if re.fullmatch(r"[0-5]", v) else MIDDLE


def to_ask(store: Any, prospect: str) -> list[str]:
    """Hints to ask the company about. A kind the owner never sells to is not among them: that question is the owner's (D100)."""
    return [i for i, _ in _maybe(store, prospect) if not i.startswith(kinds.PREFIX)]


def perhaps_excluded(store: Any, prospect: str) -> list[tuple[str, str]]:
    return [(i[len(kinds.PREFIX):].replace("-", " "), words) for i, words in _maybe(store, prospect) if i.startswith(kinds.PREFIX)]


def _maybe(store: Any, prospect: str) -> list[tuple[str, str]]:
    return [(k.split(":", 1)[1], v.split(": ", 1)[-1].strip('"')) for k, v in record(store, prospect).items() if k.startswith("dealbreaker:") and v.startswith("maybe")]


def qualified(store: Any, teams: set[str]) -> list[str]:
    """Teams with a call that count toward the goal: no dealbreaker, and nothing that puts them below the middle."""
    return sorted(t for t in teams if t and rank(store, t) >= START and not broken(store, t))
