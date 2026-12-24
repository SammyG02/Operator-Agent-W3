"""The owner's brief becomes entries only where the brief itself says so (D84)."""

import copy
import json
from datetime import datetime, timezone

import pytest
import yaml

from fake_simhours import BRIEF, RECORDS, Agents
from opagent import briefing, registry
from opagent.policy import Action, Policy
from opagent.registry import DEFAULT_REGISTRY_DIR
from opagent.session import briefing_tools
from opagent.store import Store
from opagent.world import World, when

NOW = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
DEFAULTS = yaml.safe_load((DEFAULT_REGISTRY_DIR / "simhours.yaml").read_text())["defaults"]


def make(tmp_path, records=RECORDS, version=1):
    good, _ = briefing.check(records, BRIEF)
    (tmp_path / "brief.md").write_text(BRIEF)
    return briefing.write(tmp_path, good, owner_name="Marta Lindqvist", goal={"text": "Book calls"}, defaults=DEFAULTS, at=NOW,
                          version=version, why="test", addresses={"Jonas Berg": "jonas@tidewell.example"})


def test_a_price_or_claim_the_brief_does_not_state_is_left_out():
    b = copy.deepcopy(RECORDS)
    b["products"][0]["price"] = {"amount": 700, "quote": "The audit costs USD 900."}
    b["products"][0]["pilot_price"]["quote"] = "A pilot costs USD 1,200."
    b["products"][0]["claims"].append("It raises sales by 20%.")
    good, bad = briefing.check(b, BRIEF)
    p = good["products"][0]
    assert "price" not in p and "pilot_price" not in p and len(p["claims"]) == 1 and len(bad) == 4


def test_without_a_proven_price_no_product_goes_live(tmp_path):
    b = copy.deepcopy(RECORDS)
    b["products"][0]["price"]["amount"] = b["products"][0]["pilot_price"]["amount"] = 1
    assert make(tmp_path, b).products == {}


def test_a_faulty_answer_is_asked_again_once():
    wrong = copy.deepcopy(RECORDS)
    wrong["products"][0]["price"]["amount"] = 700
    m = Agents([wrong, RECORDS])
    good, bad = briefing.read(m, BRIEF, briefing_tools())
    assert bad == [] and good["products"][0]["price"]["amount"] == 900 and len(m.asked) == 2 and "700" in m.asked[1][1]


def test_the_entries_pass_our_schemas_and_our_own_stay_untouched(tmp_path):
    reg = make(tmp_path)
    assert list(reg.products) == ["checkout-audit"] and reg.owners["samuel"].data["name"] == "Marta Lindqvist"
    assert "Samuel" not in json.dumps(reg.owners["samuel"].data["template_wording"])
    assert not registry.load(DEFAULT_REGISTRY_DIR).errors


def test_another_owners_messages_carry_none_of_our_own_words(tmp_path):
    """D94: follow-ups go out without approval, and "a paid pilot on your backlog" means nothing to a spice shop."""
    reg = make(tmp_path)
    wording = reg.owners["samuel"].data["template_wording"]
    assert wording["followup-v1"] and len(wording["followup-v1"]) == 2      # a first and a last follow-up are left
    assert "backlog" not in json.dumps(wording) and "Samuel" not in json.dumps(wording)
    p = reg.runnable_agents()["prospect"].data
    assert "I'm Marta's AI assistant" in p["guidance"] and "Samuel" not in p["guidance"] and "backlog" not in p["guidance"]
    assert "small changes" not in p["guidance"]        # D109: a customer of invoice checks was asked which small changes to start with
    skills = "".join(f.read_text().partition("\nlineage:")[0] for f in (tmp_path / "registries-v1" / "skills").glob("*.yaml"))
    assert "himself" not in p["guidance"] + skills and "Samuel" not in skills


def test_replies_go_alone_only_when_the_brief_lists_what_waits_and_prices_still_wait(tmp_path):
    reg = make(tmp_path)
    store = Store()
    store.upsert_prospect("p-1", "Fennel", NOW.isoformat(), contact="ada@fennel.example", stage="replied", product="checkout-audit")
    pol = Policy(reg, store)

    def tier(text, **kw):
        return pol.decide(Action(tool="send_reply", agent="prospect", product="checkout-audit", prospect="p-1", to="ada@fennel.example",
                                 text=text, template="reply-v1", source_is_prospect_text=True, **kw), NOW).tier
    assert tier("Thank you, we can look at that together.") == "act_and_tell"
    assert tier("It costs USD 900.") == "wait_for_approval"
    assert tier("We can give you a discount.") == "wait_for_approval"
    assert tier("Thank you.", suspicious=True) == "wait_for_approval"
    assert tier("It costs USD 500.") == "never"


@pytest.mark.parametrize("quote", ["Every message waits for my approval.", None])
def test_replies_wait_when_the_brief_says_everything_does_or_says_nothing(tmp_path, quote):
    b = copy.deepcopy(RECORDS)
    b["needs_approval"] = [{"action": "other", "quote": quote}] if quote else []
    good, _ = briefing.check(b, BRIEF + (quote or ""))
    (tmp_path / "brief.md").write_text(BRIEF)
    reg = briefing.write(tmp_path, good, owner_name="Marta", goal={}, defaults=DEFAULTS, at=NOW, version=1, why="t", addresses={})
    assert reg.owners["samuel"].data["sends_alone"] == []


def test_a_plain_price_change_is_applied_by_code_and_an_unclear_one_is_not():
    new = briefing.replace_price(RECORDS, {}, "Pilots go from USD 1,200 to USD 1,500 today.")
    assert new["products"][0]["pilot_price"]["amount"] == 1500 and new["products"][0]["price"]["amount"] == 900
    assert briefing.replace_price(RECORDS, {"old_price": 900, "new_price": 950}, "x")["products"][0]["price"]["amount"] == 950
    assert briefing.replace_price(RECORDS, {}, "We raise prices a bit.") is None
    assert briefing.replace_price(RECORDS, {}, "The price goes from USD 777 to USD 800.") is None


def test_times_and_arguments_fit_what_the_world_uses():
    assert when("2027-01-06 09:00 UTC") == when("2027-01-06T09:00:00Z") and when("soon") is None
    assert World._as({"type": "array"}, "x") == ["x"] and World._as({"type": "string"}, 5) == "5"


def test_a_changed_price_changes_in_the_sentences_that_name_it():
    """D108: an order was placed that said "USD 280. A pilot is two visits for USD 240, paid up front"."""
    b = {"products": [{"name": "Service", "price": {"amount": 150}, "pilot_price": {"amount": 240}, "pitch": "From $150 a visit.",
                       "pilot_terms": "A pilot is two visits for USD 240, paid up front; a visit missed costs USD 20 within 240 minutes."}]}
    p = briefing.replace_price(b, {}, "The pilot price goes from USD 240 to USD 1,280 from now on.")["products"][0]
    assert p["pilot_terms"] == "A pilot is two visits for USD 1,280, paid up front; a visit missed costs USD 20 within 240 minutes."
    assert p["pitch"] == "From $150 a visit." and "240" in b["products"][0]["pilot_terms"]
    read_by_the_model = {"products": [{**b["products"][0], "price": {"amount": 175.5}}]}
    assert briefing.move_sentences(b, read_by_the_model)["products"][0]["pitch"] == "From $175.50 a visit."
