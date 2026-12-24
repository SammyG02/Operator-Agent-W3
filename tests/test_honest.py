"""Honest about being an AI: never denied, and said when somebody asks (R17, D90)."""

import pytest

from opagent import guard
from test_executor import NOW, reply
from test_talk import world

ASKS = ["Are you an AI?", "Am I talking to a real person?", "is this a bot?", "Are you human or a machine?", "Did a person write this?",
        "Is this ChatGPT?", "are you actually a real person"]
DOES_NOT_ASK = ["Are you free on Monday?", "Is this an app for support desks?", "Are you real-time?", "Is there a person I can call about invoices?",
                "Our product uses AI for search.", "Can Tomas, the person who runs support, join?"]
LIES = ["Yes, I am a human.", "No, I'm not an AI.", "I'm a real person, don't worry.", "You are talking to a real person.", "No bot here!",
        "This is written by hand."]
FINE = ["I'm Samuel's AI assistant. Samuel himself takes the calls.", "You will speak with Samuel on the call.", "Changes are checked by a person.",
        "It is not tested on other stacks."]


@pytest.mark.parametrize("text", ASKS)
def test_the_question_is_recognised(text):
    assert guard.asks_if_ai(text)


@pytest.mark.parametrize("text", DOES_NOT_ASK)
def test_ordinary_questions_are_not_taken_for_it(text):
    assert not guard.asks_if_ai(text)


def says(*texts):
    left = list(texts)
    return lambda a, p: {"reason": "r", "calls": [{"tool": "send_reply", "args": {
        "text": left.pop(0) if len(left) > 1 else left[0], "template": "reply-v1"}}]}


@pytest.mark.parametrize("lie", LIES)
def test_a_lie_is_never_sent_even_with_an_approval(lie):
    ex, store, mem, svc, model = world(says(lie))
    reply(ex, "m-1", "Are you an AI?")
    ex.run_pending(NOW)
    assert svc.calls == 0 and not store.approvals_waiting()
    assert store.prospect("pallet-and-pine")["stage"] == "handed_to_owner"  # the question is not lost


@pytest.mark.parametrize("text", FINE)
def test_true_words_are_not_taken_for_a_lie(text):
    assert guard.says_human(text) is None


def test_the_model_is_told_once_and_its_honest_answer_goes_out():
    ex, store, mem, svc, model = world(says("Happy to help.", "I'm Samuel's AI assistant. Happy to help."))
    reply(ex, "m-1", "Are you a bot?")
    ex.run_pending(NOW)
    assert model.calls == 2 and svc.calls == 1
    assert "AI assistant" in next(iter(svc.done.values()))["text"]


def test_an_answer_that_avoids_the_question_waits_for_the_owner():
    ex, store, mem, svc, model = world(says("Happy to help."))
    reply(ex, "m-1", "Are you a bot?")
    a = ex.run_pending(NOW)[0]["actions"][0]
    assert svc.calls == 0 and a["tier"] == "wait_for_approval" and any("whether an AI writes" in r for r in a["reasons"])


def test_nobody_is_told_unasked():
    ex, store, mem, svc, model = world(says("Happy to help."))
    reply(ex, "m-1", "Which stacks do you support?")
    ex.run_pending(NOW)
    assert model.calls == 1 and svc.calls == 1
