"""D95: in the fourth real-model month one hour was offered to four teams. Three said yes, got no call and were not told; one
was told "I've booked our call". What code now holds, whatever the model writes or forgets."""

import json
from datetime import timedelta

import pytest

from opagent import guard
from test_executor import LENA, NOW, build, reply

SLOT = "2027-01-18 09:00"


class Full:
    """A calendar in which every hour is taken."""
    def perform(self, kind, key, payload):
        return {"booked": False, "reason": f"slot {payload['slot']!r} is not free"}

    def lookup(self, kind, key):
        return None


def full(script):
    ex, store, mem, svc, model = build(script)
    ex.outbox.services["book_call"] = Full()
    return ex, store, mem, svc, model


def confirm(agent, prompt):
    if "NOT booked" in prompt:
        return {"calls": [{"tool": "send_reply", "args": {"text": "Sorry, that time is gone. Would 2027-01-19 09:00 UTC work?"}}]}
    return {"calls": [{"tool": "send_reply", "args": {"text": "I've booked our call."}},          # written before the booking
                      {"tool": "book_call", "args": {"slot": "2027-01-18T09:00:00+00:00"}},
                      {"tool": "remember", "args": {"kind": "note", "facts": {"call_booked": SLOT}}}]}


def test_a_failed_booking_is_never_confirmed_and_another_time_is_offered():
    ex, store, mem, svc, model = full(confirm)
    reply(ex, "m-1", f"Yes, {SLOT} works for a call.")
    out = ex.run_pending(NOW) + ex.run_pending(NOW)
    texts = [str(a["args"].get("text", "")) for t in out for a in t["actions"] if a.get("approval")]
    assert texts == ["Sorry, that time is gone. Would 2027-01-19 09:00 UTC work?"]
    assert any(a["outcome"].startswith("not sent: the call was not booked") for a in out[0]["actions"])
    assert "call_booked" not in [e.key for e in mem.current("prospect", "pallet-and-pine")]
    assert store.prospect("pallet-and-pine")["stage"] != "call_booked"


def test_a_second_failed_booking_goes_to_the_owner():
    ex, store, mem, svc, model = full(lambda a, p: {"calls": [{"tool": "book_call", "args": {"slot": "2027-01-18T09:00:00+00:00"}},
                                                                   {"tool": "send_reply", "args": {"text": "I've booked our call."}}]})
    reply(ex, "m-1", f"Yes, {SLOT} works for a call.")
    ex.run_pending(NOW)
    ex.run_pending(NOW)
    p = store.prospect("pallet-and-pine")
    assert model.calls == 2 and p["stage"] == "handed_to_owner" and "could not be booked" in p["reason"]


def test_a_booking_that_tells_them_nothing_is_asked_again():
    """A real model booked Ola's call and wrote nothing: Ola never heard of it (D109)."""
    seen = []

    def script(agent, prompt):
        seen.append(prompt)
        book = {"tool": "book_call", "args": {"slot": "2027-01-18T09:00:00+00:00"}}
        return {"calls": [book, {"tool": "send_reply", "args": {"text": f"I've booked our call for {SLOT} UTC."}}] if "they are told nothing" in prompt else [book]}

    ex, store, mem, svc, model = build(script)
    reply(ex, "m-1", f"Yes, {SLOT} works for a call.")
    [t] = ex.run_pending(NOW)
    assert len(seen) == 2 and [a["tool"] for a in t["actions"]] == ["book_call", "send_reply"]


def test_a_slot_in_our_own_message_is_held_without_any_note():
    ex, store, mem, svc, model = build(lambda a, p: {"calls": [{"tool": "send_reply", "args": {"text": f"Would a call on {SLOT} UTC work?"}}]})
    since = (NOW - timedelta(days=4)).isoformat()
    reply(ex, "m-1", "Thanks for the note.")
    ex.run_pending(NOW)
    assert store.approvals_waiting() and store.offered_slots("juniper-cart", since) == {SLOT}   # a draft holds it too
    assert store.offered_slots("pallet-and-pine", since) == set()                               # not against itself
    store.record_message("out", LENA, (NOW + timedelta(hours=2)).isoformat(), "Would 2027-01-19T11:00 work?", prospect_id="pallet-and-pine")
    assert store.offered_slots(None, since) == {"2027-01-19 11:00"}                             # a newer offer frees the first
    assert store.offered_slots(None, (NOW + timedelta(days=4)).isoformat()) == set()            # silence frees it in time
    store.set_stage("pallet-and-pine", "declined", NOW.isoformat(), reason="no")
    assert store.offered_slots(None, since) == set()


def test_an_hour_offered_twice_stays_with_the_team_that_was_offered_it_first():
    """Every hour was on offer, so one went to two teams. Then it was hidden from both, also from the one that said yes (D143)."""
    ex, store, mem, svc, model = build(lambda a, p: {"calls": []})
    since = (NOW - timedelta(days=4)).isoformat()
    say = lambda who, addr, h, text: store.record_message("out", addr, (NOW + timedelta(hours=h)).isoformat(), text, prospect_id=who)
    say("pallet-and-pine", LENA, 1, f"Would {SLOT} work?")
    say("juniper-cart", "x@juniper.example", 2, f"Would {SLOT} UTC work?")
    assert store.offered_first("pallet-and-pine", since) == {SLOT} and store.offered_first("juniper-cart", since) == set()
    say("pallet-and-pine", LENA, 3, "Would 2027-01-19 11:00 work instead?")      # a newer offer lets it go
    assert store.offered_first("pallet-and-pine", since) == {"2027-01-19 11:00"}
    assert store.offered_first(None, since) == set()


@pytest.mark.parametrize("taken, tries", [(True, 2), (False, 1)])
def test_a_yes_to_the_pilot_after_the_call_is_not_met_with_another_call(taken, tries):
    def script(agent, prompt):
        if "use propose_pilot now" in prompt:
            return {"calls": [{"tool": "propose_pilot", "args": {}}]}
        return {"calls": [{"tool": "send_reply", "args": {"text": "Would another call work?"}}]}

    ex, store, mem, svc, model = build(script)
    at = NOW - timedelta(days=2) if taken else NOW + timedelta(days=2)
    store.set_stage("pallet-and-pine", "call_booked", NOW.isoformat(), next_step=f"call at {at.isoformat()}")
    reply(ex, "m-1", "We'd like to go ahead with the pilot.")
    ex.run_pending(NOW)
    waits = [a for a in store.approvals_waiting() if "propose_pilot" in a["proposal"]]      # the owner still decides (D4)
    assert model.calls == tries and bool(waits) is taken


@pytest.mark.parametrize("text, yes", [
    ("We'd like to go ahead with the pilot.", True), ("Let's start the pilot.", True), ("Thanks! Please proceed with the pilot.", True),
    ("What does a pilot cost?", False), ("We are not ready to start a pilot.", False), ("Can we do a pilot in March?", False),
    ("If the price drops we'd do the pilot.", False), ("Apologies, we need to push the pilot start by a week.", False),
    ("We have a code freeze; a pilot must start after that.", False)])
def test_only_a_plain_yes_to_the_pilot_counts(text, yes):
    assert guard.wants_pilot(text) is yes


def test_a_message_greets_the_person_it_goes_to():
    def script(agent, prompt):
        return {"calls": [{"tool": "send_reply", "args": {"text": f"Hi {'Felix' if 'greets Lena' in prompt else 'Lena'},\n\nNo problem."}}]}

    ex, store, mem, svc, model = build(script)
    ex.receive("m-1", "reply_received", NOW, {"from": "felix@palletpine.sandbox.test", "prospect": "pallet-and-pine",
                                              "product": "delivery-harness", "text": "We need a week more."}, NOW)
    out = ex.run_pending(NOW)[0]
    assert model.calls == 2 and out["actions"][0]["args"]["text"].startswith("Hi Felix")
    assert guard.greeted("Hello Samuel here") is None and guard.greeted("Hi Lena, thanks") == "lena"


def both(agent, prompt):
    if "NOT booked" in prompt:
        return {"calls": [{"tool": "send_reply", "args": {"text": "Sorry, that time is gone. Would 2027-01-19 09:00 UTC work?"}}]}
    return {"calls": [{"tool": "book_call", "args": {"slot": "2027-01-18T09:00:00+00:00"}}, {"tool": "send_reply", "args": {"text": "I've booked our call."}}]}


def waiting_pair(calendar, handed=True):
    """A team that is with the owner says yes to a time: the booking waits, and so does the message that confirms it."""
    ex, store, mem, svc, model = build(both)
    if calendar:
        ex.outbox.services["book_call"] = calendar
    if handed:
        store.set_stage("pallet-and-pine", "handed_to_owner", (NOW - timedelta(days=1)).isoformat(), reason="asked for a discount")
    reply(ex, "m-1", f"Yes, {SLOT} works for a call.")
    ex.run_pending(NOW)
    ids = {json.loads(a["proposal"])["tool"]: a["id"] for a in store.approvals_waiting()}
    assert set(ids) == {"book_call", "send_reply"}
    said = lambda: [r["body"] for r in store.db.execute("SELECT body FROM messages WHERE direction='out'")]
    say = lambda tool, yes=True, at=NOW: ex.apply_owner_decision(f"d-{tool}", {"approval": ids[tool], "approved": yes, "by": "samuel"}, at)
    return ex, store, mem, said, say


@pytest.mark.parametrize("order", [("book_call", "send_reply"), ("send_reply", "book_call")])
def test_an_approved_confirmation_is_not_sent_when_the_hour_was_taken_meanwhile(order):
    """D106: the owner said yes to both, but another customer had taken the hour. The message still went out."""
    ex, store, mem, said, say = waiting_pair(Full())
    for tool in order:
        say(tool)
    ex.run_pending(NOW + timedelta(hours=1))
    assert not any("booked our call" in b for b in said())
    assert any("NOT booked" in e.value for e in mem.current("work", "owner", "owner_notice"))      # nobody else would tell them


@pytest.mark.parametrize("order", [("book_call", "send_reply"), ("send_reply", "book_call")])
def test_an_approved_confirmation_is_sent_once_when_the_call_is_booked(order):
    ex, store, mem, said, say = waiting_pair(None)
    for tool in order:
        say(tool)
    for h in (1, 2, 3):
        ex.run_pending(NOW + timedelta(hours=h))
    assert sum("booked our call" in b for b in said()) == 1


def test_a_refused_booking_takes_its_confirmation_with_it():
    ex, store, mem, said, say = waiting_pair(None)
    say("book_call", yes=False)
    out = say("send_reply")
    assert out["actions"][0]["outcome"].startswith("not sent") and not any("booked our call" in b for b in said())
