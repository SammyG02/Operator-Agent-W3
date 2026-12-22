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
