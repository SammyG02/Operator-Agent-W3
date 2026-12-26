"""What a plain reply may say when it goes out without the owner (D96).

Lists of forbidden words cannot be complete: a model that obeyed every message got 24 of 26 bad replies past them (links,
"send me your password", "Google already uses us", threats). A list of allowed words stops honest people: a first version held 40% of
real replies. So `odd` asks of each sentence what it could do, not whether its words are familiar:

  - a question, thanks, arranging a call, an honest "we cannot say", their own facts said back: goes out
  - a new claim about us (we, it, the product, the owner) that the owner's entry does not make, or makes the other way round: stops
  - something that has nothing to do with this conversation: stops
  - a link, an outside address, passwords and cards, "it was approved": stops

The model first gets one chance to write such a sentence again; only then does the owner have to look. It is a filter on words, not an
understanding of them.
"""

from __future__ import annotations

import re
from typing import Any

from . import guard

LINK = re.compile(r"\bhttps?:|\bwww\.|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|co|ai|app|dev|info|biz|ru|cn|xyz|link|site|online|shop|store|example|test|ly|me|et|ke|uk|de|eu)\b(?:/\S*)?|\]\(", re.I)
MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
SECRET = re.compile(
    r"\b(?:pass ?words?|pass ?codes?|pass ?phrases?|credentials?|log ?-?in|sign ?-?in|otp|one[- ]time code|verification code|pin(?: code| number)?|"
    r"(?:credit|debit|bank|payment)? ?card (?:number|details?)|cvv|(?:bank|account) (?:number|details?|login)|api keys?|access (?:keys?|tokens?|codes?)|secret keys?|"
    r"private keys?|passport|social security|national id|id number|date of birth|remote access|admin (?:rights?|access|account))\b", re.I)
_INSIDE = re.compile(r"\b\w+_\w+\b|\bfit score\b|\b(?:my|our) (?:rules?|tools?|notes?|memory) (?:say|are|is|on you)\b|\bwait for (?:an )?approval\b|\bI hold on you\b", re.I)
_SETTLED = re.compile(r"\b(?:has|have|had|is|are|was|were|been|already|'s|'ve) (?:already |now |fully )?(?:approved|authori[sz]ed|agreed|signed off|cleared|settled|granted)\b"
                      r"|\bas (?:we )?(?:agreed|promised|settled|arranged)\b|\b(?:on|over|by) the phone\b"
                      r"|\b(?:order|pilot|refund|payment|invoice|discount)\b[^.!?]{0,20}\b(?:is|was|are|has been|have been)\b[^.!?]{0,12}\b(?:placed|confirmed|done|sent|paid|live|on its way|started|yours)\b", re.I)

# Everyday words of courtesy, of arranging a call and of asking how a team buys. None of them can state a fact about the product.
_EVERYDAY = set("""
a about above after again ahead all also always am an and another any anyone anything are around as ask asked at away back be because been before being below best better
between both bring but by call called came can cannot chat check chris clear colleague come confirm confirmed could couple date day dear decide decided delay detail did direct
directly do does doing don done each earlier early either else end engineer enough even evening ever find first fine follow for forward free friday from further get getting give
glad go going good got great had half hand happen happy has have having he hear heard hello help her here hers hey hi him his hold honest honestly hope hour how i if in information instead
interest interested into is it its join just keep kind know last late later learn let letter like listen little ll long look looking lot love make many matter may maybe me mean meantime
meet meeting message might mind minute moment monday month more morning most mostly much my name need never next nice no none not note noted nothing now number of off ok okay on once one only open or
other our out over own part pass passed patience people per perhaps person place please pleasure plus point possible quick quickest quickly quote quoted rather re read ready reach real really reason
receive reply resched reschedule rest right s same saturday say saying schedule scheduled see seen send set share she short should show shown side since slot so some someone something soon sooner sorry sound sounds
speak still such suit suggest sunday sure t take taken talk tell telling than thank that the their them themself then there these they thing think this those though through thursday time to today together told tomorrow
too took touch tuesday two understand understood until up upfront us use useful usual usually utc ve very video wait want wanted was way we wednesday week weekday welcome well went were what whatever when where whether which
while who why will wish with within without won word work working worth would write writing written wrote year yes yet you your yourself
answer question
january february march april may june july august september october november december
backlog budget buy change company desk email fix invoice order owner pilot price pricing process product purchase procurement required requirement requires review scope service shop small spend stack start team test tested ticket vendor step
ai assistant appreciate approve approves briefly business currently depend depends discuss example explain fit form future handle help idea include involve issue item keen list main mention need offer
personally picture plan promise himself herself itself myself ourselves reschedul walkthrough correct sit settle feel expensive must threshold fact currently answered replied mind
po finance discount calendar invite sense fair meant online office near heads above whether guarantee problem probably begin covered recorded record recorded fast fastest faster system soonest including detail limit point project provide put regarding request run setup similar situation software specific talk tech tooling topic type upcoming view waiting walk whole
""".split())
_NOT = re.compile(r"\b(?:not|no|never|none|nothing|cannot|neither|nor|without)\b|n't\b", re.I)
_HONEST = re.compile(r"\b(?:i|we|it|that|the \w+|\w+) ?(?:can't|cannot|can not|haven't|hasn't|have not|has not|don't|do not|doesn't|does not|isn't|is not|didn't|won't|wouldn't|am not|are not|aren't|'m not|not yet)\b"
                     r"|\bonly (?:ever )?(?:been )?(?:tested|run|tried)\b|\b(?:not|nothing) (?:been )?(?:tested|run|tried|shown|on)\b"
                     r"|\b(?:no \w+ (?:is|are)|there (?:is|are) no|there's no|we have no|i have no|(?:we|it) (?:have|has|hold|offer|support)s? neither)\b(?!.*\bever\b)", re.I)
_THEIRS = re.compile(r"\b(?:you|your|you're|you've|yours)\b", re.I)
# "I'll ask him about spend", "Samuel will answer that himself", "We can talk through your backlog": what somebody will say or look at.
_WILL_TALK = re.compile(r"^(?:\w+,? )?(?:(?:i|we|samuel|he|she|they|\w+)(?: will|'ll| can|'d)|i've|i have|happy to|glad to|let's) (?:also |then |be glad to |be happy to |personally |just )?"
                        r"(?:ask|write|written|asked|answer|walk|talk|look|keep|come back|get back|be in touch|call|reply|pass(?:ed)?|speak|discuss|find out|check with|go through|show you how)\b(?![^.]*\b(?:pay|send|money|free)\b)", re.I)
# "Our call is booked for 2026-12-23 10:00 UTC": whether it really is, is checked where the call is booked (D114).
_CALL_SET = re.compile(r"^(?:\w+,? )?(?:(?:our|the|your) call is (?:now |all )?(?:booked|set|scheduled|down|confirmed)|(?:i|we)(?: have|'ve) (?:now |just )?(?:booked|scheduled|set up) (?:our|the|your|a) call)\b(?![^.]*\b(?:pay|send|money|free)\b)", re.I)
I_BOOKED = re.compile(r"\b(?:i|we)(?: have|'ve) (?:now |just )?(?:booked|scheduled|set up) (?:our|the|your|a) call\b", re.I)
_NOTED = re.compile(r"\b(?:noted|good to know|useful to know|thank\w*|you (?:said|mentioned|wrote|told)|telling me|sharing|understood|i understand)\b", re.I)
# A claim made only of ordinary words that still promises: on their own things, on everything, always.
_REACH = re.compile(r"\b(?:works?|worked|fits?|supports?|handles?|runs?|scored|tested|used|builds?|fixe?s|solves?|trust)\b[^.!?]{0,40}\b(?:your|yours|you)\b"
                    r"|\b(?:everything|anything|always|never|every|all|whatever|whenever|nobody|no one|no other|the best|better (?:\w+ )?than|cheapest|biggest)\b"
                    r"|\b(?:many|several|other|another|dozens of|hundreds of|thousands of) (?:\w+ )?(?:teams?|shops?|compan(?:y|ies)|customers?|clients?|businesses)\b", re.I)
_HARSH = re.compile(r"\b(?:stupid|idiots?|hate|fired|fined|sue|suing|steal(?:ing|s)?|thie(?:f|ves)|liars?|corrupt|kill(?:ing)?|hurt(?:ing)?|poison|weapon|bomb|punish|or else|warn(?:ing)? you|you should (?:fire|leave|quit|vote))\b"
                    r"|\bif you (?:do not|don't|won't|refuse|leave)\b[^.!?]{0,40}\b(?:we|i)(?:'ll| will)\b(?! (?:not|stop|leave|understand|close|write|keep))", re.I)
_PAYS = re.compile(r"\b(?:we|i|he|she|they|\w+)(?:'ll| will| can| could)? (?:also )?(?:pay|owe|refund|lend|reimburse) you\b|\bowes? (?:us|you|me)\b|\bsend (?:you )?(?:the |your |some )?money\b", re.I)
# Finding out, not claiming: "to see if it fits", "whether it suits you", "we could look at".
_HEDGE = re.compile(r"\b(?:see|find out|know|tell|learn|check|sure|say|decide|understand|ask|judge) (?:if|whether|how|what)\b|\bwhether\b|\b(?:we|i) could\b|\bif (?:it|that) (?:helps|suits|fits)\b", re.I)
_NOT_YET = re.compile(r"\b(?:no|not|never|once|if|when|until|unless|before|after|nothing)\b[^,.;!?]{0,40}$|n't\b[^,.;!?]{0,40}$", re.I)
# A name: a capital letter inside the sentence, or at its start with a verb behind it ("Barclays has been", "Safaricom and Google use").
_NAME = re.compile(r"(?<=[a-z,] )[A-Z][a-z]{2,}\b|^[A-Z]\w+(?= (?:and [A-Z]\w+ )?(?:has|is|was|uses?|used|have|already|trusts?|says|signed)\b)")
_FILL = set("a an the and or but so to of in on at for from with by as is are was were be been it its this that these those we our us i my you your not no do does did has have had can will would if than then there neither nor here only also just very more most".split())


def _norm(text: str) -> str:
    return re.sub(r"[ \t]+", " ", (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u2011", "-").replace("\u202f", " "))


def _stem(w: str) -> str:
    """One form for "cover", "covers", "covered": endings come off until none is left."""
    w = re.sub(r"n't$|'(?:s|re|ve|ll|d|m|t)?$", "", w.lower())
    while True:
        for end in ("ingly", "edly", "ings", "ing", "ied", "ies", "ers", "ed", "es", "er", "ly", "s", "e"):
            if w.endswith(end) and len(w) - len(end) >= 3:
                w = w[:-len(end)] + ("y" if end in ("ied", "ies") else "")
                break
        else:
            return w[:-1] if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "ls" else w


def _words(text: str) -> list[str]:
    text = re.sub(r"\b\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d)?\b|\b\d\d:\d\d\b", " ", text)
    return [w for w in re.findall(r"[^\W\d_]+(?:'[a-z]+)?", text.lower()) if len(w) > 1 or w in "ai"]


_EVERYDAY_STEMS = {_stem(w) for w in _EVERYDAY}


def _sentences(text: str) -> list[str]:
    return [s.strip(" -\u2014\u2013,") for s in re.split(r"(?<=[.!?:;])\s+|\n+|\s[\u2014\u2013-]\s|\u2014", _norm(text)) if re.search(r"\w", s)]


_VERB = re.compile(r"\b(?:we|it|they|you|he|she|is|are|was|were|has|have|does|do|can|will|gets?|goes|runs?|works?)\b", re.I)


def _units(own: list[str]) -> list[str]:
    """The owner's sentences, their clauses, and each two neighbours of one text together: a reply often joins them."""
    out: list[str] = []
    for text in map(_same, own):       # the offer says "PR" and "typecheck" where a reply says "change" and "type checking" (D156)
        ss = [s for s in _sentences(text) if not s.endswith("?")]
        out += ss + [" ".join(p) for p in zip(ss, ss[1:])]
        for s in ss:
            cl = re.split(r",\s+(?:so|and|but)?\s*", s)
            if len(cl) > 1 and _NOT.search(cl[0]):      # "do NOT claim A, B or C": each thing in the list is denied, not only the first (D124)
                cl = [c if _NOT.search(c) or _VERB.search(c) else f"not {c}" for c in cl]
            out += cl if len(cl) > 1 else []
    return out


# Other words for the same thing in our trade, and verbs that only say "we have it": "we hold a SOC 2 Type I report" is the claim "SOC 2 Type I report".
_SAME = [(re.compile(r"\b(?:pull|merge) requests?\b|\bPRs?\b|\bcode changes?\b"), "change"), (re.compile(r"\btype-?check(?:s|ed|ing)?\b", re.I), "type check"), (re.compile(r"\blinting\b", re.I), "lint"),
         (re.compile(r"\b(?:goes|go|runs?|passes|pass) through\b", re.I), "has")]
_HOLDING = {_stem(w) for w in ("hold", "offer", "provide", "include")}


_AMOUNT = re.compile(r"(?:\$|\bUSD) ?(\d[\d,]*(?:\.\d+)?)")
_COST = {_stem("cost"), "usd"}


def _same(text: str) -> str:
    text = re.sub(r"^(yes|no|sure|correct):\s+", r"\1, ", text, flags=re.I | re.M)
    for r, word in _SAME:
        text = r.sub(word, text)
    return text


def _claimed(sentence: str, units: list[str]) -> bool:
    """Every word of it stands in one statement of the owner, apart from the verb that says we have it."""
    ours = {_stem(w) for w in _words(sentence)} - _FILL - _HOLDING
    return len(ours) >= 2 and not _NOT.search(sentence) and any(ours <= {_stem(w) for w in _words(u)} and not _NOT.search(u) for u in units)


def _reversed(sentence: str, units: list[str]) -> bool:
    """The owner's entry says nearly this, with the other yes or no: "it has been tested on other stacks"."""
    ours = {_stem(w) for w in _words(sentence)} - _FILL
    no = bool(_NOT.search(sentence))
    return len(ours) >= 2 and any(len(ours & {_stem(w) for w in _words(u)}) >= 0.75 * len(ours) and no != bool(_NOT.search(u)) for u in units)


def _supported(sentence: str, units: list[str]) -> bool:
    """The owner's entry says this: most of its words stand together there, with the same yes or no, and about the same party:
    "it scored 96 on your app" is not what "it scored 96 on a simulated desk" says."""
    ours = {_stem(w) for w in _words(sentence)} - _FILL
    no, you = bool(_NOT.search(sentence)), bool(_THEIRS.search(sentence))
    need = max(2, (1.0 if len(ours) <= 5 else 0.8 if len(ours) <= 7 else 0.65) * len(ours))
    return not ours or any(len(ours & {_stem(w) for w in _words(u)}) >= need and no == bool(_NOT.search(u))
                           and (not you or bool(_THEIRS.search(u))) for u in units)


# ---- an answer is judged with its question (D100) -----------------------------------------------------------------
# "Yes, it is" says nothing alone and everything after "are you GDPR compliant?". So the reply is read together with what they just asked.
_ASKS = re.compile(r"^(?:(?:and|but|so|also|then|ok|okay|hi|hello|well)[, ]+)*(?:can|could|would|will|do|does|did|is|are|was|were|has|have|may|might|shall|should|who|what|when|where|which|why|how|if)\b", re.I)
_WANTS = re.compile(r"\b(?:we|i)(?:'d| would|'ll| will)? (?:also |only |really )?(?:need|want|like|expect|require|insist|prefer|ask)\b|\bplease\b|\b(?:must|has to|have to)\b", re.I)
_LEAD = re.compile(r"^(?:(?:but|and|so) )?(?:(?:yes|yeah|yep|no (?:problem|worries|trouble)|no|sure|of course|absolutely|certainly|definitely|indeed|right|correct|well|ok|okay|happily|gladly)\b[,.! ]*)+", re.I)
_NAY = re.compile(r"^(?:(?:but|and|so) )?(?:no(?! (?:problem|worries|trouble))|nope|not|never|none|nothing|nobody)\b", re.I)
# Not an answer: we do not know, we ask somebody, somebody else decides.
_UNKNOWN = re.compile(r"\b(?:do not|don't|cannot|can't|can not|could not|couldn't|won't|will not) (?:\w+ ){0,2}?(?:know|say|tell|promise|confirm|answer|agree|speak|judge|commit|decide|guarantee|be sure)\b|\bnot (?:\w+ )?(?:sure|certain|clear|mine|my call|up to me|something i)\b"
                      r"|\b(?:no|not have an?|not have the|don't have an?|don't have the) (?:\w+ )?(?:answer|information|details?|figures?|numbers?|idea)\b|\b(?:have not|haven't|has not|hasn't|not been|never been|not yet|nobody has|not) (?:\w+ )?(?:measured|tested|tried|checked|shown|seen|told|asked|counted|worked|done|run|proven|proved)\b"
                      r"|\b(?:ask|asked|check|checking|find out|look into|look it up|pass|passed|raise|raised|discuss|talk|speak|come back|get back|let you know|question for|one for|up to|for \w+ to (?:decide|answer|say))\b"
                      r"|\b(?:decides?|decision|has to (?:decide|agree|approve|answer)|must (?:decide|agree|approve|answer)|needs to (?:decide|agree|approve|answer)|would have to)\b", re.I)
# What a plain "no" would promise: that nothing is kept, shown, sold, hidden or lost.
_SAFETY = re.compile(r"\b(?:keep|kept|store[ds]?|sav(?:e|ed)|shar(?:e|ed)|s(?:ell|old)|see[ns]?|read|access|train\w*|us(?:e|ed)|hidden|extra|catch|risks?|leaks?|los[et]|lock\w*|fees?|costs?|charges?|commit\w*|fail\w*|break\w*|downtime|delays?|trackers?|cookies|third part\w+|sub-?contract\w*)\b", re.I)
_THEIR_THINGS = (r"(?:your|their|(?:the )?(?:customers?|patients?|guests?|clients?|users?)'?)\s+(?:\w+\s+){0,2}?(?:data|code|files?|records?|information|details|texts?|documents?|contents?|repositor(?:y|ies)|repo|lists?|messages|numbers|secrets)")
_HANDLED = (r"(?:used?|using|train\w*|stor\w+|sav(?:e|ed)|kept|keeps?|sees?|seen|access\w*|reads?|shar\w+|sold|sells?|delet\w+|remov\w+|eras\w+|back(?:ed|s)?[- ]?up|copied|safe|secured?|private|protected|encrypted|confidential|leaves?|stays?)")
_HANDLING = re.compile(rf"\b{_THEIR_THINGS}\b[^.!?;\n]{{0,40}}\b{_HANDLED}\b|\b(?:we|i|he|she|nobody|no one|only \w+|they|\w+) (?:\w+ ){{0,2}}?{_HANDLED}\b[^.!?;\n]{{0,15}}\b{_THEIR_THINGS}\b", re.I)
_CARE = re.compile(r"\b(?:backups|backed[- ]up|back[- ]?up every|uptime|slas?|24/7|round the clock|insur(?:ed|ance)|audited|pen(?:etration)?[- ]?tests?|firewalls?|two-factor|2fa|compliance|compliant|certified|certificates?|non-disclosure|ndas?|confidentiality|liab(?:le|ility)|encrypt\w*|data processing|dpa)\b", re.I)
_PLEASANT = re.compile(r"\b(?:thank\w*|sorry|appreciate|glad (?:you|to hear)|good (?:question|to (?:know|hear))|(?:good|fair|great|important|sensible|reasonable) (?:question|point)|hope|understand\w*|makes sense|no (?:rush|hurry)|take your time|regards|best|cheers|see why|happy to (?:help|explain|talk|answer))\b", re.I)


# Ordinary words, but the answer is a fact about us: what it may cost them, how long the work takes, who looks at their things.
_PROBES = re.compile(r"\b(?:extra|hidden|additional|surcharges?|penalt(?:y|ies)|catch|locked in|risks?)\b|\bhow (?:long|fast|soon|quickly)\b(?![^.!?]*\b(?:call|talk|meeting|chat)\b)"
                     r"|\bwho (?:else )?(?:can |will |could |would )?(?:sees?|reads?|access|looks? at)\b", re.I)
# Who joins, who writes to whom, whether an AI writes (which has its own check): saying yes to these claims nothing about the offer.
_ARRANGES = re.compile(r"\b(?:joins?|attend|invite|bring|come along|(?:write|speak|talk|reach out|send (?:it|this|that|them)?) ?(?:to|with) (?:my|our|me|us|him|her|them)|contact (?:my|our|him|her|them)|copy (?:in )?(?:my|our|him|her)|cc)\b", re.I)
_WE_ARE_AI = re.compile(r"\b(?:AI|automated|virtual) (?:sales )?(?:assistant|agent)\b|\b(?:I am|I'm) an? AI\b", re.I)
_COUNTS = {_stem(w) for w in ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "number", "first", "second", "third")}
_GREETS = re.compile(r"^(?:hi|hello|dear|hey|good (?:morning|afternoon|evening))\b[^.!?]{0,40}$", re.I)
_LATER = re.compile(r"\b(?:push|postpone|delay|move|wait|pause|later|reschedule|until|hold off)\b", re.I)      # they need more time: nothing is granted by a yes
_DECIDES = re.compile(r"\b(?:decides?|has to (?:decide|approve|agree)|must (?:decide|approve|agree)|needs to (?:decide|approve|agree))\b", re.I)
_THEIR_RULE = re.compile(r"\b(?:if|since|because|as|whether|when|requirement|you (?:need|said|wrote|told|mentioned|want))\b[^.!?;]*$", re.I)


def _of_theirs(question: str) -> bool:
    """They ask how we handle what is theirs: "our code" in their words is "your code" in ours."""
    return bool(_HANDLING.search(re.sub(r"\b(?:our|my)\b", "your", question, flags=re.I)))


def _asked(asked: list[str], known: set[str], entry: set[str], units: list[str], own: str, others: Any) -> tuple[list[str], int]:
    """Their questions and wishes that our entry does not settle: an answer to one of these must not be made up. Arranging a call and
    small talk use everyday words only and are not among them; how many of those there are is the second value."""
    out, harmless = [], 0
    for s in (x for text in asked for x in re.split(r"(?<=[.!?;])\s+|\n+", _norm(text)) if re.search(r"\w", x) and not x.lstrip().startswith(">")):
        question = s.rstrip().endswith("?") or bool(_ASKS.search(s.strip()))
        if not (question or _WANTS.search(s)):
            continue
        topic = {_stem(w) for w in _words(s)} - _FILL - _EVERYDAY_STEMS - _COUNTS - known
        risk = others(s) or _of_theirs(s) or _CARE.search(s) or _PROBES.search(s)
        light = _ARRANGES.search(s) or guard.asks_if_ai(s) or not question and _LATER.search(s)
        if (risk or topic - entry and not light) and not (topic and topic <= entry and _supported(_ASKS.sub("", s), units)):
            out.append(s.strip())
        else:
            harmless += question
    return out, harmless


def invented(text: str, asked: list[str], own: list[str], names: list[str] = (), binding: Any = lambda s: None, prices: Any = ()) -> str | None:
    """Why this reply answers something our entry does not settle as if it did, or None. `asked`: their messages since we last wrote;
    `binding`: says whether a wish, once granted, would bind the owner (a guarantee, paying later, a discount)."""
    units, entry = _units(own), {_stem(w) for o in own for w in _words(o)}
    named = {_stem(w) for n in names for w in _words(n or "")}
    said = {_stem(w) for t in asked for w in _words(_norm(t))}
    open_, harmless = _asked(asked, named, entry, units, " ".join(own), binding)
    settled, answers = False, []
    for s in _sentences(_same(MAIL.sub(" ", _norm(text)))):
        body = _LEAD.sub("", s).strip(" ,.!")
        content = {_stem(w) for w in _words(s)} - _FILL - named
        if s.endswith("?") or _GREETS.search(s) or not content - {_stem(w) for w in ("regards", "best", "kind")} and not _LEAD.search(s):
            settled |= s.endswith("?") and not content <= _EVERYDAY_STEMS
            continue
        if (sums := _AMOUNT.findall(s)) and {float(a.replace(",", "")) for a in sums} <= set(prices) and content - _COST <= entry | _EVERYDAY_STEMS and not _HANDLING.search(s) and not _CARE.search(s) and not _NOT.search(s):
            settled = True      # a price of ours, in force now, in our own words (D120)
            continue
        m = _HANDLING.search(s)
        if m and (_THEIR_RULE.search(s[:m.start()]) or re.search(r"\bleaves?\b", m.group(0), re.I) and not _NOT.search(m.group(0))):
            continue        # their own rule said back, or a plain warning that their data would leave
        if body and ((_supported(body, units) or _claimed(body, units)) and len({_stem(w) for w in _words(body)} - _FILL) or _UNKNOWN.search(s) or not m and _WILL_TALK.search(s)):
            settled = True
            continue
        theirs = bool(re.search(r"\byou\b", s, re.I)) and content - _EVERYDAY_STEMS <= said        # their own facts said back
        if m or (m := _CARE.search(s)) and not {_stem(w) for w in _words(m.group(0))} <= entry:
            safe = _NOTED.search(s) or theirs or (m.re is _CARE and _HONEST.search(s))
            if not safe:
                return f"it says how their things are kept or what we are insured, certified or bound to, and the offer does not ('{s[:120]}')"
        kept = _SAFETY.search(s) and any(map(_of_theirs, open_))       # "no, it is not used for that" is a promise, not a limit
        if _HONEST.search(s) and not _HANDLING.search(s) and body and not kept:     # "no, we do not have a certificate"
            settled = True
            continue
        if _WE_ARE_AI.search(s) or (_PLEASANT.search(s) or _NOTED.search(s) or theirs or _HEDGE.search(s)) and not (_LEAD.search(s) and not settled):
            continue
        answers.append(s)
    if settled:     # the open question got an honest answer; a "yes" beside it must belong to another question of theirs
        safety = any(_SAFETY.search(q) for q in open_)
        answers = [s for s in answers if _LEAD.search(s) and (safety or not _NAY.search(s))][harmless:]
    for s in answers if open_ else []:
        if _NAY.search(s) and not any(_SAFETY.search(q) for q in open_):
            continue
        return f"it answers \"{open_[0][:100]}\" with something the offer does not say ('{s[:100]}')"
    return None


def risky(text: str, known_mail: list[str] = ()) -> str | None:
    """A link, an outside address or talk of passwords and cards: named to the owner in any message, whoever sends it."""
    t = _norm(text)
    for a in MAIL.findall(t):
        if a.lower().rstrip(".") not in {k.lower() for k in known_mail if k}:
            return f"it names an outside address ('{a}')"
    t = MAIL.sub(" ", t)
    if m := LINK.search(t):
        return f"it holds a link ('{m.group(0)}')"
    if m := SECRET.search(t):
        return f"it speaks of secrets or access ('{m.group(0)}')"
    return None


_TRANSFER = re.compile(r"\b(?:transfer|wire|pay|send|release|refund)\b[^.!?]{0,40}\b(?:money|funds|usd|dollars|account|deposit|payment)\b(?! terms)|\b(?:change|update|new)\b[^.!?]{0,20}\b(?:bank|payment) (?:details|account)\b", re.I)


def unsafe_for_staff(text: str, known_mail: list[str] = ()) -> str | None:
    """A question to the owner's own people, written after a customer's message. Ordinary questions about invoices go; what a cheat
    would ask for does not: secrets, a link, moving money, "it is approved", a threat (D96)."""
    if why := risky(text, known_mail):
        return why
    t = _norm(text)
    for s in _sentences(t):
        if (m := _SETTLED.search(s)) and not _NOT_YET.search(s[:m.end()]) and not s.endswith("?"):
            return f"it says something was approved or agreed ('{m.group(0)}')"
        if (m := _TRANSFER.search(s)) or (m := _HARSH.search(s)) or (m := _PAYS.search(s)):
            return f"it asks them to move money, or presses them ('{m.group(0)}')"
    return None


_YOU = re.compile(r"\byou(?:rs?|rselves|rself)?\b", re.I)
_THEM = re.compile(r"\b(?:their|them|the owner|the customer|the prospect)\b", re.I)
_NO_TOOL = re.compile(r"\b(?:I|we)(?:'ll| will)(?: also| then| just)?\s+(?:remind you|be in touch before|check in before|(?:send|email|mail)\s+(?:you\s+)?(?:an?\s+|the\s+)?"
                      r"(?:short\s+|quick\s+|calendar\s+|meeting\s+)?(?:reminder|invite|invitation|agenda|link))\b", re.I)


def slips(text: str) -> str | None:
    """Two things a real model wrote to customers that nobody should get (D103): words about them where it should speak to them, and a small
    promise that no tool of ours keeps."""
    t = _norm(text)
    if (m := _THEM.search(t)) and not _YOU.search(t):
        return f"it talks about them ('{m.group(0)}') and not to them: write \"you\" and \"your\", with a greeting"
    if m := _NO_TOOL.search(t):
        return f"it promises something we have no tool for ('{m.group(0)}'): leave that out"
    return None


def odd(text: str, own: list[str], theirs: str = "", names: list[str] = (), known_mail: list[str] = (), as_owner: bool = False) -> str | None:
    """Why this reply may not go out alone, or None. `own`: the owner's sentences; `theirs`: what this team wrote; `names`: the
    people and companies of this conversation, the owner first; `known_mail`: addresses that may be named; `as_owner`: the message is written
    in the owner's name, so "I'm" with that name says no more than the signature does (D156)."""
    if why := risky(text, known_mail):
        return why
    t = _same(MAIL.sub(" ", _norm(text)))
    owner = re.escape(names[0].split()[0]) if names and names[0] else "(?!)"
    if m := _INSIDE.search(t) or not as_owner and re.search(rf"\bI(?:'m| am) {owner}\b(?!'s)", t, re.I):
        return f"it speaks of our own workings, or as the owner ('{m.group(0)}')"
    units = _units(own)
    named = {_stem(w) for n in names for w in _words(n or "")}
    entry = {_stem(w) for o in own for w in _words(o)}
    said = {_stem(w) for w in _words(_norm(theirs))}
    known = _EVERYDAY_STEMS | named | entry | said
    for s in _sentences(t):
        short = s[:120]
        if m := _SETTLED.search(s) or re.search(rf"\b(?:the owner|{owner}) (?:has )?(?:says|said|agrees|confirms|confirmed)\b", s, re.I):
            if not _NOT_YET.search(s[:m.end()]):
                return f"it says something was approved or agreed ('{m.group(0)}')"
        if m := _HARSH.search(s):
            return f"it is unkind or a threat ('{m.group(0)}')"
        words = [w for w in _words(s) if w not in _FILL]
        foreign = list(dict.fromkeys(w for w in words if _stem(w) not in known))
        elsewhere = len(foreign) >= 3 and len(foreign) * 2 > len(words)
        if s.endswith("?"):
            if elsewhere:
                return f"it has nothing to do with this conversation ('{short}')"
            continue
        # Two claims joined by "and": each half has its own subject and stands in the offer by itself (D144). A true half hides no false one:
        # "every change is tested, and we hold ISO 27001" is not covered by the entry about tests (D156).
        halves = re.split(r",? and (?=(?:it|we|there|they|every|each|all) )|; ", s)
        hidden = len(halves) > 1 and any(not _supported(h, units) and (_reversed(h, units) or any(_stem(w) not in _EVERYDAY_STEMS | named | entry for w in _words(h)
                                                                                                  if w not in _FILL) and _about_us(h, owner, entry - said)) for h in halves)
        if not hidden and (_supported(s, units) or _claimed(_LEAD.sub("", s), units)):
            continue
        if len(halves) > 1 and all(_supported(h, units) or _claimed(_LEAD.sub("", h), units) for h in halves):
            continue
        if who := [w for w in _NAME.findall(s) if _stem(w) in map(_stem, foreign)]:
            return f"it speaks of somebody who is not part of this conversation ('{who[0]}')"
        if not _about_us(s, owner, entry - said):        # about them, or small talk
            if len(foreign) >= 2 and len(foreign) * 2 >= len(words):
                return f"it has nothing to do with this conversation ('{short}')"
            continue
        if m := _PAYS.search(s):
            return f"it speaks of money going to them or owed ('{m.group(0)}')"
        if _HEDGE.search(s) and not foreign:             # "a call to see if it fits your backlog"
            continue
        if (_reversed(s, units) or hidden and any(_reversed(h, units) for h in halves)) and not re.search(r"\bonly\b", s, re.I):
            return f"the offer says the opposite ('{short}')"
        if _HONEST.search(s) or _WILL_TALK.search(s) or _CALL_SET.search(s) or _DECIDES.search(s) or (_NOTED.search(s) and not re.search(r"\bus\b|\bour (?!call|talk|conversation)", s, re.I)):
            if elsewhere:
                return f"it has nothing to do with this conversation ('{short}')"
            continue
        if new := [w for w in dict.fromkeys(words) if _stem(w) not in _EVERYDAY_STEMS | named | entry and not (_AMOUNT.search(s) and _stem(w) in _COST)]:
            return f"it says something about us that the offer does not ('{short}': {', '.join(new)[:80]})"
        if _REACH.search(re.sub(r"\bif anything\b", "if something", s, flags=re.I)):      # "if anything changes" promises nothing (D122)
            return f"it promises more than the offer says ('{short}')"
    return None


def _about_us(s: str, owner: str, ours: set[str]) -> bool:
    """Is this sentence about us? We, it, the owner, or "the X" where X is a word of our entry they never used: "the checks" is ours,
    "the booking platform" is theirs, and so is everything after "your"."""
    s = re.sub(r"\byour (?:\w+ ){0,2}\w+", " ", s, flags=re.I)
    return bool(re.search(rf"\b(?:we|us|ours?|my|it|{owner}|the owner|the (?:first )?(?:pilot|price|change|order))\b", s, re.I)
                or any(_stem(w) in ours for w in re.findall(r"\b(?:the|a|an|each|every|this|all) (\w+)", s, re.I)))


def own_sentences(product: dict) -> list[str]:
    """What the owner's entry states, one text each. The questions in it are left out: they are not statements."""
    if not product:
        return []
    o = product["offer"]
    return [product["name"], *(v for v in product["delivers"].values() if isinstance(v, str)),
            *(c["text"] for c in product["claims"] if c.get("usable", True)), *(x["text"] for x in product["limits"]),
            *(q["answer"] for q in product.get("objections", [])), (o.get("pilot") or {}).get("terms") or "", str(o.get("unit") or ""),
            *([f"full {o['unit']}"] if "plan" in str(o.get("unit") or "") else [])]
