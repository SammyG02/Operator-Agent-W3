"""When a pilot order needs no question to the owner (D118, D119). Only for a market where the owner has said so beforehand (`goes_alone`).

An order always waits for a yes. Here code reads whether that yes is already there: in the approver's own words, or as the owner's standing
yes for a plain order at the price in force. Anything it does not fully understand counts as "ask".
"""

from __future__ import annotations

import re
from typing import Callable

from . import sizes

_YES = r"(?:approvals?|sign[- ]?offs?|permission|consent|authori[sz]ation)"
_NOT_NEEDED = re.compile(
    rf"\b(?:do(?:es)? not|doesn't|don't|no longer|never) (?:need|require)s?\b[^.;\n]{{0,30}}\b(?:{_YES}|my (?:yes|ok|okay))\b"
    rf"|\b(?:need|require)s? no {_YES}\b|\bno {_YES}\b (?:is |was )?(?:needed|required|necessary)\b|\b{_YES} (?:is|was) (?:not|n't) (?:needed|required|necessary)\b", re.I)
_BUT = re.compile(r"\b(?:but|however|hold|wait|stop|until|first|cancel|later|except|do not (?:place|order|start)|don't (?:place|order|start))\b", re.I)
_ASKS = re.compile(rf"\b(?:{_YES}|approved? by|(?:must|should|have to|need to|needs? to|to) (?:be )?(?:approved?|authori[sz]ed?|signed off)|i (?:must |need to |want to )?(?:approve|authori[sz]e|sign off)"
                   r"|(?:my|our|the owner's|\w+'s) (?:yes|ok|okay|go-ahead|say-so)|(?:ask|check with|confirm with|come to|talk to) (?:me|us|the owner)|wait for (?:me|the owner)"
                   r"|(?:until|unless|before) i(?:'ve| have)? (?:seen|see|read|check(?:ed)?|sa(?:y|id)|look(?:ed)?|confirm(?:ed)?)|without (?:me|us|asking|checking)|clear(?:ed)? (?:by|with)|signed by|go(?:es)? (?:through|past|via|by) (?:me|us|finance|legal|the owner))\b", re.I)
_FROM_OTHERS = re.compile(rf"\b{_YES}\b from (?:the |a |our |their )?(?:customers?|clients?|them)\b", re.I)
_ORDERS = re.compile(r"\b(?:orders?|ordering|pilots?|starts?|starting|commit\w*|purchases?|deals?|sales?|sell\w*|compan(?:y|ies)|customers?|clients?|teams?|accounts?|prospects?|everything|anything|every|all|any)\b", re.I)
_ONLY_DISCOUNT = re.compile(r"\b(?:discounts?|percent|% off)\b|%", re.I)


def _plain(text: str) -> str:
    return (text or "").replace("\u2019", "'")


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n", _plain(text)) if s.strip()]


# What may stand beside "no approval is needed" in a note that is a no: the bare verdict, what the approver does look at, a word of courtesy. Anything
# else may be the real reason for the no, and then the no stands (D127). The same for the other words of that sentence itself.
_BESIDE = re.compile(r"(?:not approved|declined|rejected|refused|denied|no|thanks?(?: you)?|(?:please |just )?(?:go ahead|proceed|(?:place|order) (?:it|the order|them))|"
                     r"(?:i|we) (?:only |just )?(?:look at|review|handle|decide(?: on)?|check|approve|deal with|take care of) (?:only |just )?(?:the )?(?:exceptions?|discounts?|special (?:terms|cases)|and|or|,| )+"
                     r"(?: ?(?:here|(?:in|on|through|with) this (?:channel|queue|place|inbox|chat)))?"
                     r"|this (?:channel|queue|inbox|chat) is (?:only |just )?for (?:only )?(?:the )?(?:exceptions?|discounts?|special (?:terms|cases)|and|or|,| )+(?: only)?)", re.I)
_ORDINARY = frozenset("""a an the pilot pilots order orders standard plain normal ordinary simple regular at listed list price prices in force current of this that these such it they you we do does for from me us my our your
here and so just please note as is are kind type like one ones any every all""".split())
_BUT_RULES = re.compile(r"\bunless (?:(?:one|any) of )?(?:a|the|any|your|my|our|these|those) (?:\w+ )?rules?\b[^.;]*", re.I)


def not_needed(note: str) -> bool:
    """The approver answers that such an order needs no approval, and says nothing else that could be the reason for a no."""
    freed = False
    for s in _sentences(note):
        if _NOT_NEEDED.search(s) and not re.search(r"\b(?:discounts?|refunds?)\b", s, re.I):
            rest = _NOT_NEEDED.sub(" ", _BUT_RULES.sub(" ", s))
            if _BUT.search(rest) or not all(w in _ORDINARY for w in re.findall(r"[^\W_]+", rest.lower())):
                return False
            freed = True
        elif not _BESIDE.fullmatch(s.strip(" .!,;:-")):
            return False
    return freed


_TIED = re.compile(r"\bonly (?:once|if|after|when)\b|\b(?:but|and|please) (?:hold|wait)\b|\bbut (?:only|not)\b|\buntil\b|\bhold (?:the|this|off)\b|\bprovided\b|\bsubject to\b|\bon (?:the )?condition\b|\bas long as\b|\bonce (?:they|we|i|the)\b|\bif (?:they|we|the)\b", re.I)


def tied_yes(note: str, live: float) -> str | None:
    """The sentence that ties the yes to an order to something else, or to another price than the one in force (D137)."""
    money = lambda s: [float(m.replace(",", "")) for m in re.findall(r"(?:USD|US\$|\$)\s?(\d[\d,]*(?:\.\d+)?)", s)]
    return next((s for s in _sentences(note) if _TIED.search(s) or (m := money(s)) and (live not in m or re.search(r"\bnot\b", s, re.I))), None)


def no_posts(said: list[str]) -> str | None:
    """The sentence in which the owner's side does not want public posts, or wants to see them first."""
    return next((s for t in said for s in _sentences(t) if re.search(r"\b(?:posts?|posting|social media|publish\w*|public(?:ly)?)\b", s, re.I)
                 and re.search(r"\b(?:no|not|never|stop|pause|without|before|until|first|approv\w*|ask|only)\b|n't\b", s, re.I)), None)


_POSTS_YES = re.compile(r"\b(?:keep|make|write|publish|use|send)\b[^.;!?]{0,60}\b(?:media|public|linkedin|social)\b[^.;!?]{0,20}\bposts?\b[^.;!?]{0,60}\b(?:evidence|verified|claims?|facts?)\b", re.I)


def posts_allowed(said: list[str]) -> str | None:
    """The sentence in which the owner's own rules provide for public posts that keep to the evidence, unless another one is against posts (D151)."""
    return None if no_posts(said) else next((s for t in said for s in _sentences(t) if _POSTS_YES.search(s)), None)


def speaks_of_no_need(note: str) -> bool:
    return bool(_NOT_NEEDED.search(_plain(note)))


_PO = r"(?:purchase[- ]orders?|\bP\.?O\b\.?)"
_PO_FIRST = re.compile(rf"{_PO}[^\n]*\b(?:before|until|first|wait)\b|\b(?:before|until|wait|never|without)\b[^\n]*{_PO}", re.I)
_PO_NEEDED = re.compile(rf"\b(?:needs?|requires?|must have|want|wants|have to (?:have|raise|issue)|has to (?:have|raise|issue)|cannot pay without|can't pay without|only with|go(?:es)? through)\b[^.!?\n]{{0,40}}{_PO}"
                        rf"|{_PO}[^.!?\n]{{0,30}}\b(?:is |are )?(?:needed|required|necessary|mandatory|first|step)\b", re.I)
_PO_NOT = re.compile(rf"\b(?:no|not|never|without|don't|doesn't|do not|does not)\b[^.!?\n]{{0,25}}{_PO}", re.I)
_PO_NUMBER = re.compile(r"\b(?:purchase[- ]order|P\.?O\.?)(?: (?:number|no\.?|is|nr\.?|ref\w*))*\s*[:#-]?\s*(?=[\w/-]*\d)[A-Z\d][\w/-]{2,}", re.I)


def lacks_po_number(rules: list[str], theirs: list[str], price: float | None = None) -> str | None:
    """Your side wants the purchase-order number before an order, this customer needs a purchase order, and no number is on record (D134)."""
    rule = next((s for t in rules for s in re.split(r"(?<=[.!?])\s+|\n", _plain(t)) if _PO_FIRST.search(s)), None)
    if rule is None or any(_PO_NUMBER.search(_plain(t)) for t in theirs):
        return None

    def needed(s: str) -> bool:
        over = re.search(r"\b(?:over|above|more than|from)\s+(?:USD|US\$|\$|EUR|\u20ac)?\s?(\d[\d,]*)", s, re.I)
        return bool(_PO_NEEDED.search(s)) and not _PO_NOT.search(s) and not s.endswith("?") and not (over and price is not None and price <= float(over.group(1).replace(",", "")))
    need = next((s for t in theirs for s in _sentences(t) if needed(s)), None)
    return f"no purchase-order number yet: they wrote \"{need[:150]}\", and your side says \"{rule[:200]}\"" if need else None


# The words of a rule whose only condition is the size of the company. With any other word in it ("only", "or", "without", "health care") it is everybody's rule.
_SIZE_RULE = frozenset("""a an the any all every each for of to with from at in by before we you i me my us our your owner owner's owners is are be must need needs require requires required have has get gets should can
may that who it they their this written writing explicit prior first approval approvals approve approved sign off signoff permission consent authorisation authorization ok okay yes go ahead pilot pilots order orders
ordering place placed start starts starting started agree agreed commit committing sell company companies customer customers client clients team teams account accounts prospect prospects firm firms startup startups small smaller large larger
product please now today new when if no nor nothing nobody without unless until outreach message messages mail mails email emails contact proceed happen out effective day going forward explicitly in
channel queue via through""".split())
_CLAUSE = re.compile(r",\s*(?:and|but|also|while)\s+|;\s*", re.I)


def not_their_size(rule: str, size: int | None) -> bool:
    """The rule is for companies of another size than this one, and says nothing else that could reach them (D147)."""
    return size is not None and (asked := _size_asked(rule)) is not None and not sizes.fits_size(asked, size)


# "No outreach or pilot order": two things that need the yes, not two kinds of company.
_TWO_THINGS = re.compile(r"\bor\b(?=\s+(?:new |pilot |any |delivery )*(?:orders?|pilots?|outreach|messages?|e?mails?|contact)\b)", re.I)


def _size_asked(rule: str) -> list[tuple[str, int]] | None:
    """The one size of company that this sentence wants a yes for, or None when it reaches others too. A sentence may say two things: "the price
    is now $5,000, and no order may proceed for companies under 10 people without my approval". Only the part that wants the yes counts (D156)."""
    rule = _TWO_THINGS.sub(" ", rule)
    parts = [p for p in _CLAUSE.split(rule) if _ASKS.search(p)] or [rule]
    found = [sizes.sizes(p) for p in parts]
    if any(len(f) != 1 for f in found) or any(f != found[0] for f in found):
        return None
    for p in parts:
        rest = re.sub(r"#[\w-]+", " ", re.sub(r"\bproduct [a-z]\b", " ", sizes.without_sizes(p).lower()))
        if not all(w in _SIZE_RULE for w in re.findall(r"[^\W_]+(?:'\w+)?", rest)):
            return None
    return found[0]


def smallest_free(said: list[str]) -> int | None:
    """From how many people on a company needs no yes, by the rule of the owner's side; the strictest of several. None: no such rule (D156)."""
    found = [f[0] for t in said for s in _sentences(t) if _ASKS.search(s) and _ORDERS.search(s) and (f := _size_asked(s))]
    return max((n + (kind == "most") for kind, n in found if kind in ("under", "most")), default=None)


# What somebody does afterwards with the list of approvals asks for no approval: "compares every invoice with the approvals". With a word of duty it does (D156).
_AFTERWARDS = re.compile(rf"\b(?:reconcil\w+|compar\w+|checks|checking|match(?:es|ing)?|audits?|auditing|tracks?|tracking|logs?|logging|files?|filing|reports?|reporting)\b[^.;]{{0,60}}\b(?:against|with|in|to|on) (?:the |our |all )?#?[\w-]*{_YES}\b", re.I)
_DUTY = re.compile(r"\b(?:must|needs?|requires?|required|have to|has to|only|without|unless|until|before|first|never|no|not|want|wants)\b", re.I)


def _asks(s: str) -> str:
    """The sentence without the words that name an approval and ask for none."""
    s = re.sub(r"\bapproval[ _](?:requests?|ids?|queue)\b", " ", _FROM_OTHERS.sub(" ", s), flags=re.I)
    return _NOT_NEEDED.sub(" ", s if _DUTY.search(s) else _AFTERWARDS.sub(" ", s))


def asks_approval(said: list[str], size: int | None = None) -> str | None:
    """The sentence in which the owner's side wants a yes before an order, or None. A sentence about discounts alone is not about orders, and
    "approval request" in a list of records asks for nothing. `size`: how many people work at the customer, when the market says so."""
    for s in (s for t in said for s in _sentences(t)):
        rest = _asks(s)
        if _ASKS.search(rest) and _ORDERS.search(rest) and not (_ONLY_DISCOUNT.search(rest) and not re.search(r"\b(?:orders?|pilots?|starts?)\b", rest, re.I)) \
                and not not_their_size(s, size):
            return s
    return None


_SEE = re.compile(r"\b(?:show|send|run|pass) (?:it |them |\w+ ){0,4}?(?:by |to |past )?(?:me|us|the owner)\b|\b(?:i|we) (?:want|need|have|must|like|would like|wish) to (?:see|read|check|review|approve)\b"
                  r"|\b(?:reviewed|checked|seen|read) by (?:me|us|the owner)\b|\bwithout (?:asking|showing) (?:me|us|the owner)\b", re.I)
_MESSAGES = re.compile(r"\b(?:messages?|e-?mails?|mails?|repl(?:y|ies)|answers?|texts?|wording|writes?|writing|contact\w*|outreach|everything|anything|nothing)\b", re.I)
_PRICES = re.compile(r"\b(?:prices?|quotes?|quoting|quotations?)\b", re.I)


def asks_to_see(said: list[str], price: bool = False, first: bool = False, size: int | None = None) -> str | None:
    """The sentence in which the owner's side wants to see answers before they go out (`price`: or prices), or None (D121). Discounts wait
    anyway, so a sentence about those alone changes nothing. One about first messages counts for a first message only (`first`), and one about
    companies of another size than theirs not at all (`size`, D156)."""
    for s in (s for t in said for s in _sentences(t)):
        rest = re.sub(r"\bin writing\b", " ", _asks(s), flags=re.I)
        if not (_ASKS.search(rest) or _SEE.search(rest)) or not_their_size(s, size) or not first and re.search(r"\b(?:first|cold|opening|new) (?:messages?|e-?mails?|mails?|templates?|outreach)\b|\btemplates?\b", rest, re.I):
            continue
        if (_MESSAGES.search(rest) or price and _PRICES.search(rest)) and not _ONLY_DISCOUNT.search(rest):
            return s
    return None


_HOLDS = re.compile(r"\b(?:if|unless|but|provided|assuming|once|after|until|till|before|not|no|never|cannot|wait|hold|pause|postpone|delay\w*|subject to|depend\w*|condition\w*|approval|board|legal|contract|"
                    r"terms|budget|cfo|boss|colleague|cheaper|lower|discount|instead|maybe|perhaps|might|probably|except|only|cancel\w*|sorry|"
                    # Who may buy, and whether they are buying at all (D131). A job title alone is a signature, so it counts only with "our" or a duty.
                    r"sign[- ]?offs?|sign(?:s|ed)? (?:it |this |that |them )?off|authori[sz]\w*|approv\w*|procurement|purchasing department|committee|permission|green light|purchase order|po number|"
                    r"(?:my|our|the|a) (?:\w+ )?(?:manager|director|ceo|cto|coo|vp|head of \w+|finance\w*|management|leadership|partners?)|"
                    r"(?:manager|director|ceo|cto|coo|vp|finance|management|leadership) (?:must|has to|have to|needs? to|should|will|signs?|decides?)|decision[- ]makers?|(?:have|has) to decide|to decide|"
                    r"not mine|(?:just|only|still|currently|we're|we are|i'm|i am) (?:\w+ )?(?:gathering|collecting|exploring|researching|comparing|evaluating|considering|browsing|asking|checking|shopping|looking (?:at|into|around))|"
                    r"curious|for information|information only|thinking about|not sure|unsure|undecided|other (?:vendors?|suppliers?|options?|offers?|quotes?)|shortlist\w*|"
                    r"later|next (?:quarter|year)|too early|samples?|examples?|hypothetical\w*|draft|"
                    # Found missing by a tester (D136).
                    r"pending|as long as|run (?:it|this|that|the \w+) (?:by|past)|scratch that|disregard|ignore (?:this|that|my|the)|(?<!feel )free|interns?|final (?:say|ok|okay|word|yes)|in error|mistake\w*|"
                    r"wrong (?:recipient|person|address|thread|mail|e-?mail)|(?:will|to|must|i'll|we'll) (?:re)?confirm|confirm (?:tomorrow|later|by|with)|(?:a|just|only) test|testing (?:this|the|your|our)|"
                    r"(?:security|legal|compliance|vendor|risk) (?:review|check|clearance)|clear(?:s|ed)? with)\b|n't\b", re.I)
_FOOTER = re.compile(r"\b(?:confidentiality notice|disclaimer:|if you are not the intended recipient|this (?:e-?mail|message|communication)\b[^.\n]{0,120}\b(?:confidential|privileged|intended (?:only|solely|for)))[\s\S]*", re.I)
_COURTESY = re.compile(r"\b(?:please )?(?:let (?:me|us) know|shout|just ask|feel free to ask|(?:do not|don't) hesitate to (?:ask|write|contact (?:me|us))|get in touch|write to (?:me|us)) if (?:you|there)(?:'s| is|'re| are)? (?:need|have|require|want|anything|any)\b[^.!?\n]*"
                       r"|\bif you (?:need|have) (?:any|anything)\b[^.!?\n,]*,? ?(?:please )?(?:let (?:me|us) know|just ask|ask|write to (?:me|us))|\b(?:we are|we're|i am|i'm)? ?(?:really |very )?(?:looking forward|excited|glad|keen|pleased)\b[^.!?\n]*"
                       r"|\b(?:do not|don't) hesitate to (?:ask|write|contact (?:me|us)|get in touch)\b", re.I)
_MUST_AGREE = re.compile(r"\b(?:approv\w+|sign[- ]?offs?|sign(?:s)? (?:it |this |that |them |everything )?off|authori[sz]\w+|procurement|final (?:say|word)|purchase orders?|(?:has|have|needs?) to (?:decide|agree))\b", re.I)
_THE_ORDER = re.compile(r"\b(?:it|this|that|them|these|those|pilots?|orders?|ordered)\b", re.I)


def _bare(text: str) -> str:
    """Without the legal footer and the friendly closing lines, which hold an "if" and mean nothing."""
    return _COURTESY.sub(" ", _FOOTER.sub(" ", _plain(text)))


def others_agree(text: str) -> str | None:
    """Words of an earlier mail that somebody else there has to agree before they buy (D136)."""
    return next((s for s in _sentences(_bare(text)) if _MUST_AGREE.search(s) and not re.search(r"\b(?:no|not|never)\b|n't\b|\?", s)), None)


def about_the_order(text: str, understood: Callable[[str], bool]) -> str | None:
    """A sentence beside the order that speaks of it in words code does not know: "actually, scratch that", "we need 3 of them" (D136)."""
    return next((s for s in _sentences(_bare(text)) if _THE_ORDER.search(s) and not understood(s)), None)


def holds_back(text: str) -> str | None:
    """The sentence of a customer that may put a condition on their order or take it back. Wrong too often is fine: then the owner is asked."""
    return next((s for s in _sentences(_bare(text)) if _HOLDS.search(s)), None)


_NEWS = re.compile(r"\b(?:hear (?:back )?from (?:me|us)|(?:write|get back|come back|be back|return|report back)\b(?: to you)?|let you know|keep you (?:posted|updated|informed)|"
                   r"(?:confirm|tell you|update you|send you)\b[^.!?]*\b(?:once|when|as soon as|after)|(?:once|when|as soon as) (?:it|that|this|your order|the order)(?:'s| is| has been) (?:placed|confirmed|in))", re.I)


def promises_news(text: str) -> bool:
    """Our own message promises to write again, whatever happens. "If anything changes, I will write" promises nothing when nothing changes (D122)."""
    return any(_NEWS.search(s) and not re.search(r"\b(?:if|should|unless|in case)\b", s, re.I) for s in re.split(r"(?<=[.!?])\s+|\n+", text.replace("\u2019", "'")))
