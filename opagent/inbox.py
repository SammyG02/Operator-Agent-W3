"""What the owner sees before deciding: the exact action, its evidence, why it waits, and what yes and no each do (D75).

`python -m opagent.inbox <state.sqlite>` prints everything waiting, the teams handed over with the reason, and the notices. The words that were flagged as a trick are not
copied here; the warning names the message instead.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from .policy import SENDS, Action
from .registry import Registry

_YES = {"submit_order": "The order is placed on the delivery channel.", "book_training_session": "The session is booked.",
        "propose_pilot": "The pilot agent prepares the order, which waits for you again.",
        "resume_contact": "Contact goes on and their message is answered.",
        "keep_talking": "Their messages are answered, and the count starts again.",
        "sell_anyway": "The dealbreaker is set aside and the work with them goes on.",
        "request_owner_decision": "Recorded as a rule, with your note."}
_NO = {"submit_order": "No order is placed.", "resume_contact": "Recorded as an opt-out: nobody there is written to again.",
       "keep_talking": "The team stays with you. Nobody answers them.",
       "sell_anyway": "Nothing more is offered to them.",
       "request_owner_decision": "Recorded as a no, with your note.",
       "send_first_message": "Not sent. It is written once more with your note."}


def brief(action: Action, reasons: list[str], reg: Registry) -> dict[str, Any]:
    product = reg.products.get(action.product) if action.product else None
    claims = {c["id"]: c for c in product.data["claims"]} if product else {}
    send = action.tool in SENDS
    return {
        "action": action.tool, "team": action.prospect, "to": action.to, "text": action.text,
        "details": action.extra,
        "evidence": [{"claim": c, "says": claims[c]["text"], "files": [e["path"] for e in claims[c]["evidence"]]}
                     if c in claims else {"claim": c, "says": "NO EVIDENCE", "files": []} for c in action.claims],
        "why_it_waits": reasons,
        "warning": "Their message reads like a trick or a claimed approval. Check it before you say yes."
                   if action.suspicious else None,
        "if_yes": _YES.get(action.tool, "This exact message is sent." if send else "This exact action is done."),
        "if_no": "Not sent. It is written once more with your note; if you refuse that too, the team is yours."
                 if send and action.source_is_prospect_text and not action.suspicious else
                 _NO.get(action.tool, "Not sent. Your note is kept as a lesson." if send else "Nothing happens."),
    }


def show(b: dict[str, Any]) -> str:
    lines = [f"{b['action']} for {b['team'] or '-'} to {b['to'] or '-'}"]
    if b["warning"]:
        lines.insert(0, f"!! {b['warning']}")
    if b["text"]:
        lines += ["  " + x for x in b["text"].splitlines()]
    lines += [f"  detail: {k}: {v}" for k, v in b["details"].items()]
    lines += [f"  evidence: [{e['claim']}] {e['says']} ({', '.join(e['files']) or 'none'})" for e in b["evidence"]]
    lines += [f"  waits because: {r}" for r in b["why_it_waits"]]
    return "\n".join(lines + [f"  yes: {b['if_yes']}", f"  no: {b['if_no']}"])


def page(store: Any) -> str:
    """Everything the owner should see: a hand-off nobody can see is not a hand-off (D82)."""
    out = [f"[{a['id']}]\n{show(json.loads(a['brief']))}" for a in store.approvals_waiting() if a["brief"]] or ["Nothing is waiting."]
    yours = [f"  {p['prospect']}: {p['reason'] or 'no reason recorded'}" for p in store.pipeline() if p["stage"] == "handed_to_owner"]
    notes = [f"  {r['at'][:16]} {r['value']}" for r in store.db.execute(
        "SELECT at, value FROM memory WHERE kind='owner_notice' AND replaced_by IS NULL AND forgotten_at IS NULL ORDER BY at")]
    return "\n\n".join(out + (["Handed to you:\n" + "\n".join(yours)] if yours else [])
                        + (["Notices:\n" + "\n".join(notes)] if notes else []))


def main() -> None:
    from .store import Store
    print(page(Store(sys.argv[1])))


if __name__ == "__main__":
    main()
