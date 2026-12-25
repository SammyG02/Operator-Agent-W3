"""D110: a promise that one agent made is kept by code when another agent acts. In the published month a customer named a freeze until 20 January
and asked for a later start, we promised that nothing starts before then, and the pilot was ordered on 18 January."""

import json
from datetime import timedelta

import pytest

from opagent import guard
from opagent.executor import Executor
from test_executor import LENA, NOW, build
from test_orders import LATER, TEAM, nothing, notices, order, resolvers, say_yes

DAY = (NOW + timedelta(days=6)).date().isoformat()
PILOT = {"task": "pilot", "agent": "pilot", "prospect": TEAM, "product": "delivery-harness"}


def team(script=order, db=":memory:"):
    ex, store, mem, svc, model = build(script, db=db)
    resolvers(ex)
    store.set_stage(TEAM, "pilot_proposed", NOW.isoformat())
    return ex, store, mem, svc


def promise(mem, day=DAY, by="us", key="start", at=NOW):
    return mem.commit(TEAM, key, "Nothing starts before their quarter has closed.", by=by, source="msg-1", at=at.isoformat(), not_before=day)


def waiting(store):
    return [a for a in store.approvals_waiting() if json.loads(a["proposal"])["tool"] == "submit_order"]


def on(day):
    return NOW.replace(year=int(day[:4]), month=int(day[5:7]), day=int(day[8:]), hour=8)


@pytest.mark.parametrize("by", ["us", "them"])
def test_no_order_before_the_promised_day_and_it_comes_back_once_that_day(tmp_path, by):
    db = str(tmp_path / "s.sqlite")
    ex, store, mem, svc = team(db=db)
    promise(mem, by=by)
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    assert not waiting(store) and "held" in store.prospect(TEAM)["next_step"] and DAY in notices(mem)
    ex.run_pending(on(DAY) - timedelta(days=1))
    assert not waiting(store) and svc.calls == 0
    store.close()

    from opagent.store import Store     # a restart in between: the day is kept in the database, not in the process
    store = Store(db)
    ex = Executor(ex.reg, store, type(mem)(store), type(ex.ctx)(ex.reg, store, type(mem)(store)), type(ex.policy)(ex.reg, store),
                  type(ex.outbox)(store, ex.outbox.services), ex.model, start=ex.start)
    resolvers(ex)
    ex.run_pending(on(DAY))
    ex.run_pending(on(DAY) + timedelta(hours=1))
    assert len(waiting(store)) == 1 and "nothing starts before" in waiting(store)[0]["reasons"]
    say_yes(ex, waiting(store)[0]["id"], on(DAY) + timedelta(hours=2))
    assert svc.calls == 1 and not ex.mem.open_commitments(TEAM)         # placed, and the promise is kept


def test_an_order_approved_after_the_promise_is_held_too():
    """What happened on 13 January: the order waited for the owner, the promise came, and then the owner said yes."""
    ex, store, mem, svc = team()
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    ap = waiting(store)[0]
    promise(mem, at=NOW + timedelta(hours=1))
    say_yes(ex, ap["id"])
    assert svc.calls == 0 and store.approval(ap["id"])["state"] == "stale"
    ex.run_pending(on(DAY))
    assert len(waiting(store)) == 1 and svc.calls == 0


def test_a_newer_word_lifts_the_hold_and_the_order_comes_once():
    ex, store, mem, svc = team(lambda a, p: order(a, p) if a == "pilot" else nothing(a, p))
    promise(mem)
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    ex.receive("m-2", "reply_received", LATER, {"from": LENA, "prospect": TEAM, "product": "delivery-harness", "text": "Good news: we can start now after all."}, LATER)
    ex.run_pending(LATER)
    assert len(waiting(store)) == 1
    ex.run_pending(on(DAY))
    assert len(waiting(store)) == 1


def test_a_date_code_can_not_read_blocks_nothing_and_the_owner_reads_the_words():
    ex, store, mem, svc = team()
    store.record_message("in", LENA, NOW.isoformat(), "Yes please. The pilot can only start after our quarter closes.", prospect_id=TEAM)
    mem.commit(TEAM, "start", "We wait for their quarter.", by="us", source="msg-1", at=NOW.isoformat(), not_before="2027-02-31")
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    why = waiting(store)[0]["reasons"]
    assert "after our quarter closes" in why and "We wait for their quarter" in why


def test_words_about_the_start_written_after_the_order_reach_the_owner_once():
    ex, store, mem, svc = team()
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    store.record_message("in", LENA, (NOW + timedelta(hours=1)).isoformat(), "We need to push the pilot start by a week.", prospect_id=TEAM)
    say_yes(ex, waiting(store)[0]["id"])
    assert svc.calls == 0 and "push the pilot start" in waiting(store)[0]["reasons"]
    say_yes(ex, waiting(store)[0]["id"], LATER + timedelta(hours=1), "dec-2")
    assert svc.calls == 1


def test_a_team_with_no_date_is_not_slowed_down_and_a_held_one_keeps_no_place():
    ex, store, mem, svc = team()
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    assert "about the start" not in waiting(store)[0]["reasons"] and "promise" not in waiting(store)[0]["reasons"]
    say_yes(ex, waiting(store)[0]["id"])
    assert svc.calls == 1

    ex, store, mem, svc = team()
    store.upsert_prospect("juniper", "Juniper", NOW.isoformat(), product="delivery-harness", stage="call_booked")
    store.set_next_step("juniper", f"call at {(NOW - timedelta(days=1)).isoformat()}", NOW.isoformat())
    mem.write("work", "business", "plan", "week", "four calls and a pilot", source="hb", source_kind="agent", at=NOW.isoformat())
    before = ex._wake_reason("pipeline_has_work", "heartbeat", {}, "hb:1", NOW)
    promise(mem)
    ex.receive("t-1", "task", NOW, PILOT, NOW)
    ex.run_pending(NOW)
    after = ex._wake_reason("pipeline_has_work", "heartbeat", {}, "hb:1", NOW)
    assert "juniper" not in (before or "") and "juniper" in (after or "")


def test_the_lead_offers_the_next_team_a_pilot_while_one_is_held():
    from opagent.brain import RuleBrain
    ex, store, mem, svc = team()
    store.upsert_prospect("juniper", "Juniper", NOW.isoformat(), product="delivery-harness", stage="call_booked")
    store.set_next_step("juniper", f"call at {(NOW - timedelta(days=1)).isoformat()}", NOW.isoformat())
    mem.write("work", "business", "plan", "plan", "Plan v1", source="hb", source_kind="agent", at=NOW.isoformat())
    ex.model = RuleBrain()

    def offered(n, held):
        store.set_next_step(TEAM, f"pilot held until {held}", NOW.isoformat())
        out = ex.step("lead", f"hb:{n}", "heartbeat", {"kind": "hourly"}, NOW)
        return [a["args"]["prospect"] for a in out["actions"] if a["args"].get("task") == "pilot_offer"]
    assert offered(1, NOW.date().isoformat()) == [] and offered(2, DAY) == ["juniper"]


@pytest.mark.parametrize("words", ["We have a code freeze from 10 to 20 January; a pilot must start after that.", "Apologies, we need to push the pilot start by a week.",
                                   "We can begin on 4 February.", "The pilot can only start after our quarter closes.", "Please don't start before March.",
                                   "We can't take on outside work until February.", "Nothing new before the holiday, please.", "We are only free from April.", "The earliest we could begin is 1 March."])
def test_words_about_the_start_are_seen(words):
    assert guard.about_start(words) and not guard.starts_now(words)


@pytest.mark.parametrize("words", ["Our budget year ends 31 January.", "The call on Tuesday works.", "When could a pilot start?", "Yes, let's go ahead with the pilot.",
                                   "We are 18 people and get 40 returns a week.", "I'll start with a question: what does it cost?", "Lena is back on 4 January.", "Thanks for the note.",
                                   "We do not need an invoice until 30 January.", "No questions from me on the 5 changes.", "We didn't hear back from 2 of your references."])
def test_dates_about_something_else_are_not(words):
    assert not guard.about_start(words)


@pytest.mark.parametrize("words,now", [("We can start now after all.", True), ("We are ready to start right away.", True), ("We can't start now.", False),
                                       ("We can start immediately after 20 January.", False), ("Can you start now or not?", False), ("If legal agrees we can start today.", False)])
def test_a_plain_word_that_it_may_start_at_once(words, now):
    assert guard.starts_now(words) is now
