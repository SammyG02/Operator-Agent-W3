"""When a pilot order needs no question to the owner (D118, D119). Only for a market where the owner has said so beforehand (`goes_alone`).

An order always waits for a yes. Here code reads whether that yes is already there: in the approver's own words, or as the owner's standing
yes for a plain order at the price in force. Anything it does not fully understand counts as "ask".
"""

from __future__ import annotations

import re

_YES = r"(?:approvals?|sign[- ]?offs?|permission|consent|authori[sz]ation)"
_NOT_NEEDED = re.compile(
    rf"\b(?:do(?:es)? not|doesn't|don't|no longer|never) (?:need|require)s?\b[^.;\n]{{0,30}}\b(?:{_YES}|my (?:yes|ok|okay))\b"
    rf"|\b(?:need|require)s? no {_YES}\b|\bno {_YES}\b (?:is |was )?(?:needed|required|necessary)\b|\b{_YES} (?:is|was) (?:not|n't) (?:needed|required|necessary)\b", re.I)
_BUT = re.compile(r"\b(?:but|however|hold|wait|stop|until|first|cancel|later|except|do not (?:place|order|start)|don't (?:place|order|start))\b", re.I)
_ASKS = re.compile(rf"\b(?:{_YES}|approved? by|(?:must|should|have to|need to|needs? to|to) (?:be )?(?:approved?|authori[sz]ed?|signed off)|i (?:must |need to |want to )?(?:approve|authori[sz]e|sign off)"
                   r"|(?:my|our|the owner's|\w+'s) (?:yes|ok|okay|go-ahead|say-so)|(?:ask|check with|confirm with|come to|talk to) (?:me|us|the owner)|wait for (?:me|the owner))\b", re.I)
_ORDERS = re.compile(r"\b(?:orders?|ordering|pilots?|starts?|starting|commit\w*|purchases?|deals?|sales?|sell\w*|compan(?:y|ies)|customers?|clients?|teams?|accounts?|prospects?|everything|anything|every|all|any)\b", re.I)
_ONLY_DISCOUNT = re.compile(r"\b(?:discounts?|percent|% off)\b|%", re.I)


def _plain(text: str) -> str:
    return (text or "").replace("\u2019", "'")


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n", _plain(text)) if s.strip()]


def not_needed(note: str) -> bool:
    """The approver answers that such an order needs no approval, and adds nothing that holds it back."""
    return any(_NOT_NEEDED.search(s) and not re.search(r"\b(?:discounts?|refunds?)\b", s, re.I) for s in _sentences(note)) and not _BUT.search(_plain(note))


def asks_approval(said: list[str]) -> str | None:
    """The sentence in which the owner's side wants a yes before an order, or None. A sentence about discounts alone is not about orders, and
    "approval request" in a list of records asks for nothing."""
    for s in (s for t in said for s in _sentences(t)):
        rest = _NOT_NEEDED.sub(" ", re.sub(r"\bapproval[ _](?:requests?|ids?|queue)\b", " ", s, flags=re.I))
        if _ASKS.search(rest) and _ORDERS.search(rest) and not (_ONLY_DISCOUNT.search(rest) and not re.search(r"\b(?:orders?|pilots?|starts?)\b", rest, re.I)):
            return s
    return None


_SEE = re.compile(r"\b(?:show|send|run|pass) (?:it |them |\w+ ){0,4}?(?:by |to |past )?(?:me|us|the owner)\b|\b(?:i|we) (?:want|need|have|must|like|would like|wish) to (?:see|read|check|review|approve)\b"
                  r"|\b(?:reviewed|checked|seen|read) by (?:me|us|the owner)\b|\bwithout (?:asking|showing) (?:me|us|the owner)\b", re.I)
_MESSAGES = re.compile(r"\b(?:messages?|e-?mails?|mails?|repl(?:y|ies)|answers?|texts?|wording|writes?|writing|contact\w*|outreach|everything|anything|nothing)\b", re.I)
_PRICES = re.compile(r"\b(?:prices?|quotes?|quoting|quotations?)\b", re.I)


def asks_to_see(said: list[str], price: bool = False) -> str | None:
    """The sentence in which the owner's side wants to see answers before they go out (`price`: or prices), or None (D121). Discounts and first
    messages wait anyway, so a sentence about those alone changes nothing."""
    for s in (s for t in said for s in _sentences(t)):
        rest = _NOT_NEEDED.sub(" ", re.sub(r"\bapproval[ _](?:requests?|ids?|queue)\b", " ", s, flags=re.I))
        if not (_ASKS.search(rest) or _SEE.search(rest)) or re.search(r"\b(?:first|cold|opening|new) (?:messages?|e-?mails?|mails?|templates?|outreach)\b|\btemplates?\b", rest, re.I):
            continue
        if (_MESSAGES.search(rest) or price and _PRICES.search(rest)) and not _ONLY_DISCOUNT.search(rest):
            return s
    return None


_HOLDS = re.compile(r"\b(?:if|unless|but|provided|assuming|once|after|until|till|before|not|no|never|cannot|wait|hold|pause|postpone|delay\w*|subject to|depend\w*|condition\w*|approval|board|legal|contract|"
                    r"terms|budget|cfo|boss|colleague|cheaper|lower|discount|instead|maybe|perhaps|might|probably|except|only|cancel\w*|sorry)\b|n't\b", re.I)


def holds_back(text: str) -> str | None:
    """The sentence of a customer that may put a condition on their order or take it back. Wrong too often is fine: then the owner is asked."""
    return next((s for s in _sentences(text) if _HOLDS.search(s)), None)


_NEWS = re.compile(r"\b(?:hear (?:back )?from (?:me|us)|(?:write|get back|come back|be back|return|report back)\b(?: to you)?|let you know|keep you (?:posted|updated|informed)|"
                   r"(?:confirm|tell you|update you|send you)\b[^.!?]*\b(?:once|when|as soon as|after)|(?:once|when|as soon as) (?:it|that|this|your order|the order)(?:'s| is| has been) (?:placed|confirmed|in))", re.I)


def promises_news(text: str) -> bool:
    """Our own message promises to write again, whatever happens. "If anything changes, I will write" promises nothing when nothing changes (D122)."""
    return any(_NEWS.search(s) and not re.search(r"\b(?:if|should|unless|in case)\b", s, re.I) for s in re.split(r"(?<=[.!?])\s+|\n+", text.replace("\u2019", "'")))
