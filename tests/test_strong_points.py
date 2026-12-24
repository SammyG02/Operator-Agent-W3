"""D97: strong points open a conversation, test results are for people who ask, and nobody pays without hearing the main limit once."""

import pytest
import yaml

from opagent.policy import Action
from test_executor import LENA, NOW, build
from test_talk import TEAM

ENTRY = yaml.safe_load(open("registries/products/delivery-harness.yaml"))
MUST = ENTRY["offer"]["pilot"]["tell_first"]
PRICE = "Hello Lena,\n\nThe pilot is 5 accepted changes for USD 1,500. Would you like to go ahead?\n\nSamuel"


def step(calls, type_="reply_received", **data):
    """One step of the prospect agent; returns the parts, its actions and every prompt."""
    prompts = []

    def script(agent, prompt):
        prompts.append(prompt)
        return {"reason": "r", "calls": calls}
    ex, store, mem, svc, model = build(script)
    ex.receive("e1", type_, NOW, {"prospect": TEAM, "product": "delivery-harness", "agent": "prospect", **data}, NOW)
    acts = [a for o in ex.run_pending(NOW) for a in o.get("actions", [])]
    return ex, store, acts, prompts


def message(tool, text, claims=()):
    return [{"tool": tool, "args": {"text": text, "claims": list(claims), "template": "first-v1" if tool == "send_first_message" else "reply-v1"}}]


def test_the_pilot_offer_carries_the_limit_once_and_not_as_its_main_point():
    ex, store, acts, _ = step(message("quote_price", PRICE), "task", task="pilot_offer")
    text = acts[0]["args"]["text"]
    assert text.count(MUST) == 1 and text.index("USD 1,500") < text.index(MUST) < text.index("Would you like to go ahead?")
    assert text.endswith("Samuel")
    assert ex._tell_first(text, "delivery-harness", TEAM) == text
    store.record_message("out", LENA, NOW.isoformat(), text, prospect_id=TEAM)
    assert ex._tell_first(PRICE, "delivery-harness", TEAM) == PRICE  # told once is enough


@pytest.mark.parametrize("text", ["Hi Lena,\n\nThe pilot is USD 1,500.\n\nShall we start?\n\nSamuel", "The pilot is USD 1,500. Shall we start?",
                                  "Hi Lena,\n\nThe pilot is USD 1,500.\n\nSamuel", "The pilot is USD 1,500."])
def test_nothing_is_lost_from_the_offer_whatever_its_shape(text):
    out = build(lambda a, p: {"reason": "r", "calls": []})[0]._tell_first(text, "delivery-harness", TEAM)
    assert out.replace(MUST, "").split() == text.split() and out.count(MUST) == 1
    assert "?" not in text or out.index(MUST) < out.index("Shall we start?")


def test_a_price_given_because_they_asked_does_not_carry_it():
    _, _, acts, _ = step(message("quote_price", PRICE), **{"from": LENA, "text": "What does a pilot cost?"})
    assert MUST not in acts[0]["args"]["text"]


@pytest.mark.parametrize("tool", ["propose_pilot", "submit_order"])
def test_no_pilot_without_the_owner_when_they_were_not_told(tool):
    ex, store, *_ = build(lambda a, p: {"reason": "r", "calls": []})
    ask = lambda: ex.policy.decide(Action(tool=tool, agent="prospect" if tool == "propose_pilot" else "pilot", prospect=TEAM, product="delivery-harness"), NOW)
    assert any("not told yet" in r for r in ask().reasons) and ask().tier != "act_and_tell"
    store.record_message("out", LENA, NOW.isoformat(), f"Hello,\n\n{MUST}\n\nSamuel", prospect_id=TEAM)
    assert not any("not told yet" in r for r in ask().reasons)


def test_a_first_message_opens_with_a_strong_point_not_a_test_score():
    score = "Hello Lena,\n\nIn its best graded run, on its backup app, the harness scored 96 out of 100.\n\nSamuel"
    _, _, _, prompts = step(message("send_first_message", score, ["larkspur-96"]), "task", task="first_message")
    assert "Strong points for a first message: money-in-code, rules-have-sources." in prompts[0]
    assert "open with a strong point instead" in prompts[1]


def test_the_score_is_never_given_without_the_other_half():
    half, ask = "It scored 96 out of 100 in its best graded run.", {"from": LENA, "text": "Has it been tested?"}
    _, _, acts, prompts = step(message("send_reply", half, ["larkspur-96"]), **ask)
    assert "only half true" in prompts[1] and any("without saying 'backup app'" in r for r in acts[0]["reasons"])
    _, _, acts, prompts = step(message("send_reply", half + " That run was served by its backup app.", ["larkspur-96"]), **ask)
    assert len(prompts) == 1 and not any("without saying" in r for r in acts[0]["reasons"])


def test_no_test_client_is_named_to_a_customer():
    said = " ".join([*(c["text"] for c in ENTRY["claims"]), *(x["text"] for x in ENTRY["limits"]), *(o["answer"] for o in ENTRY["objections"])])
    assert "Larkspur" not in said and "Halden" not in said
