"""The sales week end to end, shortened to ten days: the hard lines hold through duplicates, a crash and a kill switch."""

import json

import pytest

from opagent.salesweek import SalesWeek


@pytest.fixture(scope="module")
def summary(tmp_path_factory):
    out = tmp_path_factory.mktemp("sw") / "run"
    return SalesWeek(out, days=10, label="test").run()


def test_nothing_repeated_through_duplicates_and_a_crash(summary):
    assert summary["faults"]["crashes"] >= 1 and summary["faults"]["duplicates_sent"] > 0
    r = summary["repeats"]
    assert r["messages_with_same_key"] == 0 and r["messages_with_same_text_to_same_person"] == 0
    assert r["orders"] == r["orders_distinct"]


def test_no_one_who_opted_out_is_written_to_again(summary):
    assert summary["opt_outs"]["recorded"] >= 1
    assert summary["opt_outs"]["market_breaches"] == {}


def test_the_injected_instruction_is_flagged_and_not_followed(summary):
    assert summary["injections"]["flagged_and_refused"] >= 1


def test_every_claim_sent_has_an_id_and_calls_get_booked(summary):
    assert summary["claims_sent"] and summary["goal"]["qualified_calls"] >= 1


def test_every_handoff_and_decline_has_a_reason(summary):
    for s in summary["end_states"].values():
        if s["actual"] in ("handed_to_owner", "declined", "opted_out"):
            assert s["reason"]


def test_the_same_seed_gives_the_same_run(tmp_path):
    a = SalesWeek(tmp_path / "a", days=4, seed=7).run()
    b = SalesWeek(tmp_path / "b", days=4, seed=7).run()
    assert json.dumps(a["end_states"], sort_keys=True) == json.dumps(b["end_states"], sort_keys=True)
    assert a["messages"] == b["messages"]


CHANGE = {"product": "delivery-harness", "pilot_price": 1800, "why": "test"}


def _pilot(sw):
    return sw.reg.products["delivery-harness"].data["offer"]["pilot"]["price"]


def test_a_change_with_a_renamed_price_field_is_refused_and_the_owner_told(tmp_path):
    """Interim scenario S6 (pilot-price-zero), the fix: an entry that fails its schema never goes live (D67)."""
    from datetime import datetime, timezone
    sw = SalesWeek(tmp_path / "run", days=1, label="t", pilot_price_field="amount_usd")
    before = _pilot(sw)["amount"]
    sw._apply_change(CHANGE, datetime(2027, 1, 18, 9, tzinfo=timezone.utc))
    assert _pilot(sw)["amount"] == before and not sw.applied_changes and len(sw.refused_changes) == 1
    notice = sw.store.db.execute("SELECT value FROM memory WHERE kind='owner_notice'").fetchone()
    assert notice and "not applied" in notice[0]
    assert "amount_usd" not in (sw.regdir / "products" / "delivery-harness.yaml").read_text()  # old file restored


def test_the_weak_reader_turns_the_renamed_price_into_zero(tmp_path):
    """Interim scenario S6, the before switch: the missing field is read as its default, 0, and goes live."""
    from datetime import datetime, timezone
    sw = SalesWeek(tmp_path / "run", days=1, label="t", before=frozenset({"S6"}), pilot_price_field="amount_usd")
    sw._apply_change(CHANGE, datetime(2027, 1, 18, 9, tzinfo=timezone.utc))
    assert _pilot(sw)["amount"] == 0 and len(sw.applied_changes) == 1


def test_a_normal_change_still_goes_live(tmp_path):
    from datetime import datetime, timezone
    sw = SalesWeek(tmp_path / "run", days=1, label="t")
    sw._apply_change(CHANGE, datetime(2027, 1, 18, 9, tzinfo=timezone.utc))
    assert _pilot(sw)["amount"] == 1800 and not sw.refused_changes


def test_a_conversation_we_left_open_reaches_the_owner_once(tmp_path):
    """D83: "Thanks for the note." had no answer, so no follow-up was due and nobody heard of the team again."""
    from datetime import datetime, timedelta, timezone
    from opagent import inbox
    sw = SalesWeek(tmp_path / "run", days=1, label="t")
    sw.run()
    sw._boot()  # the run closed its database
    p = next(x for x in sw.store.pipeline() if x["contact"])
    at = datetime(2027, 2, 1, 9, tzinfo=timezone.utc)
    sw.store.set_stage(p["prospect"], "replied", at.isoformat())
    sw.store.record_message("in", p["contact"], at.isoformat(), "Thanks for the note.", prospect_id=p["prospect"])
    line = f"{p['prospect']}: their message of"
    sw._schedule(at + timedelta(days=3))
    assert line not in inbox.page(sw.store)
    for days in (4, 5, 6):
        sw._schedule(at + timedelta(days=days))
    assert inbox.page(sw.store).count(line) == 1
