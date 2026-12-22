"""What happened to each action in a trace, in words, for RESULTS.md and AUTONOMY.md (DECISIONS D65).

A trace action's `tier` is what the policy decided; its `outcome` is what happened. Reports count outcomes. An
external action's outcome starts with the outbox's status (`done`, `already_done`, `refused`, `retry_later`,
`failed`, `in_progress`, see `opagent/outbox.py`); internal actions return a short sentence (`remembered [...]`,
`decline recorded`). Every outcome string the executor can write falls into exactly one bucket below.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter

DONE_AFTER_APPROVAL = "done after the owner approved"
DONE_ALONE = "done alone (act, or act and tell)"
NOT_DONE = {
    "queued for the owner": ("waiting for the owner",),
    "already queued (the same action proposed again)": ("already waiting",),
    "deferred by a timing rule (quiet hours, spacing)": ("deferred", "approved but deferred", "still deferred"),
    "dropped: the team moved on before it could go": ("dropped",),
    "refused by the policy": ("refused",),
    "not carried out: an approved action re-checked and made stale": ("not carried out",),
    "service unavailable: retried later": ("retry_later",),
    "failed at the service": ("failed",),
    "claimed, interrupted, finished by recovery": ("in_progress",),
    "refused by the service (slot taken, order rejected)": ("not booked", "order refused"),
    "not done (missing input or no handler)": ("not done", "no handler", "unknown check"),
}


def outcome(a: dict, step_id: str = "") -> str:
    """The bucket one trace action falls into. Unfinished outbox actions are finished by a restart (crash recovery)
    or by the hourly retry after a brownout; both record the tool `outbox.recover`, so the step id tells them apart."""
    o = str(a.get("outcome", ""))
    if a.get("tool") == "outbox.recover":
        who = "crash recovery" if step_id.startswith("restart:") else "retry after a service outage"
        st = recover_status(o)
        return f"{who}: " + ("finished" if st in ("done", "already_done") else st)
    for bucket, prefixes in NOT_DONE.items():
        # "refused: kill switch on" from the outbox's re-check at send time is a refusal like the policy's.
        if o.startswith(prefixes):
            return bucket
    if a.get("tier") == "wait_for_approval":
        return DONE_AFTER_APPROVAL
    return DONE_ALONE


def succeeded(a: dict) -> bool:
    return outcome(a) in (DONE_AFTER_APPROVAL, DONE_ALONE)


def count(traces: list[dict], external: set[str]) -> Counter:
    """(bucket, 'external' or 'internal') for every action in the traces."""
    return Counter((outcome(a, str(t.get("step_id", ""))), "external" if a.get("tool") in external
                    or a.get("tool") == "outbox.recover" else "internal")
                   for t in traces for a in t.get("actions") or [])


STATUSES = ("done", "already_done", "refused", "retry_later", "failed", "in_progress")


def recover_status(o: str) -> str:
    """A restart's record reads '<key>: <status> <note>'. The brownout retry records only actions the service
    finished, as '<key>: <note>', where the note is 'effects applied' or the refusal of the effect (a slot taken)."""
    rest = o.split(": ", 1)[1] if ": " in o else o
    first = rest.split(" ", 1)[0]
    if first in STATUSES:
        return first
    return "done" if rest.startswith("effects applied") else "done at the service, effect refused"


def recovered_done(traces: list[dict]) -> dict[str, str]:
    """Outbox keys a restart (not a brownout retry) finished as done, each once: key -> status."""
    out: dict[str, str] = {}
    for t in traces:
        if not str(t.get("step_id", "")).startswith("restart:"):
            continue
        for a in t.get("actions") or []:
            o = str(a.get("outcome", ""))
            if a.get("tool") == "outbox.recover" and recover_status(o) in ("done", "already_done"):
                out.setdefault(o.split(": ", 1)[0], recover_status(o))
    return out


def tool_of_key(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT payload FROM outbox WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]).get("tool") if row else None


def sent_by_service(db: sqlite3.Connection) -> Counter:
    """What each service actually holds, by the tool that asked for it: mail, orders, and calendar bookings (the
    bookings table has no tool column, so its key is joined to the outbox)."""
    c: Counter = Counter()
    for (p,) in db.execute("SELECT payload FROM sb_mail"):
        c[json.loads(p).get("tool")] += 1
    for (p,) in db.execute("SELECT payload FROM sb_orders"):
        c[json.loads(p).get("tool")] += 1
    for (k,) in db.execute("SELECT key FROM sb_bookings"):
        c[tool_of_key(db, k) or "book_call"] += 1
    return c
