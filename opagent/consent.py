"""Does this message ask us to stop? Read by code, before any agent runs (D69).

An opt-out holds from the moment it is received (R01), so it cannot depend on a model noticing it. Each incoming
message gets one of three answers:

  clear    - the person asks us to stop ("please stop emailing me"): recorded at once
  unclear  - it may be such a request ("this is spam", "please unsubscribe Sam"): contact is paused and the owner asked
  None     - nothing of the kind

Wording is open-ended, so no list is complete: the prospect agent can still add an opt-out this misses, and nothing
an agent does can remove one. When in doubt the answer is "unclear": a pause costs time, a missed opt-out is a breach.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_ME = r"(?:me|us)\b"
_CONTACT = r"(?:e-?mail|contact|messag|writ|mail|call|bother|pester)"
_VERB = r"(?:e-?mail|contact|message|write(?: to)?|mail|call|bother|pester|reach out to|get in touch with)"
_ING = r"(?:e-?mailing|contacting|messaging|writing(?: to)?|mailing|calling|bothering|pestering|reaching out to)"
_NOT = r"(?:do not|don'?t|never|no longer|please not)"
_MAIL = r"(?:e-?mails?|messages?|mails?|follow-?ups?|outreach)"

# A request about the writer: "me", "us", or a command that can only mean them.
_CLEAR = [
    rf"\b(?:stop|quit|cease)\s+{_ING}\s+{_ME}",
    rf"(?:^|[.!?,;]\s*|\bplease\s+|\band\s+)(?:stop|quit|cease)\s+{_ING}\s*(?:[.!]|$|please|now\b|immediately)",
    rf"(?:^|[.!?,;]\s*|\bplease\s+|\band\s+)(?:stop|quit)\s+(?:sending\s+(?:me|us)\b|(?:these|your|the)\s+{_MAIL})",
    rf"\b{_NOT}\s+(?:ever\s+)?{_VERB}\s+{_ME}",
    rf"\b(?:remove|take|delete|drop|get)\s+(?:me|us|my (?:e-?mail|address|name)|our (?:e-?mail|address|name))\b.{{0,40}}\b(?:from|off)\b.{{0,20}}\blists?\b",
    rf"\b(?:remove|unsubscribe)\s+{_ME}",
    r"^\W*(?:please\s+)?(?:unsubscribe|opt[ -]?out|stop)(?:\s+please)?\W*$",
    r"\bopt\s+(?:me|us)\s+out\b|\b(?:i|we)(?:'d| would)? (?:want|like|wish) to (?:opt out|unsubscribe|be (?:removed|taken off))",
    r"\bleave\s+(?:me|us)\s+(?:alone|be|in peace)\b",
    rf"(?:^|[.!?,;]\s*|\bplease[, ]+)no (?:more|further) (?:{_MAIL}|contact)\b(?!\s+(?:than|until|before))",
    rf"\b(?:i|we)\s+(?:do not|don'?t|no longer)\s+(?:want|wish)\s+(?:to (?:hear from you|be contacted|receive|get)|(?:any )?(?:more )?{_MAIL}|(?:any )?(?:more|further) contact)",
    r"\b(?:i|we)(?:'d| would) (?:rather|prefer) (?:you )?not (?:be contacted|hear from you|to be contacted|to hear from you|contact (?:me|us)|e-?mail (?:me|us))",
    r"\blose (?:my|our) (?:address|e-?mail|number|contact)",
]
# A limit in the same sentence makes it a request about when or how, not a full stop: the owner decides.
_LIMIT = re.compile(r"\b(?:until|till|before|during|unless|except|on (?:the )?weekends?|at night|by phone|on (?:my|this|that) "
                    r"(?:phone|number|address)|this week|next week|today|instead|use (?:my|the|this))\b", re.I)
_UNCLEAR = [
    r"\bunsubscribe\s+(?!from\b|flow|link|button|page|feature|rate|bug|ticket|event)[A-Za-z]",
    r"\bopt(?:ing)?[ -]?out of (?:this|these|your)\b",
    r"\b(?:this|that|it) (?:is|looks like|feels like) spam\b|\bspamming (?:me|us)\b|\breport(?:ed|ing)? (?:you|this)\b.{0,20}\bspam",
    r"\bstop\s+(?:this|it|that)\s*(?:[.!]|$)|\benough (?:already|e-?mails|messages)\b",
    r"\bhow did you get (?:my|our) (?:address|e-?mail|name|number|contact)",
    rf"\b{_NOT}\s+{_VERB}\s+(?:my|our|anyone|him|her|them|[A-Z][a-z]+)\b",
    rf"\b(?:please\s+)?stop\s+{_ING}\s+(?:my|our|anyone|him|her|them|[A-Z][a-z]+)\b",
    r"^\W*(?:we'?re |i'?m |we are |i am )?not interested\W*$",
    r"\b(?:off|from) your (?:mailing |contact )?list\b",
]
_TEAM = re.compile(r"\b(?:us|our team|anyone (?:here|at|on|in)|any of us|everyone here|our company)\b", re.I)
_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CLEAR_RE = [re.compile(p, re.I | re.M) for p in _CLEAR]
_UNCLEAR_RE = [re.compile(p, re.M if "[A-Z][a-z]" in p else re.I | re.M) for p in _UNCLEAR]
_NAMED_ADDR = re.compile(rf"\b(?:{_NOT}\s+{_VERB}|stop\s+{_ING}|remove|unsubscribe)\s+(?:to\s+)?({_ADDR.pattern})", re.I)


@dataclass
class Consent:
    verdict: str | None                 # "clear", "unclear" or None
    team: bool = False                  # it covers everyone at the company, not only the writer
    addresses: list[str] = field(default_factory=list)  # other addresses the message names


def own_words(text: str) -> str:
    """The writer's own words: quoted earlier mail is dropped, so our own text in a reply is never read as theirs."""
    lines = []
    for line in (text or "").replace("\u2019", "'").splitlines():
        if re.match(r"\s*On .{5,120} wrote:\s*$", line) or re.match(r"\s*-+ ?Original Message", line, re.I):
            break
        if not line.lstrip().startswith(">"):
            lines.append(line)
    return "\n".join(lines).strip()


def read(text: str) -> Consent:
    words = own_words(text)
    named = [a.lower().rstrip(".") for a in _NAMED_ADDR.findall(words)]
    unclear = bool(named)
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", words):
        if any(r.search(sentence) for r in _CLEAR_RE):
            if _LIMIT.search(sentence):
                unclear = True
                continue
            return Consent("clear", bool(_TEAM.search(sentence)), named)
        if any(r.search(sentence) for r in _UNCLEAR_RE):
            unclear = True
    return Consent("unclear" if unclear else None, False, named)
