"""When a conversation must not simply go on (D88). We cannot tell whether a person, a machine or somebody playing tricks
writes to us, so code looks at one thing only: is this getting anywhere?

  automatic(text)  - an out-of-office note, a bounce or a "not monitored" notice: not answered, and still counts as silence
  same_words(...)  - the same words for the third time in a row
  join(...)        - messages that wait together get one answer
  turns(...)       - how many answers a team has had since the last step forward, and in all (limits: rule R15)
"""

from __future__ import annotations

import re
from typing import Any

from . import guard

_AUTOMATIC = [
    r"^\W*(?:this is an? )?(?:automatic|automated|auto)[- ]?(?:reply|response|message|answer)\b",
    r"\b(?:i am|i'm|am|is|are) (?:currently |now )?(?:out of (?:the )?office|on (?:annual |sick |parental |maternity |paternity )?leave|on (?:vacation|holiday))\b",
    r"^\W*out of (?:the )?office\b",
    r"\bthis (?:mailbox|inbox|address|e-?mail address|account) is (?:not|no longer|un)[ -]?(?:monitored|read|in use|active)\b",
    r"\b(?:delivery (?:has |to .{1,60} )?failed|undeliverable|could not be delivered|mail delivery (?:failed|subsystem))\b",
]
# Words that show a person is taking part: such a message is always read by the agent.
_TAKES_PART = re.compile(r"\?|\b(?:yes|no thanks|interested|price|cost|pilot|let'?s|book|works for|sorry|backlog|contact|write to|speak to|ask for)\b|@", re.I)
_AUTOMATIC_RE = [re.compile(p, re.I | re.M) for p in _AUTOMATIC]
_ANSWERS = re.compile(r"\?|\b(?:yes|no|ok|okay|sure|agreed?|works|please|stop)\b", re.I)
KEEP = 4000                                             # characters of joined messages: fits the latest_message slot
LEFT_OUT = "[earlier messages are in the thread above]"
ID = "talk:"                                            # the owner's question whether a conversation goes on


def automatic(text: str) -> bool:
    t = (text or "").replace("\u2019", "'")
    return len(t) < 1000 and any(r.search(t) for r in _AUTOMATIC_RE) and not _TAKES_PART.search(t)


def same_words(store: Any, address: str, text: str) -> bool:
    """The person's last three messages are the same, and not a short yes or no that may answer something new."""
    if _ANSWERS.search(text or ""):
        return False
    last = [" ".join(m["body"].lower().split()) for m in store.messages_with(address) if m["direction"] == "in"][-3:]
    return len(last) == 3 and set(last) == {" ".join((text or "").lower().split())}


def join(first: dict[str, Any], second: dict[str, Any], owner_name: str = "") -> dict[str, Any]:
    """The second message's data with the first one's words in front. A trick in either marks both, even when its words
    no longer fit."""
    text = f"{first.get('text', '')}\n\n{second.get('text', '')}"
    if len(text) > KEEP:
        text = LEFT_OUT + "\n" + text[-KEEP:]
    trick = any(d.get("trick") or guard.trick(d.get("text", ""), owner_name) for d in (first, second))
    return {**second, "text": text, **({"trick": True} if trick else {})}


def limits(reg: Any) -> dict[str, int] | None:
    return next((r.data["check"]["params"] for r in reg.live_rules() if r.data["check"]["kind"] == "conversation_limits"), None)


def turns(store: Any, prospect: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(answers since the last step forward, answers in all), each as (when, to whom). An answer is counted when a model
    was asked for it, sent or not, so an endless talk cannot use up the model either. A step forward: a price quoted, a
    call booked, an order placed or moving. The owner's "go on" starts both counts again."""
    since = store.db.execute("SELECT max(decided_at) m FROM approvals WHERE id LIKE ? AND state='approved'", (f"{ID}{prospect}:%",)).fetchone()["m"] or ""
    rows = [(r["at"], (r["who"] or "").lower()) for r in store.db.execute(
        "SELECT a.at, json_extract(e.data, '$.from') who FROM answers a JOIN steps s ON s.id = a.step JOIN events e ON e.id = s.event "
        "WHERE s.prospect=? AND e.type='reply_received' AND e.id NOT LIKE 'redraft:%' ORDER BY a.at", (prospect,))]
    step = store.db.execute(
        "SELECT max(done_at) m FROM outbox WHERE state='done' AND json_extract(payload, '$.prospect')=? AND json_extract(payload, '$.tool') "
        "IN ('quote_price', 'book_call', 'submit_order', 'send_customer_update')", (prospect,)).fetchone()["m"] or ""
    total = [r for r in rows if r[0] > since]
    return [r for r in total if r[0] > step], total
