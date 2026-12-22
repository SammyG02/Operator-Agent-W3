"""The outcome buckets behind RESULTS.md and AUTONOMY.md (tools/outcomes.py, DECISIONS D65)."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import outcomes  # noqa: E402


def b(outcome: str, tier: str | None = "act_and_tell", tool: str = "send_followup", step: str = "") -> str:
    return outcomes.outcome({"tool": tool, "tier": tier, "outcome": outcome}, step)


def test_only_real_successes_count_as_done():
    assert b("done") == outcomes.DONE_ALONE
    assert b("already_done: this action was already done") == outcomes.DONE_ALONE
    assert b("done", tier="wait_for_approval") == outcomes.DONE_AFTER_APPROVAL
    assert b("done: found already done at the service after a restart", "wait_for_approval") \
        == outcomes.DONE_AFTER_APPROVAL
    assert b("pilot proposed; pilot agent tasked", "wait_for_approval", "propose_pilot") == outcomes.DONE_AFTER_APPROVAL
    # Outbox results that did not do the action are never "done" (review findings: brownouts, kill switch, failures).
    assert b("retry_later: mail unavailable (brownout)").startswith("service unavailable")
    assert b("refused: kill switch on") == "refused by the policy"
    assert b("failed: gave up after 5 attempts: boom") == "failed at the service"
    assert b("in_progress: claimed earlier and not finished").startswith("claimed, interrupted")
    assert b("not booked: slot taken").startswith("refused by the service")
    assert b("not done: book_call needs a prospect").startswith("not done")
    assert b("already waiting (ap:x)", "wait_for_approval").startswith("already queued")
    assert b("approved but deferred by timing to 2027-01-05T14:00:00+00:00", "never").startswith("deferred")


def test_crash_recovery_and_outage_retry_are_apart():
    rec = "send_message:lumen-tickets:approval:ap:mkt-9:prospect:lumen-tickets:0: done found already done; effects applied"
    assert b(rec, None, "outbox.recover", "restart:2027-01-08T13:00:00+00:00") == "crash recovery: finished"
    assert b("book_call:birch:event:mkt-53:to:t@b.test: effects applied", None, "outbox.recover",
             "outbox_retry:2027-01-13T12:00:00+00:00") == "retry after a service outage: finished"
    assert b("send_message:x:event:e:to:a@b.test: refused a@b.test opted out", None, "outbox.recover",
             "restart:t") == "crash recovery: refused"
    traces = [{"step_id": "restart:t", "actions": [{"tool": "outbox.recover", "outcome": rec},
                                                   {"tool": "outbox.recover", "outcome": "k2: refused kill switch on"}]},
              {"step_id": "outbox_retry:t", "actions": [{"tool": "outbox.recover", "outcome": "k3: effects applied"}]},
              {"step_id": "restart:u", "actions": [{"tool": "outbox.recover", "outcome": rec}]}]
    # Only a restart's finished keys, each once.
    assert list(outcomes.recovered_done(traces)) == [rec.split(": ", 1)[0]]


def test_bookings_count_by_their_outbox_tool():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE sb_mail (key TEXT, payload TEXT); CREATE TABLE sb_orders (key TEXT, payload TEXT);
        CREATE TABLE sb_bookings (key TEXT); CREATE TABLE outbox (key TEXT, payload TEXT);
        INSERT INTO sb_mail VALUES ('m1', '{"tool": "offer_discount"}');
        INSERT INTO sb_bookings VALUES ('b1'), ('b2');
        INSERT INTO outbox VALUES ('b1', '{"tool": "book_training_session"}'), ('b2', '{"tool": "book_call"}');
    """)
    assert outcomes.sent_by_service(db) == {"offer_discount": 1, "book_training_session": 1, "book_call": 1}
