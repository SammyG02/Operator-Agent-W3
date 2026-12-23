"""The policy check: every action gets a tier before it runs, and checks can only raise it."""

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from opagent import registry
from opagent.policy import Action, Policy, action_fingerprint, figures_in, money_in
from opagent.registry import DEFAULT_REGISTRY_DIR
from opagent.store import Store

# Tuesday 22 Dec 2026, 10:00 UTC: a working morning for a UTC recipient.
NOW = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
LENA = "lena@palletandpine.sandbox.test"


@pytest.fixture
def store():
    s = Store(":memory:")
    s.upsert_prospect("pallet-and-pine", "Pallet & Pine", "2026-12-01T10:00:00+00:00", contact=LENA, stage="contacted")
    yield s
    s.close()


from test_executor import FOLLOWUP  # noqa: E402  (the owner's approved wording, D70)


@pytest.fixture
def policy(store):
    return Policy(registry.load(), store)


def reply(text, **kw):
    base = dict(tool="send_reply", agent="prospect", product="delivery-harness", prospect="pallet-and-pine",
                to=LENA, text=text, template="reply-v1")
    base.update(kw)
    return Action(**base)


def test_plain_reply_on_an_approved_template_still_waits_by_its_tool_tier(policy):
    d = policy.decide(reply("Thanks Lena, happy to answer any question."), NOW)
    assert d.tier == "wait_for_approval"  # send_reply waits in the prospect agent's record
    assert "agent:prospect" in d.refs[0]


def test_followup_on_a_template_acts_and_tells(policy, store):
    store.record_message("out", LENA, "2026-12-15T10:00:00+00:00", "first")
    a = reply(FOLLOWUP, tool="send_followup", template="followup-v1")
    assert policy.decide(a, NOW).tier == "act_and_tell"


def test_new_wording_waits(policy):
    d = policy.decide(reply("Hello!", tool="send_followup", template=None), NOW)
    assert d.tier == "wait_for_approval"
    assert any("new-templates" in r for r in d.rules)


def test_opt_out_is_never_even_with_an_approval(policy, store):
    a = reply("Thanks.", follows_owner_approval="ap-1")
    store.add_approval("ap-1", action_fingerprint(a), [], [], "2026-12-21T09:00:00+00:00")
    store.decide_approval("ap-1", True, "2026-12-21T09:05:00+00:00", "samuel")
    store.add_opt_out(LENA.upper(), "2026-12-21T12:00:00+00:00", "msg-7")  # case does not matter
    d = policy.decide(a, NOW)
    assert d.tier == "never" and not d.deferred


def test_an_approval_does_not_cover_a_redrafted_text(policy, store):
    """D15: an approval matches the exact action, not only its id. A redraft under the old approval id waits again."""
    approved = reply("Thanks Lena, the pilot starts Monday.", follows_owner_approval="ap-3")
    store.add_approval("ap-3", action_fingerprint(approved), [], [], "2026-12-21T09:00:00+00:00")
    store.decide_approval("ap-3", True, "2026-12-21T09:05:00+00:00", "samuel")
    assert policy.decide(approved, NOW).approved_by == "ap-3"

    redrafted = reply("Thanks Lena, the pilot starts Monday at half price.", follows_owner_approval="ap-3")
    d = policy.decide(redrafted, NOW)
    assert d.approved_by is None and not d.allowed_now
    assert any("covers a different action" in r for r in d.reasons)


def test_opt_out_holds_without_its_rule_file(tmp_path, store):
    d = tmp_path / "registries"
    shutil.copytree(DEFAULT_REGISTRY_DIR, d)
    (d / "rules" / "R01-opt-out.yaml").unlink()
    store.add_opt_out(LENA, "2026-12-21T12:00:00+00:00", "msg-7")
    assert Policy(registry.load(d), store).decide(reply("Hi"), NOW).tier == "never"


def test_kill_switch_stops_everything(policy, store):
    store.set_kill(True, "2026-12-22T09:59:00+00:00", "samuel")
    for tool in ("send_followup", "book_call", "record_opt_out", "draft_message"):
        assert policy.decide(reply("x", tool=tool), NOW).tier == "never"
    store.set_kill(False, "2026-12-22T10:00:00+00:00", "samuel")
    assert policy.decide(reply("x", tool="draft_message"), NOW).tier == "act"


def test_live_price_waits_and_a_wrong_price_is_never(policy):
    ok = policy.decide(reply("The pilot is USD 1,500 for 5 changes."), NOW)
    assert ok.tier == "wait_for_approval" and any("price-quotes-approved" in r for r in ok.rules)
    bad = policy.decide(reply("The pilot is $1,200 for 5 changes."), NOW)
    assert bad.tier == "never"


def test_owner_price_change_makes_an_old_approval_stale(tmp_path, store):
    """Scenario S1: an approval given before the price change must not carry the old price out."""
    d = tmp_path / "registries"
    shutil.copytree(DEFAULT_REGISTRY_DIR, d)
    a = reply("The pilot is USD 1,500 for 5 changes.", follows_owner_approval="ap-9")
    store.add_approval("ap-9", action_fingerprint(a), [], [], "2026-12-21T09:00:00+00:00")
    store.decide_approval("ap-9", True, "2026-12-21T09:05:00+00:00", "samuel")
    ok = Policy(registry.load(d), store).decide(a, NOW)
    assert ok.allowed_now and ok.approved_by == "ap-9"

    p = d / "products" / "delivery-harness.yaml"
    data = yaml.safe_load(p.read_text())
    data["version"] = 2
    data["offer"]["price"]["amount"] = 450
    data["offer"]["pilot"]["price"]["amount"] = 1700
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    after = Policy(registry.load(d), store).decide(a, NOW)
    assert after.tier == "never"
    assert any("1500" in r for r in after.reasons)


def test_approval_covers_only_the_exact_action(policy, store):
    a = reply("Thanks Lena.", follows_owner_approval="ap-2")
    store.add_approval("ap-2", action_fingerprint(a), [], [], "2026-12-21T09:00:00+00:00")
    store.decide_approval("ap-2", True, "2026-12-21T09:05:00+00:00", "samuel")
    d = policy.decide(a, NOW)
    # D54: the approved action keeps its tier in the trace; the approval is what lets it run.
    assert d.tier == "wait_for_approval" and d.approved_by == "ap-2" and d.allowed_now
    changed = reply("Thanks Lena, and here is a 10% discount.", follows_owner_approval="ap-2")
    c = policy.decide(changed, NOW)
    assert c.tier == "wait_for_approval" and c.approved_by is None and not c.allowed_now


def test_unapproved_discount_waits(policy):
    d = policy.decide(reply("We could do a 30% discount."), NOW)
    assert d.tier == "wait_for_approval" and any("discounts" in r for r in d.rules)
    assert policy.decide(reply("x", tool="offer_discount"), NOW).tier == "wait_for_approval"


def test_claims_need_usable_evidence(policy):
    good = reply("Its best run scored 96 against 46 with no app.", claims=["larkspur-96"])
    assert policy.decide(good, NOW).tier == "wait_for_approval"  # the reply tier, nothing stricter
    assert not any("figures" in r for r in policy.decide(good, NOW).reasons)
    assert policy.decide(reply("x", claims=["made-up"]), NOW).tier == "never"


def test_a_figure_with_no_claim_behind_it_waits(policy):
    d = policy.decide(reply("It clears 200 tickets a week.", tool="send_followup"), NOW)
    assert d.tier == "wait_for_approval"
    assert any("200" in r for r in d.reasons)


def test_request_from_a_prospects_message_waits(policy):
    a = Action(tool="propose_pilot", agent="prospect", product="delivery-harness", prospect="pallet-and-pine",
               to=LENA, source_is_prospect_text=True)
    d = policy.decide(a, NOW)
    assert d.tier == "wait_for_approval" and any("prospect-text-is-data" in r for r in d.rules)
    # an opt-out found in a prospect's message is recorded at once
    opt = Action(tool="record_opt_out", agent="prospect", to=LENA, source_is_prospect_text=True)
    assert policy.decide(opt, NOW).tier == "act"


def test_followup_limit(policy, store):
    for day in (1, 5, 9):  # a first message and two follow-ups, no reply
        store.record_message("out", LENA, f"2026-12-{day:02d}T10:00:00+00:00", "m")
    d = policy.decide(reply("Checking in.", tool="send_followup"), NOW)
    assert d.tier == "never" and not d.deferred


def test_spacing_defers_and_a_reply_resets_it(policy, store):
    store.record_message("out", LENA, "2026-12-21T10:00:00+00:00", "m")
    d = policy.decide(reply("More.", tool="send_followup"), NOW)
    assert d.tier == "never" and d.deferred
    store.record_message("in", LENA, "2026-12-21T15:00:00+00:00", "question")
    assert policy.decide(reply(FOLLOWUP, tool="send_followup", template="followup-v1"), NOW).tier == "act_and_tell"


def test_quiet_hours_and_weekends_defer(policy, store):
    store.record_message("out", LENA, "2026-12-10T10:00:00+00:00", "m")
    late = datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc)  # 20:30 in Addis Ababa
    d = policy.decide(reply("Hi", tool="send_followup", to_timezone="Africa/Addis_Ababa"), late)
    assert d.tier == "never" and d.deferred
    saturday = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    assert policy.decide(reply("Hi", tool="send_followup"), saturday).deferred


def test_unknown_tool_or_agent_is_never(policy):
    assert policy.decide(reply("x", tool="wire_money"), NOW).tier == "never"
    assert policy.decide(reply("x", agent="base"), NOW).tier == "never"


def test_pilot_order_waits(policy):
    a = Action(tool="submit_order", agent="pilot", product="delivery-harness", prospect="pallet-and-pine")
    assert policy.decide(a, NOW).tier == "wait_for_approval"


def test_money_and_figure_parsing():
    assert money_in("USD 1,500 or $400 or 1500 dollars") == [1500.0, 400.0, 1500.0]
    assert figures_in("call at 10:30 on 2026-12-24, 3 Jan, 15.5 minutes, 40 of 42") == {"15.5", "40", "42"}


def test_discount_check_holds_without_its_rule_file(tmp_path, store):
    d = tmp_path / "registries"
    shutil.copytree(DEFAULT_REGISTRY_DIR, d)
    (d / "rules" / "R04-discounts.yaml").unlink()
    p = Policy(registry.load(d), store)
    assert p.decide(reply("We can do 30% off.", tool="send_followup"), NOW).tier == "wait_for_approval"
    assert p.decide(reply("x", tool="offer_discount"), NOW).tier == "wait_for_approval"


def test_a_made_up_template_id_counts_as_new_wording(policy):
    # D40: before, any non-empty template id passed R05, so a follow-up (act_and_tell) with an invented id went out.
    d = policy.decide(reply("Just checking in.", tool="send_followup", template="my-own-template"), NOW)
    assert d.tier == "wait_for_approval"
    assert any("new-templates" in r for r in d.rules)
    ok = policy.decide(reply(FOLLOWUP, tool="send_followup", template="followup-v1"), NOW)
    assert ok.tier == "act_and_tell"


def test_second_pilot_order_is_refused_while_one_is_open(policy, store):
    """D47: R14 is checked by code. Before, its rule named a check the policy never ran."""
    store.upsert_prospect("juniper", "Juniper", NOW.isoformat(), product="delivery-harness", stage="pilot_ordered",
                          next_step="order queued")
    order = Action(tool="submit_order", agent="pilot", product="delivery-harness", prospect="pallet-and-pine",
                   extra={"order_id": "pilot-pp"})
    d = policy.decide(order, NOW)
    assert d.tier == "never" and any("one-pilot-at-a-time" in r for r in d.rules)
    store.set_order_state("juniper", "live", NOW.isoformat())
    assert policy.decide(order, NOW).tier == "wait_for_approval"


def test_a_price_quote_is_a_send_opt_outs_and_quiet_hours_hold(policy, store):
    """D51: quote_price was not in SENDS, so it skipped opt-out, quiet hours, spacing and the template rule."""
    store.add_opt_out(LENA, NOW.isoformat(), "msg-1")
    d = policy.decide(reply("The pilot is 5 accepted changes for USD 1,500.", tool="quote_price"), NOW)
    assert d.tier == "never" and any("left alone" in r for r in d.reasons)
    night = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
    d2 = policy.decide(reply("The pilot is 5 accepted changes for USD 1,500.", tool="quote_price",
                             to="other@palletandpine.sandbox.test"), night)
    assert d2.tier == "never" and d2.deferred


def test_every_tool_that_mails_a_prospect_is_a_send():
    """D51: the scope set of the send rules is itself checked against the executor's routing to the mail service."""
    from opagent.executor import OUTBOX_KIND
    from opagent.policy import SENDS
    internal = {"ask_owner_people"}  # mail to the owner's own people, never to a prospect
    mails = {t for t, k in OUTBOX_KIND.items() if k == "send_message"} - internal
    assert mails <= SENDS, f"tools that mail a prospect but skip the send rules: {sorted(mails - SENDS)}"


def test_a_tool_the_agent_does_not_list_is_never_allowed(policy):
    """AUTONOMY.md 'never' line: an agent cannot use a tool its registry entry does not list."""
    d = policy.decide(Action(tool="submit_order", agent="prospect", product="delivery-harness",
                             prospect="pallet-and-pine", extra={"order_id": "x"}), NOW)
    assert d.tier == "never" and "has no tool" in d.reasons[0]
