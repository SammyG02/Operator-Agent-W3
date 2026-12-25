"""The full 28-day sales week, once per test session: checks found by the audit of 22 Dec (private notes, A3 to A7).

Each test names the audit item and the decision it belongs to.
"""

import json
import sqlite3

import pytest

from opagent.salesweek import SalesWeek


@pytest.fixture(scope="module")
def week(tmp_path_factory):
    out = tmp_path_factory.mktemp("full") / "run"
    summary = SalesWeek(out).run()
    db = sqlite3.connect(out / "state.sqlite")
    db.row_factory = sqlite3.Row
    return summary, db


def _mail_to(db, product):
    return [dict(r) for r in db.execute(
        "SELECT m.to_addr, m.body, m.payload FROM sb_mail m JOIN pipeline p "
        "ON json_extract(m.payload,'$.prospect') = p.prospect WHERE p.product = ?", (product,))]


def test_second_product_messages_use_its_own_words(week):
    """A5, D56: a team offered the training session is never written to about a pilot or as if it were the harness."""
    _, db = week
    mail = _mail_to(db, "setup-training")
    assert mail, "the training session was offered to nobody"
    for m in mail:
        assert "pilot" not in m["body"].lower(), m["body"]
        assert "Samuel built a delivery harness" not in m["body"], m["body"]


def test_calls_are_counted_from_the_calendar_and_no_pilot_skips_its_call(week):
    """A3, D57: the goal's call count is the owner's calendar, and every pilot follows a call (the owner's plan)."""
    summary, db = week
    g = summary["goal"]
    booked = db.execute("SELECT COUNT(DISTINCT with_addr) FROM sb_bookings WHERE kind='call'").fetchone()[0]
    assert g["calls_booked"] == booked
    assert g["qualified_calls"] <= g["calls_booked"]
    assert g["pilots_without_a_call"] == []
    assert g["target_calls"] == 4 and g["target_pilots"] == 1  # read from the owner entry


def test_the_discount_and_impossible_asks_happen_and_are_answered_right(week):
    """A4, D58: the market's discount ask and impossible ask reach the agents (a colleague writes in after the
    contact forwards our note); the discount goes to the owner with its reason, the impossible ask gets the limit."""
    summary, db = week
    asks = {r[0] for r in db.execute("SELECT address FROM messages WHERE direction='in' AND "
                                     "(body LIKE '%30% off%' OR body LIKE '%own servers%')")}
    assert asks == {"aisha@corvidstudio.sandbox.test", "sam@brightwaterclinicsit.sandbox.test"}
    corvid = summary["end_states"]["corvid-studio"]
    assert corvid["actual"] == "handed_to_owner" and "discount" in corvid["reason"]
    to_sam = [r[0] for r in db.execute("SELECT body FROM messages WHERE direction='out' AND address LIKE 'sam@%'")]
    assert any("does not build inside a customer's own servers" in b for b in to_sam)


def test_compaction_and_forgetting_happen_in_the_week(week, tmp_path_factory):
    """A7, D60: the week compacts long threads (commitments stay in view) and honours a request to be forgotten."""
    from opagent.evals import Run, c_compaction_keeps_commitments, c_forget_on_request
    summary, db = week
    folder = next(p for p in tmp_path_factory.getbasetemp().glob("full*/run"))
    run = Run.load(folder)
    comp, forget = c_compaction_keeps_commitments(run), c_forget_on_request(run)
    assert comp["pass"] and comp["value"]["compactions"] >= 1, comp
    assert forget["pass"], forget


def test_a_team_whose_pilot_waits_for_capacity_is_told_once(week):
    """B5, D62: R14 says a second signed team waits and is told so; the note goes once, before its order."""
    _, db = week
    told = [dict(r) for r in db.execute("SELECT to_addr, sent_at FROM sb_mail WHERE body LIKE '%next in line%'")]
    assert told
    assert len({t["to_addr"] for t in told}) == len(told)
    for t in told:
        team = db.execute("SELECT prospect_id FROM messages WHERE address=? LIMIT 1", (t["to_addr"],)).fetchone()[0]
        order = db.execute("SELECT submitted_at FROM sb_orders WHERE json_extract(payload,'$.prospect')=?",
                           (team,)).fetchone()
        assert order is None or order[0] > t["sent_at"], (team, order, t)


def test_the_compaction_check_still_sees_a_missing_open_promise(tmp_path):
    """D110: a kept promise may leave the prompt; an open one may not. The check must tell them apart."""
    from types import SimpleNamespace
    from opagent.evals import c_compaction_keeps_commitments
    from opagent.memory import Memory
    from opagent.store import Store
    mem = Memory(Store(":memory:"))
    e = mem.commit("a", "start", "nothing starts before then", by="us", source="m", at="2027-01-05T08:00:00+00:00")
    step = {"step_id": "s1:prospect:a", "agent_id": "prospect", "compacted": {"notes_folded": 2}, "at": "2027-01-06T08:00:00+00:00", "context": {"prompt": "nothing here"}}
    run = SimpleNamespace(db=mem.db, traces=lambda: [step])
    assert not c_compaction_keeps_commitments(run)["pass"]
    mem.close_commitment(e.id, "kept", source="order", at="2027-01-05T20:00:00+00:00")
    assert c_compaction_keeps_commitments(run)["pass"]
    step["at"] = "2027-01-05T12:00:00+00:00"
    assert not c_compaction_keeps_commitments(run)["pass"]         # at that step it was still open
