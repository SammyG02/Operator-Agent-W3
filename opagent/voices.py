"""Two people at one company who do not want the same (D111). A no counts for the person who said it. When a colleague of theirs wants to go
on, code picks no side: the deal stays open, nobody writes to the person who said no, and the owner decides with both messages in view.
"Stop contacting us" is another matter: that is an opt-out for the whole team (R01, consent.py).
"""

from __future__ import annotations

import json
from typing import Any

from . import guard, talk

NO = "no:"                                      # memory key of one person's no: "no:" and their address
SPLIT = "they do not agree with each other"     # in the reasons of an approval: the owner has seen both sides


def _wish(store: Any, prospect: str, address: str, since: str = "") -> str | None:
    """What this person last wrote that shows interest, unless they took it back later. A trick or an automatic reply is no wish."""
    wish = None
    for m in store.messages_with(address):
        if m["direction"] != "in" or m["prospect_id"] != prospect or m["at"] <= since or guard.trick(m["body"]) or talk.automatic(m["body"]):
            continue
        wish = guard.shows_interest(m["body"]) or (None if guard.calls_off(m["body"]) else wish)
    return wish


def noes(store: Any, mem: Any, prospect: str) -> list[tuple[str, str, str]]:
    """(address, their words, when) for each person whose last word was no."""
    out = [(e.key[len(NO):], e.value, e.at) for e in mem.current("prospect", prospect, "decision") if e.key.startswith(NO)]
    return [n for n in out if not _wish(store, prospect, n[0], n[2])]


def wants(store: Any, mem: Any, prospect: str) -> tuple[str, str] | None:
    """(address, their words) of somebody we know there who wants to go on and has not said no or asked us to stop."""
    against = {a for a, _, _ in noes(store, mem, prospect)}
    people = store.db.execute("SELECT address, max(at) last FROM messages WHERE prospect_id=? AND direction='in' GROUP BY address ORDER BY last DESC", (prospect,)).fetchall()
    for a in (r["address"] for r in people):
        if a not in against and not store.opted_out(a) and store.knows_address(prospect, a) and (wish := _wish(store, prospect, a)):
            return a, wish
    return None


def others(store: Any, mem: Any, prospect: str, besides: str) -> list[tuple[str, str]]:
    """(address, their last words) of everybody else there who has written something of their own. No word list decides here, so a wish
    that `wants` does not know still reaches the owner. Left out: a trick, an automatic note, a plain thanks, a no, a stop."""
    against, out = {a for a, _, _ in noes(store, mem, prospect)} | {besides}, {}
    for r in store.db.execute("SELECT address, body FROM messages WHERE prospect_id=? AND direction='in' ORDER BY at, rowid", (prospect,)):
        a, text = r["address"], r["body"]
        if a not in against and not store.opted_out(a) and store.knows_address(prospect, a) and not (guard.trick(text) or talk.automatic(text) or guard.only_thanks(text)):
            out[a] = " ".join(text.split())[:200]
    return list(out.items())


def split(store: Any, mem: Any, prospect: str) -> str | None:
    """Both sides in one line for the owner, or None when the team speaks with one voice."""
    against = noes(store, mem, prospect)
    if not against or not (other := wants(store, mem, prospect)):
        return None
    who, words, _ = against[-1]
    return f"{SPLIT}: {who} said no (\"{words[:200]}\"), {other[0]} wrote \"{other[1][:200]}\". You decide"


def decided(store: Any, mem: Any, prospect: str) -> bool:
    """The owner has read both sides since the last no, and said yes to going on."""
    last = max((at for _, _, at in noes(store, mem, prospect)), default="")
    return any(SPLIT in " ".join(json.loads(r["reasons"])) for r in store.db.execute(
        "SELECT reasons FROM approvals WHERE state='approved' AND decided_at>=? AND json_extract(proposal,'$.prospect')=?", (last, prospect)))
