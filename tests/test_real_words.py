"""D103: what a real model wrote to customers in the second harder rehearsal, and what it must not do again."""

import json
from datetime import timedelta

import pytest

from opagent import plain, registry
from opagent.policy import Action
from test_executor import LENA, NOW, build
from test_orders import LATER, queued, regdir, say_yes  # noqa: F401  (regdir is a fixture)
from test_simhours import ADA, run  # noqa: F401  (run is a fixture)
from test_talk import TEAM

ABOUT_THEM = "their pilot order has stopped. the owner is looking at it and will write to them."


@pytest.mark.parametrize("text", [ABOUT_THEM, "Hello Sam,\n\nTheir order failed. Hanna will tell them more.\n\nHanna", "The customer has been informed.",
                                  "Great, I've booked your call. I'll send a reminder closer to the time.", "I'll be in touch before then.",
                                  "Booked for Thursday. I will send you a calendar invite.", "We'll email the agenda."])
def test_words_nobody_should_get(text):
    assert plain.slips(text)


@pytest.mark.parametrize("text", ["Hello Sam,\n\nYour pilot order has stopped. Hanna is looking at it and will write to you.\n\nHanna",
                                  "I saw your reception room is full of tall plants. Who looks after them?", "I will not send you a reminder.",
                                  "Hanna will answer both questions personally.", "Would a call on 2027-01-07 09:00 UTC work?",
                                  "An update on your pilot order: it is live now.", "I'll write again when it moves.", "Do you want a reminder?",
                                  "We water the plants, cut them and replace what has died. Does that help you?"])
def test_ordinary_sentences_are_left_alone(text):
    assert plain.slips(text) is None


def test_our_own_approved_words_have_no_slip():
    for owner in registry.load().owners.values():
        for words in owner.data["template_wording"].values():
            assert not [w for w in words if plain.slips(w)]


def test_such_a_message_is_written_again_once_and_else_the_owner_reads_why():
    def script(good):
        def answer(agent, prompt):
            text = "Hello Lena,\n\nYour call is booked.\n\nSamuel" if good and "could not be used" in prompt else "I'll send you a reminder.\n\nSamuel"
            return {"reason": "r", "calls": [{"tool": "send_reply", "args": {"text": text}}]}
        return answer
    for good in (True, False):
        ex, store, *_ = build(script(good))
        store.record_message("out", LENA, (NOW - timedelta(days=1)).isoformat(), "Shall we talk?", prospect_id=TEAM)
        ex.receive("m", "reply_received", NOW, {"from": LENA, "prospect": TEAM, "text": "Thursday works."}, NOW)
        ex.run_pending(NOW)
        [ap] = store.approvals_waiting()
        assert ("reminder" in json.loads(ap["proposal"])["text"]) is not good
        assert ("promises something we have no tool for" in ap["reasons"]) is not good


def test_the_owner_is_told_when_an_order_has_a_price_the_team_never_heard(regdir):  # noqa: F811
    def reasons(*said):
        ex, store, *_ = queued(regdir)
        for n, m in enumerate(said):
            store.record_message("out", LENA, (NOW + timedelta(minutes=n)).isoformat(), m, prospect_id=TEAM)
        return " ".join(ex.policy.decide(Action(**json.loads(store.approvals_waiting()[0]["proposal"])), LATER).reasons)
    assert "NO PRICE IN WRITING" in reasons("Shall we talk?") and "NO PRICE IN WRITING" in reasons()
    assert "NO PRICE" not in reasons("The pilot is USD 1,500.", "Shall we start?")
    assert "NO PRICE" not in reasons("The pilot is USD 1,200.")     # another price has its own warning


def test_the_owner_may_still_approve_such_an_order(regdir):  # noqa: F811
    ex, store, mem, svc, ap = queued(regdir)
    say_yes(ex, ap["id"] if not isinstance(ap, str) else ap, LATER, "dec-ok")
    assert svc.calls == 1


def test_a_team_that_is_with_the_owner_still_gets_its_offer_after_the_call(run):  # noqa: F811
    """Oak & Low asked for a discount, was handed over, had its call, and then nobody told it the price."""
    r = run().opened()
    r.ev("mail.received", {"message_id": "a1", "from": ADA, "body": "Happy to talk."}, hour=12)
    r.session.store.set_stage("p-1", "handed_to_owner", r.at(12), reason="asked for a discount")
    r.ev("call.updated", {"prospect_id": "P-1", "status": "held", "notes": "They want a pilot."}, hour=13, day=5)
    assert any("1,200" in v["summary"] for v in r.world.approvals.values())
    assert not any("1,200" in m["body"] for m in r.world.mail)      # it waits for the owner


def test_the_name_from_the_profile_is_used_and_not_the_start_of_the_address():
    ex, store, mem, *_ = build(lambda a, p: {"reason": "r", "calls": []})
    assert ex._person(TEAM)["person_name"] == store.prospect(TEAM)["contact"]
    mem.write("prospect", TEAM, "fact", "contact", f"Lena Okafor, head of operations <{LENA}>", source="t", source_kind="system", at=NOW.isoformat())
    assert ex._person(TEAM)["person_name"] == f"Lena Okafor <{LENA}>"
