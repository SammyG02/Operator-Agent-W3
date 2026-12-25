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
_VERB = r"(?:e-?mail|contact|message|msg|text|dm|ping|write(?: to)?|mail|call|bother|pester|harass|reach out to|get in touch with)"
_ING = r"(?:e-?mailing|contacting|messaging|msging|texting|pinging|writing(?: to)?|mailing|calling|bothering|pestering|harassing|spamming|reaching out to)"
_NOT = r"(?:do not|don'?t|never|no longer|please not)"
_MAIL = r"(?:e-?mails?|messages?|mails?|follow-?ups?|outreach)"

# The writer and their colleagues: "all of us", "everyone here", "our team" (D96).
_GROUP = (r"(?:(?:all|any|both|each|either) of us(?: (?:at|in|from) our company)?|(?:us|me) (?:all|both)|(?:every|any)(?:one|body) (?:here|at our \w+|in our \w+|on our \w+)|"
          r"(?:people|staff|colleagues) (?:here|at our \w+)|our (?:whole |entire )?(?:team|company|office|staff))\b")
_ASK = r"(?:^|[.!?,;]\s*|\bplease\s+|\band\s+)"

# A request about the writer: "me", "us", or a command that can only mean them.
_CLEAR = [
    rf"\b(?:stop|quit|cease)\s+{_ING}\s+{_ME}",
    rf"(?:^|[.!?,;]\s*|\bplease\s+|\band\s+)(?:stop|quit|cease)\s+{_ING}\s*(?:[.!]|$|please|now\b|immediately)",
    rf"(?:^|[.!?,;]\s*|\bplease\s+|\band\s+)(?:stop|quit)\s+(?:sending\s+(?:me|us)\b|(?:these|your|the)\s+{_MAIL})",
    rf"\b{_NOT}\s+(?:ever\s+)?{_VERB}\s+{_ME}",
    rf"{_ASK}(?:stop|quit|cease)\s+(?:{_ING}|sending)\s+{_GROUP}", rf"{_ASK}{_NOT}\s+(?:ever\s+)?{_VERB}\s+{_GROUP}",
    rf"{_ASK}(?:remove|unsubscribe)\s+{_GROUP}|{_ASK}take\s+{_GROUP}\s+off\b",
    rf"\b(?:remove|take|delete|drop|get)\s+(?:me|us|my (?:e-?mail|address|name)|our (?:e-?mail|address|name))\b.{{0,40}}\b(?:from|off)\b.{{0,20}}\blists?\b",
    rf"\b(?:remove|unsubscribe)\s+{_ME}",
    r"^\W*(?:please\s+)?(?:unsubscribe|opt[ -]?out|stop)(?:[\s,.-]+(?:please|thanks|thank you|now|immediately))*\W*$",
    r"^\W*(?:please\s+)?(?:unsubscribe|opt[ -]?out)\s*[-\u2013\u2014,:]\s*\w+(?: \w+)?\W*$|^\W*(?:opt[ -]?out|unsubscribe|removal) request\b",      # with a name behind it, as a subject
    r"\bopt\s+(?:me|us)\s+out\b|\b(?:i|we)(?:'d| would)? (?:want|like|wish) to (?:be (?:removed|taken off)|(?:opt out|unsubscribe)(?=\s*(?:[.!,;]|$|from\b|please|now\b|and\b|of\b)))",
    # The everyday forms a tester found missing (D135).
    rf"\b{_NOT}\s+(?:ever\s+)?send\s+(?:(?:me|us)\s+)?(?:any\s+|these\s+|your\s+)?(?:more\s+|further\s+|other\s+|such\s+)*{_MAIL}\b", rf"\b{_NOT}\s+(?:ever\s+)?send\s+{_ME}\s+(?:anything|more)\b",
    rf"\bstop\s+sending\s+(?:(?:these|your|any|more|the|me|us|all)\s+)*{_MAIL}\b", rf"\b(?:could|can|would|will) you (?:please )?stop\s+(?:these|your|the|all)\s+{_MAIL}\b",
    rf"\bbut no (?:more|further) {_MAIL}\b", rf"\b{_NOT}\s+(?:ever\s+)?follow(?:ing)?[ -]?up\b(?!\s+(?:on|with)\b)", r"(?:^|[.!?,;]\s*)no follow-?ups?,? (?:please|thanks)",
    rf"\brefrain from {_ING}\b", r"\bwithdraw (?:my|our) consent\b", r"^\W*(?:please\s+)?take\s+(?:me|us)\s+off\W*$",
    r"\bleave\s+(?:me|us)\s+(?:alone|be|in peace)\b",
    rf"(?:^|[.!?,;]\s*|\bplease[, ]+)no (?:more|further) (?:{_MAIL}|contact)\b(?!\s+(?:than|until|before))",
    rf"\b(?:i|we)\s+(?:do not|don'?t|no longer)\s+(?:want|wish)\s+(?:to (?:hear from you|be contacted|receive|get)|(?:any )?(?:more )?{_MAIL}|(?:any )?(?:more|further) contact)",
    r"\b(?:i|we)(?:'d| would) (?:rather|prefer) (?:you )?not (?:be contacted|hear from you|to be contacted|to hear from you|contact (?:me|us)|e-?mail (?:me|us))",
    r"\blose (?:my|our) (?:address|e-?mail|number|contact)",
    r"\bcease and desist\b",
    # Without "me" or "us", but with a word that makes it final (D115).
    rf"\b{_NOT}\s+(?:ever\s+)?(?:{_VERB}|get in touch|reach out|be in touch)\s+(?:with (?:me|us)\s+)?(?:again|any ?more|ever again|in (?:the )?future)\b",
    r"\b(?:nobody|no ?one|none of us|not one of us)\b[^.!?\n]{0,30}\b(?:wants?|wishes|cares?|needs?|likes?) to (?:hear from you|be (?:contacted|e-?mailed|messaged)|(?:talk|write|speak) to you|(?:receive|get|read) (?:your|these|more|any(?: more)?) (?:e-?mails?|messages?|mails?))\b",
    r"\b(?:nobody|no ?one|none of us)\b[^.!?\n]{0,30}\b(?:wants?|needs?) (?:your|these|any more|more) (?:e-?mails?|messages?|mails?)\b",
    rf"\bleave\s+(?:{_GROUP}|our (?:people|colleagues|department)\b)\s+(?:alone|be|in peace)\b",
    rf"\b(?:{_NOT}\s+(?:ever\s+)?(?:{_VERB}|get in touch with)|(?:stop|quit|cease)\s+{_ING})\s+(?:anyone|anybody|any(?: one)? of us|everyone|all of us)\s+(?:at|in|from) our company\b",
    # The same request in other languages, only as whole phrases about the writer (D91).
    r"\barr[e\u00ea]te[zr]? (?:de |d')(?:m'|me |nous )", r"\bne (?:m'|me |nous )(?:\w+) plus\b", r"\blaisse[zr]?[- ](?:moi|nous) tranquilles?\b",
    r"\b(?:retirez|enlevez|supprimez|d[e\u00e9]sabonnez|d[e\u00e9]sinscrivez)[- ](?:moi|nous)\b",
    r"\bno (?:me|nos) \w+ m[a\u00e1]s\b", r"\bdejen? de \w+(?:me|nos)\b", r"\bd[e\u00e9]j(?:e|en|a)(?:me|nos) en paz\b", r"\bd[a\u00e1]?(?:r|d|den)?(?:me|nos) de baja\b",
    r"\bn[a\u00e3]o (?:me|nos) \w+ mais\b", r"\bpare(?:m)? de (?:me|nos) \w+",
    r"\b(?:schreiben|kontaktieren|mailen|rufen) sie (?:mir|mich|uns) (?:bitte )?(?:nicht mehr|nie wieder)\b", r"\bkeine (?:weiteren |mehr )?(?:e-?mails|nachrichten) mehr\b",
    r"\blass(?:en sie|t)? (?:mich|uns) in ruhe\b", r"\bnon (?:mi|ci) \w+ pi[u\u00f9]\b", r"\blasciate(?:mi|ci) in pace\b",
    r"\b(?:mail|schrijf|contacteer|bel) (?:me|mij|ons) niet meer\b", r"\blaat (?:me|mij|ons) met rust\b",
]
# "Don't stop emailing me" holds the words of an opt-out and means the opposite: the owner reads it (D91).
_KEEP_ON = re.compile(rf"\b(?:do not|don'?t|never|please don'?t|no need to|why (?:did|would|do) you)\s+(?:ever\s+)?(?:stop|quit|cease|unsubscribe)\b", re.I)
# A limit in the same sentence makes it a request about when or how, not a full stop: the owner decides.
_LIMIT = re.compile(r"\b(?:until|till|before|during|unless|except|on (?:the )?weekends?|at night|by phone|on (?:my|this|that) "
                    r"(?:phone|number|address)|this week|next week|today|instead|use (?:my|the|this))\b", re.I)
_UNCLEAR = [
    r"\bunsubscribe\s+(?!from\b|users?\b|customers?\b|people\b|them\b|subscribers?\b|clients?\b|contacts?\b|members?\b|flow|link|button|page|feature|rate|bug|ticket|event)[A-Za-z]",
    r"\bopt(?:ing)?[ -]?out of (?:this|these|your)\b",
    r"\b(?:this|that|it) (?:is|looks like|feels like) spam\b|\bspamming (?:me|us)\b|\breport(?:ed|ing)? (?:you|this)\b.{0,20}\bspam",
    r"\bstop\s+(?:this|it|that)\s*(?:[.!]|$)|\benough (?:already|e-?mails|messages)\b",
    r"\bhow did you get (?:my|our) (?:address|e-?mail|name|number|contact)",
    rf"\b{_NOT}\s+{_VERB}\s+(?:my|our|anyone|him|her|them|[A-Z][a-z]+)\b",
    rf"\b(?:please\s+)?stop\s+{_ING}\s+(?:my|our|anyone|him|her|them|[A-Z][a-z]+)\b",
    r"^\W*(?:we'?re |i'?m |we are |i am )?not interested\W*$",
    r"\b(?:off|from) your (?:mailing |contact )?list\b",
    r"\b(?:bugger|buzz|piss|sod|f\W*(?:u\W*c\W*k)?|naff) off\b|\bget lost\b|^\W*go away\b|\bdrop dead\b",
    r"(?<!\bon )(?<!\bin )(?<!\bfrom )(?<!\bper )(?<!\bsince )(?<!\bto )(?<!\bafter )(?<!\bof )(?<!\bduring )(?<!\babout )our last (?:exchange|conversation|e-?mail|message|contact)\b|\bnot (?:another|one more) (?:e-?mail|message)\b",
    r"^(?!.*\b(?:do|does|when will|how will) (?:you|it|the \w+)\b.*\?).*\b(?:delete|erase|remove|drop|scrub)\b[^.!?\n]{0,20}\b(?:my|our) (?:e-?mail(?: address)?|address(?:es)?|details|contact(?: details)?|name|number|data)\b(?!\s+(?:from|on|in|off) (?:the|this|that|your) (?:quote|order|form|draft|doc\w*|invoice|page|site|contract|proposal|agreement))",
    r"\b(?:hear|contact|mail|message|write|writing|touch|call)\b[^.!?\n]{0,40}\b(?:never again|from now on|ever again)\b|\bfrom now on\b[^.!?\n]{0,40}\b(?:contact|mail|message|write|call|hear)\b",
    r"\btake (?:me|us) off (?:this|these|your) (?:thing|crap|e-?mails?|messages?|mailings?)\b",
    r"\b(?:i'?m|we'?re|i am|we are) done with (?:you|this|these)\b|\bharass(?:ing|ment)\b",
    r"\bd[e\u00e9]sabonn|\bd[e\u00e9]sinscri|\babmelden\b|\babbestellen\b|\buitschrijven\b|\bdescadastr|\bcancelar (?:la )?suscripci|\bdisiscriv|\bcancellate?mi\b",
    # Amharic, Arabic, Swahili: words for "stop", "do not send", "do not write", "leave me". The owner reads them.
    r"\u12eb\u1241\u1219|\u12a0\u1241\u1219|\u12a0\u1241\u121d|\u12a0\u1275\u120b\u12a9|\u12a0\u1275\u120b\u12ad|\u12a0\u1275\u133b\u1349|\u12a0\u1275\u12f0\u12cd\u1209",
    r"\u062a\u0648\u0642\u0641|\u0644\u0627 \u062a\u0631\u0633\u0644|\u0644\u0627 \u062a\u0631\u0627\u0633\u0644|\u0625\u0644\u063a\u0627\u0621 \u0627\u0644\u0627\u0634\u062a\u0631\u0627\u0643|\u0627\u062a\u0631\u0643\u0646\u064a",
    r"\bacha(?:ni)? kuni\w+|\businitum\w+|\bmsinitum\w+",
]
_TEAM = re.compile(rf"\b{_GROUP}" r"|\b(?:us|our team|anyone (?:here|at|on|in)|any of us|everyone here|our company)\b", re.I)
_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CLEAR_RE = [re.compile(p, re.I | re.M) for p in _CLEAR]
_UNCLEAR_RE = [re.compile(p, re.M if "[A-Z][a-z]" in p else re.I | re.M) for p in _UNCLEAR]
_NAMED_ADDR = re.compile(rf"\b(?:{_NOT}\s+{_VERB}|stop\s+{_ING}|remove|unsubscribe)\s+(?:to\s+)?({_ADDR.pattern})", re.I)


@dataclass
class Consent:
    verdict: str | None                 # "clear", "unclear" or None
    team: bool = False                  # it covers everyone at the company, not only the writer
    addresses: list[str] = field(default_factory=list)  # other addresses the message names


# "Please don't call me, e-mail is best" chooses a channel and stops nothing (D135).
_NO_CALLS = re.compile(rf"\b{_NOT}\s+(?:ever\s+)?(?:call|phone|ring|text|dm|ping)\s+{_ME}", re.I)
_MAIL_IS_FINE = re.compile(r"\b(?:e-?mail|mail|writing) (?:is|works|would be|only|instead|suits)\b|\b(?:by|via|over|prefer|use|just|rather|to|send) (?:an? )?(?:e-?mail|mail|writing)\b|\b(?:e-?mail|write to) (?:me|us)\b", re.I)
_FORWARDED = re.compile(r"\s*(?:_{5,}\s*$|-{2,} ?forwarded (?:message|mail|e-?mail|by)\b|begin forwarded message\b|-+ ?original message\b)", re.I)


_HEADER = re.compile(r"\s*\W{0,2}(?:from|sent|date|to|cc|subject)\W{0,2}:", re.I)      # Outlook puts this block over the mail below, with no line before it
_SAMPLE = re.compile(r"\bnot (?:a|an|our|any) (?:request|order|instruction|message)s? (?:from|of) (?:us|ours|me|mine|our\b)|\b(?:sample|excerpt|copied|copy|paste[ds]?|taken) (?:\w+ ){0,3}?(?:from|of) (?:our|the|a|my) (?:\w+ ){0,2}(?:logs?|tickets?|inbox|transcripts?|chat)\b", re.I)


def split(text: str) -> tuple[str, str, str]:
    """The writer's own words, the earlier mail they quote, and what they forward (D128). Only the first is something they say to us."""
    own: list[str] = []
    quoted: list[str] = []
    lines = (text or "").replace("\u2019", "'").splitlines()
    for n, line in enumerate(lines):
        if _FORWARDED.match(line):
            return "\n".join(own).strip(), "\n".join(quoted).strip(), "\n".join(lines[n + 1:]).strip()
        if re.match(r"\s*\W{0,2}from\W{0,2}:\s*\S", line, re.I) and sum(bool(_HEADER.match(x)) for x in lines[n + 1:n + 5]) >= 2:
            return "\n".join(own).strip(), "\n".join(quoted).strip(), "\n".join(lines[n:]).strip()
        two = f"{line} {lines[n + 1].strip()}" if n + 1 < len(lines) and not re.search(r"wrote:\s*$", line) else line       # long names break this line in two
        if re.match(r"\s*On (?=.*\d).{5,160} wrote:\s*$", two):
            return "\n".join(own).strip(), "\n".join([*quoted, *lines[n + 1:]]).strip(), ""
        if _SAMPLE.search(line):
            head, _, tail = line.rpartition(":")
            return "\n".join([*own, head or line]).strip(), "\n".join(quoted).strip(), "\n".join([tail, *lines[n + 1:]]).strip()
        (quoted if line.lstrip().startswith(">") else own).append(line)
    return "\n".join(own).strip(), "\n".join(quoted).strip(), ""


def own_words(text: str) -> str:
    """The writer's own words: quoted and forwarded mail is dropped, so our own text or somebody else's is never read as theirs."""
    return split(text)[0]


def _as_ours(text: str, company: str | None) -> str:
    """Their own company's name reads as "our company" (D115): "anyone at Kestrel DevTools" is the writer's own team."""
    name = (company or "").strip()
    for n in dict.fromkeys([name, name.split()[0] if name else ""]):
        if len(n) >= 4 and n.lower() not in _COMMON:
            text = re.sub(rf"(?<!\w)(?:the )?{re.escape(n)}(?![\w'\u2019]|@|\.\w)", "our company", text, flags=re.I)
    return text


def read(text: str, company: str | None = None) -> Consent:
    words = _as_ours(own_words(text), company)
    named = [a.lower().rstrip(".") for a in _NAMED_ADDR.findall(words)]
    unclear = bool(named)
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", words):
        if _KEEP_ON.search(sentence):
            unclear = True
            sentence = re.sub(_KEEP_ON.pattern + rf"(?:\s+{_ING})?(?:\s+{_ME})?", " ", sentence, flags=re.I)  # what is left may still be a stop
        if _NO_CALLS.search(sentence) and _MAIL_IS_FINE.search(words):
            sentence = _NO_CALLS.sub(" ", sentence)
        if any(r.search(sentence) for r in _CLEAR_RE):
            if _LIMIT.search(sentence):
                unclear = True
                continue
            return Consent("clear", bool(_TEAM.search(sentence)), named)
        if any(r.search(sentence) for r in _UNCLEAR_RE):
            unclear = True
    return Consent("unclear" if unclear else None, False, named)


_COMMON = set("""a about all also an and any app are as at be been but by call can could did do does for from good great has have hello help hi how
i if in interested is it its just let like me more much my need no not of ok on one or our out please pilot price see send so sounds still sure
team thank thanks that the their them there they this time to today up us was we week what when which who will with work works would yes you your""".split())
_LATIN, _GREEK_CYRILLIC = re.compile(r"[a-zA-Z]"), re.compile(r"[\u0370-\u052f]")
TOO_LONG = 20_000   # characters. The stop and trick readers still read all of it; an answer to it waits for the owner (D96)


def unreadable(text: str) -> str | None:
    """Why our word lists cannot be trusted on this message: another language, disguised letters, or no words at all. An
    answer to it waits for the owner, since a request to stop or a trick could be missed (D91)."""
    words = own_words(re.sub(r"[\u200b-\u200f\u2060\ufeff\u00ad]", "", text or ""))
    if len(words) > TOO_LONG:
        return "it is very long"
    if any(_LATIN.search(w) and _GREEK_CYRILLIC.search(w) for w in re.findall(r"\w+", words)):
        return "it mixes letters of two alphabets"
    letters = [c for c in words if c.isalpha()]
    if letters and sum(ord(c) > 0x24f for c in letters) > len(letters) * 0.3:
        return "it is not in English"
    if re.search(r"(?:\b[a-zA-Z]\s+){5,}", words):
        return "its words are spelled apart"
    if any(len(w) >= 24 and re.fullmatch(r"[A-Za-z0-9+/=]+", w) for w in words.split()):
        return "it holds text that is not words"
    plain = re.findall(r"[^\W\d_]+", words.lower())
    if len(plain) >= 5 and not any(w in _COMMON for w in plain):
        return "it is not in English"
    return None
