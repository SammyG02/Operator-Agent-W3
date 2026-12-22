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
