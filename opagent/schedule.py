"""When a team is due a follow-up, goes quiet, or was left open by us. Code decides only WHEN; an agent writes the words.

Used by every runner: our own sales week and the Sim Hours session (D84).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def follow_ups(ex: Any, now: datetime, trace: Any, *, gap: timedelta = timedelta(days=4), quiet: timedelta = timedelta(days=5),
               limit: int = 2) -> None:
    """`trace(now, kind, what)` records what the scheduler did itself. At most `limit` follow-ups, then quiet (R08)."""
    store, mem = ex.store, ex.mem
    for p in store.pipeline():
        pid, stage = p["prospect"], p["stage"]
        if stage not in ("contacted", "replied") or not p["contact"]:
            continue
        msgs = store.messages_with(p["contact"])
        last_in = max((m["at"] for m in msgs if m["direction"] == "in"), default=None)
        since = [m for m in msgs if m["direction"] == "out" and (last_in is None or m["at"] > last_in)]
        if not since:
            if stage == "replied" and last_in and now - _t(last_in) >= gap \
                    and not (p["next_step"] or "").startswith("their word was last"):
                # We chose not to answer, so no follow-up is due (that is for silence): the owner hears of it (D83).
                store.set_next_step(pid, "their word was last; the owner is told", now.isoformat())
                mem.write("work", "owner", "owner_notice", f"left_open:{pid}:{last_in}",
                          f"{pid}: their message of {last_in[:16]} had no answer from us, and no call is booked.",
                          source="scheduler", source_kind="system", at=now.isoformat())
            continue
        n, waited = len(since), now - _t(since[-1]["at"])  # n = 1: only the first message so far
        if n <= limit and waited >= gap:
            ex.receive(f"fu:{pid}:{n}:{last_in or 'none'}", "due", now,
                       {"due": "followup", "number": n, "prospect": pid, "product": p["product"]}, now)
        elif n > limit and waited >= quiet:
            said = {0: "no follow-ups", 1: "one follow-up", 2: "two follow-ups"}.get(limit, f"{limit} follow-ups")
            store.set_stage(pid, "quiet", now.isoformat(), reason=f"no reply after {said} (R08)")
            trace(now, "scheduler", f"{pid} moved to quiet: no reply after {said} (R08)")
