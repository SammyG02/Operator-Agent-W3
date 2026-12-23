"""Run as its own process by test_answers.py: one follow-up step on a file database. With `kill` it is really killed
(SIGKILL, nothing can clean up) at the named moment."""

import os
import signal
import sys
from datetime import datetime, timezone

from opagent import registry
from opagent.context import Assembler
from opagent.executor import Executor
from opagent.memory import Memory
from opagent.model import ScriptedModel
from opagent.outbox import Outbox
from opagent.policy import Policy
from opagent.sandbox import MailSandbox
from opagent.store import Store

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
LENA = "lena@palletandpine.sandbox.test"
TEXT = ("Hello Lena,\n\nA short follow-up to my note about the delivery harness. Would it help with your backlog? If now is "
        "not a good time, just say so and I won't write again.\n\nSamuel")


def die(*_):
    os.kill(os.getpid(), signal.SIGKILL)


db, when = sys.argv[1], sys.argv[2]
reg, store = registry.load(), Store(db)
mem, mail = Memory(store), MailSandbox(store, lambda: NOW)


def script(agent, prompt):
    with open(db + ".calls", "a") as f:
        f.write(f"{os.getpid()}\n")
    return {"reason": "due", "calls": [{"tool": "send_followup", "args": {"text": TEXT, "template": "followup-v1"}}]}


box = Outbox(store, {"send_message": mail, "book_call": mail, "submit_order": mail},
             after_perform=die if when == "after_send" else None)
ex = Executor(reg, store, mem, Assembler(reg, store, mem), Policy(reg, store), box, ScriptedModel(script), start=NOW)
if when == "after_answer":
    ex._act = die
if when != "resume":
    store.upsert_prospect("pallet-and-pine", "Pallet & Pine", NOW.isoformat(), contact=LENA, product="delivery-harness",
                          stage="contacted")
    store.record_message("out", LENA, "2026-12-15T10:00:00+00:00", "first message", prospect_id="pallet-and-pine")
    ex.receive("due-1", "due", NOW, {"due": "followup", "prospect": "pallet-and-pine", "product": "delivery-harness"}, NOW)
else:
    ex.recover(NOW)
ex.run_pending(NOW)
print(len(mail.sent()), sum(m["direction"] == "out" for m in store.messages_with(LENA)))
