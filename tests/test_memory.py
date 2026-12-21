"""Memory: three scopes, source and time, replacement, forgetting, commitments through compaction."""

import json

import pytest

from opagent.memory import Memory
from opagent.store import Store

LENA = "lena@palletandpine.sandbox.test"


@pytest.fixture
def mem():
    return Memory(Store())


def test_entry_has_source_and_time_and_is_replaced_not_overwritten(mem):
    a = mem.write("prospect", "pallet-and-pine", "fact", "budget", "about USD 2,500 a month",
                  source="msg-3", source_kind="prospect_text", at="2026-12-22T10:00:00+00:00")
    b = mem.write("prospect", "pallet-and-pine", "fact", "budget", "USD 1,500 until March",
                  source="msg-9", source_kind="prospect_text", at="2026-12-29T10:00:00+00:00")
    now = mem.current("prospect", "pallet-and-pine")
    assert [e.value for e in now] == ["USD 1,500 until March"]
    hist = mem.history("prospect", "pallet-and-pine", "fact", "budget")
    assert [e.id for e in hist] == [a.id, b.id]
    assert hist[0].replaced_by == b.id and hist[1].replaced_by is None
    assert "PROSPECT_TEXT msg-9" in now[0].line()


def test_scopes_are_separate(mem):
    mem.write("prospect", "tamarind", "need", "release", "release on time", source="msg-1",
              source_kind="prospect_text", at="2026-12-22T10:00:00+00:00")
    mem.write("work", "tamarind", "sent", "first", "first message sent", source="ob-1",
              source_kind="system", at="2026-12-22T10:00:00+00:00")
    assert len(mem.current("prospect", "tamarind")) == 1
    assert len(mem.current("work", "tamarind")) == 1
    with pytest.raises(ValueError):
        mem.write("everything", "x", "k", "k", "v", source="s", source_kind="system", at="t")


def test_forget_wipes_values_but_keeps_that_it_happened(mem):
    store = Store()
    m = Memory(store)
    m.write("prospect", LENA, "fact", "phone", "+1 555 0100", source="msg-2", source_kind="prospect_text",
            at="2026-12-22T10:00:00+00:00")
    m.write("work", LENA, "sent", "first", "first message", source="ob-1", source_kind="system",
            at="2026-12-22T10:00:00+00:00")
    store.add_opt_out(LENA, "2026-12-23T10:00:00+00:00", "msg-5")
    assert m.forget(LENA, at="2026-12-23T10:00:00+00:00", reason="msg-5 asked to be forgotten") == 2
    assert m.current("prospect", LENA) == []
    wiped = m.history("prospect", LENA, "fact", "phone")[0]
    assert wiped.value == "[forgotten]" and wiped.forgotten_at
    assert store.opted_out(LENA)  # forgetting never re-opens contact
    assert m.current("work", LENA, "forgotten")[0].value.startswith("forgotten on request")


def test_commitment_survives_compaction(mem):
    """Scenario S4: 'I'll check with finance' in message 7, then the thread is compacted."""
    c = mem.commit("tamarind", "finance-check", "Priya will check with finance before a pilot", by="them",
                   source="msg-7", at="2026-12-22T10:00:00+00:00")
    mem.compact_thread("tamarind", "Priya likes the pilot idea; asked about code review.",
                       covers_until="msg-12", source="step-40", at="2026-12-24T10:00:00+00:00")
    open_ = mem.open_commitments("tamarind")
    assert [e.id for e in open_] == [c.id]
    assert "check with finance" in open_[0].value
    mem.close_commitment(c.id, "kept", source="msg-15", at="2026-12-26T10:00:00+00:00")
    assert mem.open_commitments("tamarind") == []


def test_summary_is_replaced_by_the_next_compaction(mem):
    mem.compact_thread("corvid", "one", covers_until="msg-3", source="s1", at="2026-12-22T10:00:00+00:00")
    mem.compact_thread("corvid", "two", covers_until="msg-9", source="s2", at="2026-12-23T10:00:00+00:00")
    assert [e.value for e in mem.current("prospect", "corvid", "summary")] == ["(to msg-9) two"]


def test_export_writes_one_file_per_scope_with_replaced_entries(mem, tmp_path):
    mem.write("business", "business", "owner_edit", "tone", "shorter first messages", source="ap-3",
              source_kind="owner", at="2026-12-22T10:00:00+00:00")
    mem.write("business", "business", "owner_edit", "tone", "no exclamation marks", source="ap-8",
              source_kind="owner", at="2026-12-23T10:00:00+00:00")
    counts = mem.export(tmp_path / "week-1")
    assert counts == {"prospect": 0, "work": 0, "business": 2}
    lines = [json.loads(x) for x in (tmp_path / "week-1" / "business.jsonl").read_text().splitlines()]
    assert lines[0]["replaced_by"] == lines[1]["id"]
