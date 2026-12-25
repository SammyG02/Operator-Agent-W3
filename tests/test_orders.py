"""A pilot order between the owner's yes and the delivery channel (D99): stops, cancellations, price changes, crashes. Scripted model."""

import json
import shutil
from datetime import timedelta

import pytest
import yaml

from opagent import guard, registry
from opagent.context import Assembler
from opagent.executor import Executor
from opagent.memory import Memory
from opagent.model import ScriptedModel
from opagent.outbox import Outbox
from opagent.policy import Action, Policy
from opagent.registry import DEFAULT_REGISTRY_DIR
from opagent.store import Store
from test_executor import LENA, NOW, START, Crash, FakeService, build, reply

TEAM, LATER = "pallet-and-pine", NOW + timedelta(hours=1)


def order(agent, prompt):
    return {"reason": "they said yes", "calls": [{"tool": "submit_order", "args": {"order_id": "x", "request_text": "y"}}]}


def nothing(agent, prompt):
    return {"reason": "", "calls": []}


def queued(regdir=DEFAULT_REGISTRY_DIR, **kw):
    """A team said yes and its order waits for the owner."""
    ex, store, mem, svc, model = build(order, regdir=regdir, **kw)
    resolvers(ex)
    store.set_stage(TEAM, "pilot_proposed", NOW.isoformat())
    ex.step("pilot", "t-1", "task", {"task": "pilot", "prospect": TEAM, "product": "delivery-harness"}, NOW)
    [ap] = store.approvals_waiting()
    ex.model = ScriptedModel(nothing)
    return ex, store, mem, svc, ap["id"]


def resolvers(ex):
    ex.ctx.resolvers["delivery:order_status"] = lambda r: "no order yet"
    ex.ctx.resolvers["pipeline:pilot(one)"] = lambda r: "the pilot"


def say_yes(ex, ap, at=LATER, eid="dec"):
    ex.receive(eid, "owner_decision", at, {"approval": ap, "approved": True, "by": "samuel"}, at)
    return ex.run_pending(at)


def notices(mem):
    return " ".join(e.value for e in mem.current("work", "owner", "owner_notice"))


def test_an_approved_order_is_placed_once():
    ex, store, mem, svc, ap = queued()
    say_yes(ex, ap)
    say_yes(ex, ap, eid="dec-2")
    assert svc.calls == 1 and store.prospect(TEAM)["stage"] == "pilot_ordered"


# ---- the price or the scope changed ------------------------------------------------------------------------------
def change(ex, store, regdir, tell=True, **pilot):
    f = regdir / "products" / "delivery-harness.yaml"
    d = yaml.safe_load(f.read_text())
    d["version"] += 1
    d["offer"]["pilot"].update({k: v for k, v in pilot.items() if k != "price"})
    if "price" in pilot:
        d["offer"]["pilot"]["price"]["amount"] = pilot["price"]
    f.write_text(yaml.safe_dump(d, sort_keys=False))
    ex.reg = registry.load(regdir)
    ex.policy = Policy(ex.reg, store)
    return ex.prices_changed(LATER) if tell else None


@pytest.fixture
def regdir(tmp_path):
    return shutil.copytree(DEFAULT_REGISTRY_DIR, tmp_path / "registries")


def text_of(ap):
    return json.loads(ap["proposal"])["extra"]["request_text"]


@pytest.mark.parametrize("told", [True, False])
def test_an_order_with_an_old_price_is_never_placed(regdir, told):
    """`told` False: the owner's yes comes before anybody looked at the waiting orders again."""
    ex, store, mem, svc, ap = queued(regdir)
    store.record_message("out", LENA, NOW.isoformat(), "The pilot is USD 1,500 for five changes.", prospect_id=TEAM)
    assert "USD 1,500" in text_of(store.approval(ap))
    gone = change(ex, store, regdir, told, price=1700)
    assert gone == ([ap] if told else None)
    say_yes(ex, ap)
    [again] = store.approvals_waiting()
    assert svc.calls == 0 and "USD 1,700" in text_of(again) and "1,500" not in text_of(again)
    assert "the last price they were told is 1,500" in again["reasons"] and "NOT placed yet: the offer changed" in again["reasons"]
    say_yes(ex, again["id"], LATER + timedelta(hours=1), "dec-2")
    [placed] = svc.done.values()
    assert svc.calls == 1 and "USD 1,700" in placed["request_text"]


def test_a_changed_scope_is_a_changed_order_and_another_change_is_not(regdir):
    ex, store, mem, svc, ap = queued(regdir)
    assert change(ex, store, regdir, units=5) == [] and store.approval(ap)["state"] == "waiting"     # the same offer in a new version
    assert change(ex, store, regdir, units=3) == [ap]
    [again] = store.approvals_waiting()
    assert text_of(again).startswith("Pilot: 3 x")


def test_a_price_that_changes_twice_leaves_one_waiting_order(regdir):
    ex, store, mem, svc, ap = queued(regdir)
    change(ex, store, regdir, price=1700)
    change(ex, store, regdir, price=1800)
    [again] = store.approvals_waiting()
    assert "USD 1,800" in text_of(again)


def test_a_refused_order_at_another_price_offers_the_new_price_and_a_new_yes_orders_it(regdir):
    ex, store, mem, svc, ap = queued(regdir)
    store.add_event(f"task:pilot:pilot:{TEAM}", "task", NOW.isoformat(), {}, NOW.isoformat())      # the first task, long done
    store.event_done(f"task:pilot:pilot:{TEAM}")
    store.record_message("out", LENA, NOW.isoformat(), "The pilot is USD 1,500 for five changes.", prospect_id=TEAM)
    store.record_message("in", LENA, (NOW + timedelta(minutes=5)).isoformat(), "Yes, go ahead with the pilot.", prospect_id=TEAM)
    change(ex, store, regdir, price=1700)
    [again] = store.approvals_waiting()

    ex.model = ScriptedModel(lambda a, p: {"reason": "offer", "calls": [
        {"tool": "quote_price", "args": {"text": "Hello Lena,\n\nThe pilot is now USD 1,700. Shall we go ahead?\n\nSamuel"}}]} if a == "prospect" else nothing(a, p))
    ex.receive("no", "owner_decision", LATER, {"approval": again["id"], "approved": False, "by": "samuel", "note": "tell them first"}, LATER)
    ex.run_pending(LATER)
    ex.run_pending(LATER)
    [offer] = store.approvals_waiting()
    assert "USD 1,700" in json.loads(offer["proposal"])["text"]
    say_yes(ex, offer["id"], LATER + timedelta(hours=1), "dec-2")
    assert svc.calls == 1 and "1,700" in store.messages_to_team(TEAM)[-1]
    ex.model = ScriptedModel(lambda a, p: order(a, p) if a == "pilot" else {"reason": "yes", "calls": [{"tool": "propose_pilot", "args": {}}]})
    t = LATER + timedelta(hours=2)
    reply(ex, "m-yes", "Fine, please go ahead with the pilot.", t)
    for n in range(4):
        ex.run_pending(t + timedelta(hours=n))
        for w in store.approvals_waiting():
            assert "last price they were told" not in w["reasons"]
            say_yes(ex, w["id"], t + timedelta(hours=n), f"y{n}")
    assert svc.calls == 2 and store.prospect(TEAM)["stage"] == "pilot_ordered" and "USD 1,700" in list(svc.done.values())[-1]["request_text"]


def test_the_owner_is_warned_only_when_they_heard_another_price(regdir):
    def reasons(*said):
        ex, store, *_ = queued(regdir)
        for n, m in enumerate(said):
            store.record_message("out", LENA, (NOW + timedelta(minutes=n)).isoformat(), m, prospect_id=TEAM)
        a = json.loads(store.approvals_waiting()[0]["proposal"])
        return " ".join(ex.policy.decide(Action(**a), LATER).reasons)
    assert "last price they were told" not in reasons("The pilot is USD 1,500.")
    assert "last price they were told is 1,200" in reasons("The pilot is USD 1,200.")
    assert "last price they were told" not in reasons("The pilot is USD 1,200.", "It is now USD 1,500.", "Shall we start?")
    assert "last price they were told is 1,200" in reasons("The pilot is USD 1,500.", "I can say USD 1,200.")


# ---- they said stop, or no ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("words", ["Please stop contacting us, remove us from your list.", "unsubscribe"])
def test_no_order_after_an_opt_out(words):
    ex, store, mem, svc, ap = queued()
    reply(ex, "m-1", words, LATER)
    say_yes(ex, ap, LATER + timedelta(hours=1))
    assert svc.calls == 0 and store.approval(ap)["state"] == "stale" and store.prospect(TEAM)["stage"] == "opted_out"
    assert not store.approvals_waiting() and "was NOT placed" in notices(mem)


def test_no_order_after_a_no_and_a_new_yes_makes_a_new_order():
    ex, store, mem, svc, ap = queued()
    ex.model = ScriptedModel(lambda a, p: {"reason": "r", "calls": [{"tool": "record_decline", "args": {"reason": "changed their mind"}}]})
    reply(ex, "m-1", "Sorry, this is not for us.", LATER)
    ex.run_pending(LATER)
    say_yes(ex, ap, LATER + timedelta(hours=1))
    assert svc.calls == 0 and store.prospect(TEAM)["stage"] == "declined" and "was NOT placed" in notices(mem)
    # Days later they say yes after all: the order is written again, waits again, and is placed once.
    t = NOW + timedelta(days=2)
    store.add_event(f"task:pilot:pilot:{TEAM}", "task", NOW.isoformat(), {}, NOW.isoformat())   # the first task, long done
    store.event_done(f"task:pilot:pilot:{TEAM}")
    ex.model = ScriptedModel(lambda a, p: order(a, p) if a == "pilot" else {"reason": "yes", "calls": [{"tool": "propose_pilot", "args": {}}]})
    reply(ex, "m-2", "We talked again. Please go ahead with the pilot.", t)
    ex.run_pending(t)
    for n in range(4):
        for w in store.approvals_waiting():
            say_yes(ex, w["id"], t + timedelta(hours=n + 1), f"yes-{n}-{w['id']}")
        ex.run_pending(t + timedelta(hours=n + 1))
    assert svc.calls == 1 and store.prospect(TEAM)["stage"] == "pilot_ordered"


def test_their_cancellation_reaches_the_owner_even_when_the_agent_misses_it():
    ex, store, mem, svc, ap = queued()
    reply(ex, "m-1", "Hello. We changed our mind, please cancel the pilot.", LATER)
    ex.run_pending(LATER)                       # the agent did nothing with it
    say_yes(ex, ap, LATER)
    [again] = store.approvals_waiting()
    assert svc.calls == 0 and "changed our mind" in again["reasons"] and store.approval(ap)["state"] == "stale"
    say_yes(ex, again["id"], LATER + timedelta(hours=1), "dec-2")     # the owner read their words and still says yes
    assert svc.calls == 1


@pytest.mark.parametrize("later,warned", [(None, True), ("Sorry for the back and forth: yes, go ahead with the pilot.", False)])
def test_an_order_written_after_the_cancellation_says_so(later, warned):
    """The yes, then the no, and only then the order was written: the owner saw nothing of the no (D105, fixed in D109)."""
    ex, store, mem, svc, model = build(order)
    resolvers(ex)
    store.set_stage(TEAM, "pilot_proposed", NOW.isoformat())
    for n, text in enumerate(x for x in ("Yes, go ahead with the pilot.", "Sorry, we changed our mind. Please cancel the pilot.", later) if x):
        store.record_message("in", LENA, (NOW + timedelta(minutes=n)).isoformat(), text, prospect_id=TEAM)
    ex.step("pilot", "t-1", "task", {"task": "pilot", "prospect": TEAM, "product": "delivery-harness"}, LATER)
    [ap] = store.approvals_waiting()
    assert ("TOOK THEIR YES BACK" in ap["reasons"]) is warned and ("changed our mind" in ap["reasons"]) is warned
    say_yes(ex, ap["id"], LATER + timedelta(hours=1))
    assert svc.calls == 1       # the owner has read their words and decides


def test_a_friendly_message_does_not_hold_the_order():
    ex, store, mem, svc, ap = queued()
    reply(ex, "m-1", "Thanks, we look forward to it! Is there a way to cancel if our budget changes?", LATER)
    ex.run_pending(LATER)
    say_yes(ex, ap, LATER)
    assert svc.calls == 1


def test_a_pause_does_not_lose_the_order():
    ex, store, mem, svc, ap = queued()
    store.hold_contact(TEAM, "paused", LATER.isoformat(), "m-1")
    say_yes(ex, ap)
    assert svc.calls == 0 and not store.approvals_waiting()
    ex._decide_paused({"prospect": TEAM, "to": LENA}, True, "ap:contact", LATER)
    [again] = store.approvals_waiting()
    say_yes(ex, again["id"], LATER + timedelta(hours=1), "dec-2")
    assert svc.calls == 1


@pytest.mark.parametrize("words", ["Please cancel the pilot.", "We have decided against the pilot.", "Could you please cancel our order?", "We changed our mind.",
                                   "We won't go ahead for now.", "Please put the pilot on hold.", "We are no longer going ahead.", "Let's hold off on the pilot, our CTO left.",
                                   "We decided not to start.", "The pilot is off, sorry.", "Unfortunately we have to cancel.", "Let's not do the pilot after all.",
                                   "We're going with another company.", "I would like to cancel."])
def test_words_that_take_a_yes_back(words):
    assert guard.calls_off("Hi Samuel,\n" + words)


@pytest.mark.parametrize("words", ["Yes, go ahead with the pilot.", "What happens if we cancel the pilot?", "Please cancel the call on Tuesday, the pilot is enough.",
                                   "Can we move the start to Monday?", "Great, no need to stop by.", "We don't want to cancel anything, just checking.",
                                   "Do we put the invoice on your name?", "Please do not start before Monday.", "One of the changes is to stop the double emails.",
                                   "The first change: customers cannot cancel an order in our shop.", "One change: let users cancel their booking.",
                                   "We need to pause for the holidays, so start on 4 January.", "We have to cancel the call, sorry. The pilot stays.", "Have you chosen another day?",
                                   "Do not start the pilot before we send the list.", "We'd like to cancel the old tool once the pilot works."])
def test_ordinary_words_do_not_take_a_yes_back(words):
    assert guard.calls_off(words) is None


# ---- the process dies between the owner's yes and the end ---------------------------------------------------------
MAIL = "Thank you Lena, Samuel will look into it."


def restart(db, svc, script=nothing):
    """A new process on the same file."""
    store, reg = Store(db), registry.load()
    mem = Memory(store)
    ex = Executor(reg, store, mem, Assembler(reg, store, mem), Policy(reg, store),
                  Outbox(store, {k: svc for k in ("send_message", "book_call", "submit_order")}), ScriptedModel(script), start=START)
    resolvers(ex)
    return ex, store, mem


def waiting_reply(db, svc):
    ex, store, mem, svc, model = build(lambda a, p: {"reason": "r", "calls": [{"tool": "send_reply", "args": {"text": MAIL, "template": "reply-v1"}}]},
                                       db=db, service=svc)
    reply(ex, "m-1", "Tell me more.")
    ex.run_pending(NOW)
    [ap] = store.approvals_waiting()
    return ex, store, ap["id"]


def dies(*a, **k):
    raise Crash()


def dies_after(f):
    def g(*a, **k):
        f(*a, **k)
        raise Crash()
    return g


MOMENTS = {
    "before the yes is saved": lambda ex, s: setattr(s, "decide_approval", dies),
    "right after the yes": lambda ex, s: setattr(s, "decide_approval", dies_after(s.decide_approval)),
    "before the claim": lambda ex, s: setattr(s, "outbox_claim", dies),
    "after the claim": lambda ex, s: setattr(s, "outbox_claim", dies_after(s.outbox_claim)),
    "before the service": lambda ex, s: setattr(s, "outbox_attempt", dies_after(s.outbox_attempt)),
    "after the service": lambda ex, s: setattr(ex.outbox, "_after_perform", dies),
    "after it is marked done": lambda ex, s: setattr(s, "outbox_done", dies_after(s.outbox_done)),
    "during the effects": lambda ex, s: setattr(ex, "_effects", dies_after(ex._effects)),
    "before the trace": lambda ex, s: setattr(s, "add_trace", dies),
    "before the event is closed": lambda ex, s: setattr(s, "event_done", dies),
}


@pytest.mark.parametrize("recover_first", [True, False])
@pytest.mark.parametrize("what", ["order", "reply"])
@pytest.mark.parametrize("moment", MOMENTS)
def test_an_approved_action_happens_exactly_once_whenever_the_process_dies(tmp_path, moment, what, recover_first):
    db, svc = str(tmp_path / "s.sqlite"), FakeService()
    ex, store, ap = (lambda q: (q[0], q[1], q[4]))(queued(db=db, service=svc)) if what == "order" else waiting_reply(db, svc)
    ex.receive("dec", "owner_decision", LATER, {"approval": ap, "approved": True, "by": "samuel"}, LATER)
    MOMENTS[moment](ex, store)
    with pytest.raises(Crash):
        ex.run_pending(LATER)
    store.close()
    ex, store, mem = restart(db, svc)
    for h in range(1, 4):
        for go in ((ex.recover, ex.run_pending) if recover_first else (ex.run_pending, ex.recover)):
            go(LATER + timedelta(hours=h))
    assert svc.calls == 1 and store.approval(ap)["state"] == "approved"
    told = [a for t in store.traces() if t["agent_id"] == "owner" for a in t["actions"]]
    assert all(a["tier"] == "wait_for_approval" and a["approved_by_owner"] for a in told)      # never shown as done without the owner
    if what == "order":
        assert store.prospect(TEAM)["stage"] == "pilot_ordered" and store.prospect(TEAM)["order_state"] == "placed"
    else:
        assert sum(m["body"] == MAIL for m in store.messages_with(LENA)) == 1


@pytest.mark.parametrize("what", ["order", "reply"])
@pytest.mark.parametrize("moment", ["right after the yes", "after the claim"])
def test_a_stop_during_the_outage_still_counts(tmp_path, moment, what):
    db, svc = str(tmp_path / "s.sqlite"), FakeService()
    ex, store, ap = (lambda q: (q[0], q[1], q[4]))(queued(db=db, service=svc)) if what == "order" else waiting_reply(db, svc)
    ex.receive("dec", "owner_decision", LATER, {"approval": ap, "approved": True, "by": "samuel"}, LATER)
    MOMENTS[moment](ex, store)
    with pytest.raises(Crash):
        ex.run_pending(LATER)
    store.close()
    ex, store, mem = restart(db, svc)
    reply(ex, "m-stop", "Please stop contacting us, remove us from your list.", LATER + timedelta(minutes=5))
    for h in range(1, 4):
        ex.recover(LATER + timedelta(hours=h))
        ex.run_pending(LATER + timedelta(hours=h))
    assert svc.calls == 0 and store.prospect(TEAM)["stage"] == "opted_out"
    assert what == "reply" or "was NOT placed" in notices(mem)


@pytest.mark.parametrize("recover_first", [True, False])
@pytest.mark.parametrize("moment", ["after the service", "after it is marked done", "before the trace"])
def test_an_order_that_was_placed_before_the_crash_is_never_called_not_placed(tmp_path, moment, recover_first):
    db, svc = str(tmp_path / "s.sqlite"), FakeService()
    ex, store, mem, svc, ap = queued(db=db, service=svc)
    ex.receive("dec", "owner_decision", LATER, {"approval": ap, "approved": True, "by": "samuel"}, LATER)
    MOMENTS[moment](ex, store)
    with pytest.raises(Crash):
        ex.run_pending(LATER)
    store.close()
    ex, store, mem = restart(db, svc)
    reply(ex, "m-stop", "Please stop contacting us, remove us from your list.", LATER + timedelta(minutes=5))
    for go in ((ex.recover, ex.run_pending) if recover_first else (ex.run_pending, ex.recover)):
        go(LATER + timedelta(hours=1))
    assert svc.calls == 1 and store.prospect(TEAM)["order_state"] == "placed" and store.approval(ap)["state"] == "approved"
    assert "NOT placed" not in notices(mem) and not store.approvals_waiting()


def test_a_price_change_during_the_outage_brings_the_order_back(tmp_path, regdir):
    svc = FakeService()
    ex, store, mem, svc, ap = queued(regdir, service=svc)
    ex.receive("dec", "owner_decision", LATER, {"approval": ap, "approved": True, "by": "samuel"}, LATER)
    claim = store.outbox_claim
    store.outbox_claim = dies_after(claim)
    with pytest.raises(Crash):
        ex.run_pending(LATER)
    store.outbox_claim = claim
    change(ex, store, regdir, False, price=1700)
    ex.recover(LATER)
    ex.run_pending(LATER)
    [again] = store.approvals_waiting()
    assert svc.calls == 0 and "USD 1,700" in text_of(again)
    say_yes(ex, again["id"], LATER + timedelta(hours=1), "dec-2")
    assert svc.calls == 1


def test_a_second_decision_after_the_first_is_finished_changes_nothing():
    ex, store, mem, svc, ap = queued()
    say_yes(ex, ap)
    store.db.execute("UPDATE events SET state='new' WHERE id='dec'")     # the same event once more, after it was finished
    assert ex.run_pending(LATER)[0]["outcome"] == "approval already approved" and svc.calls == 1


@pytest.mark.parametrize("learns", [True, False])
def test_an_agreed_pilot_is_never_lost_when_the_model_orders_nothing(learns):
    """D106: in the first real run on LangGraph the pilot agent wrote "I need the run_id" and made no call. The order was lost in silence."""
    ex, store, mem, svc, model = build(lambda a, p: order(a, p) if learns and "no call orders it" in p else nothing(a, p))
    resolvers(ex)
    store.set_stage(TEAM, "pilot_proposed", NOW.isoformat())
    ex.step("pilot", "t-1", "task", {"task": "pilot", "prospect": TEAM, "product": "delivery-harness"}, NOW)
    assert model.calls == 2                                                     # asked once more, never in a circle
    waits = [json.loads(a["proposal"])["tool"] for a in store.approvals_waiting()]
    assert waits == (["submit_order"] if learns else []) and ("no call orders it" in notices(mem)) is not learns


def test_a_pilot_agent_that_rightly_orders_nothing_is_not_pushed_to_order():
    """D106: yes, then "please cancel the pilot", and the stage still says agreed. The model is not asked again: the owner is told."""
    asked = []
    ex, store, mem, svc, model = build(lambda a, p: (asked.append(p), nothing(a, p))[1])
    resolvers(ex)
    store.set_stage(TEAM, "pilot_proposed", NOW.isoformat())
    store.record_message("in", LENA, NOW.isoformat(), "Please cancel the pilot.", prospect_id=TEAM)
    ex.step("pilot", "t-1", "task", {"task": "pilot", "prospect": TEAM, "product": "delivery-harness"}, NOW)
    assert len(asked) == 1
    assert not store.approvals_waiting() and "cancel the pilot" in notices(mem)
