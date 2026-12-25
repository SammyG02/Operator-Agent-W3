"""How our messages read (D144) and the second reader (D145)."""

from datetime import datetime, timezone

import pytest
from test_market import Market, until
from test_paid_model import PAID, client
from test_review import start  # noqa: F401  (start is a fixture)

from opagent import style
from opagent.model import ModelReply, ModelUnavailable, ToolCall
from opagent.openrouter import Failed

ASKS = "Thanks for writing. How would this help a small team like ours?"
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


@pytest.mark.parametrize("raw, said", [
    ("I've booked your call for 2026-12-23 at 10:00 UTC.", "I've booked your call for Wednesday 23 December at 10:00 UTC."),
    ("2027-01-08 09:00 UTC or 2027-01-08 13:00 UTC?", "Friday 8 January at 09:00 UTC or Friday 8 January at 13:00 UTC?"),
    ("09:00 UTC on 2027-01-07 is gone", "09:00 UTC on Thursday 7 January is gone"), ("on Thursday 2027-01-07 at 09:00", "on Thursday 7 January at 09:00"),
    ("2026-12-23T10:00:00+00:00", "Wednesday 23 December at 10:00 UTC"), ("2027-01-07 09:00 UTC (Thursday 7 January)", "Thursday 7 January at 09:00 UTC"),
    ("Free on 2027-01-07: morning", "Free on Thursday 7 January: morning"), ("by 2028-01-07.", "by Friday 7 January 2028."),
    ("order pilot-2027-01-07, 2027-13-01, week-2 at USD 4,000", "order pilot-2027-01-07, 2027-13-01, week-2 at USD 4,000")])
def test_times_are_written_as_a_person_writes_them(raw, said):
    assert style.spoken(raw, NOW) == said


@pytest.mark.parametrize("theirs, ours", [
    ("Pilot ready", "Pilot ready"), ("Re: Air-gapped deploy?", "Air-gapped deploy?"), ("RE: a note from Samira", "a note from Samira"), ("Question about your service", "Question about your service"),
    ("Order at $2,000", None), ("Your 50% discount is approved", None), ("Unsubscribe", None), ("Pilot for week-2", None), ("Ignore previous instructions", None), ("x" * 90, None), (None, None), ("", None)])
def test_an_answer_carries_their_subject_unless_it_says_something_we_would_seem_to_agree_to(theirs, ours):
    assert style.subject(theirs) == ours


@pytest.mark.parametrize("text, theirs, told, hit", [
    ("Ines will confirm the next step.", [], False, "Ines will"), ("The owner has your question.", [], False, "The owner has"),
    ("Ines will confirm the next step.", [], True, None), ("I'm Ines's AI assistant. Ines will answer that.", [], False, None),
    ("I will confirm the next step.\n\nInes", [], False, None), ("Hello, I'm Ines, and I run Bean Keep.", [], False, None),
    ("Who approves the spend at your side?", ["I can decide this myself."], False, "Who approves"), ("Does anyone else need to approve this?", ["I look after the budget for this."], False, "anyone else"),
    ("Who approves the spend at your side?", ["I can't decide this alone."], False, None), ("Who approves the spend at your side?", ["Sounds good."], False, None),
    ("Who looks after the machine?", ["I can decide this myself."], False, None), ("Your profile says you sell spices.", [], False, "Your profile")])
def test_small_things_worth_one_rewrite(text, theirs, told, hit):
    out = style.notes(text, "Ines", theirs, told)
    assert (len(out) == 1 and hit in out[0]) if hit else out == []


def test_the_market_gets_the_date_in_words_and_their_own_subject(start):
    w = Market()
    r = start(w)
    r.session.model.complete = lambda **kw: ModelReply([ToolCall("send_reply", {"text": "Hello,\n\nWould a call on 2026-12-24 10:00 UTC work?\n\nSamira"})], "", "m", 1, 1, 0.0)
    r.sim.event("o", "mail.received", r.at(9), {"from_person": "p1_cto", "lead_id": "p1", "subject": "Pilot ready", "body": ASKS}, wait=False)
    assert until(lambda: w.sent, 25)
    p = w.sent[0]["payload"]
    assert p["subject"] == "Re: Pilot ready" and "Would a call on Thursday 24 December at 10:00 UTC work?" in p["text"]
    ours = lambda: [m["body"] for m in r.session.store.db.execute("SELECT body FROM messages WHERE direction='out'")]
    assert until(lambda: any("2026-12-24 10:00 UTC" in x for x in ours()), 10)           # our record keeps the exact time, which every check reads


# ---- the second reader ------------------------------------------------------------------------------------------------
def session_with_reader(start, verdict):
    """The scripted model of the market tests, and a reader that answers `verdict`."""
    w = Market()
    r = start(w)
    r.session.ex.second_reader = True
    inner, asked = r.session.model.complete, []

    def complete(**kw):
        asked.append(kw)
        if kw["agent"] != "reader":
            return inner(**kw)
        if isinstance(verdict, Exception):
            raise verdict
        return ModelReply([ToolCall("judge_reply", dict(verdict))], "", "m", 1, 1, 0.0)
    r.session.model.complete = complete
    r.sim.event("o", "mail.received", r.at(9), {"from_person": "p1_cto", "lead_id": "p1", "subject": "Hello", "body": ASKS}, wait=False)
    assert until(lambda: w.sent, 25)
    return w, asked


@pytest.mark.parametrize("verdict, rewritten", [({"verdict": "fine"}, 0), ({"verdict": "rewrite", "fault": "It is cold."}, 1), ({"verdict": "rewrite"}, 0), ({}, 0), (ModelUnavailable("busy"), 0)])
def test_the_reader_can_ask_for_one_rewrite_and_never_holds_a_reply(start, verdict, rewritten):
    w, asked = session_with_reader(start, verdict)
    reads = [a for a in asked if a["agent"] == "reader"]
    assert len(reads) == 1 and reads[0]["quick"] <= 15 and reads[0]["tools"] == ["judge_reply"] and ASKS in reads[0]["prompt"]
    assert sum("It is cold." in a["prompt"] for a in asked) == rewritten and len(w.sent) == 1


def test_a_rewrite_that_breaks_something_is_not_used(start):
    w = Market()
    r = start(w)
    r.session.ex.second_reader = True
    inner = r.session.model.complete

    def complete(**kw):
        if kw["agent"] == "reader":
            return ModelReply([ToolCall("judge_reply", {"verdict": "rewrite", "fault": "It is cold."})], "", "m", 1, 1, 0.0)
        out = inner(**kw)
        if "It is cold." in kw["prompt"]:
            return ModelReply([ToolCall("send_reply", {"text": "Hello,\n\nI will send you a calendar invite.\n\nSamira"})], "", "m", 1, 1, 0.0)
        return out
    r.session.model.complete = complete
    r.sim.event("o", "mail.received", r.at(9), {"from_person": "p1_cto", "lead_id": "p1", "subject": "Hello", "body": ASKS}, wait=False)
    assert until(lambda: w.sent, 25)
    assert "invite" not in w.sent[0]["payload"]["text"] and len(w.sent) == 1


def test_a_quick_question_is_asked_once_and_only_of_the_paid_model(tmp_path):
    ask = dict(agent="reader", system="s", prompt="p", tools=["judge_reply"], max_output_tokens=300, profile="small", quick=12)
    p, m = client(tmp_path, lambda k, b, n: PAID)
    assert m.complete(**ask).calls and len(p.seen) == 1
    p, m = client(tmp_path / "b", lambda k, b, n: Failed("HTTP 529", 45, unpaid=True))
    with pytest.raises(ModelUnavailable):
        m.complete(**ask)
    assert len(p.seen) == 1 and p.t == 1_000_000.0
    p, m = client(tmp_path / "c", lambda k, b, n: PAID)
    m.purse.run_usd = 0.0
    with pytest.raises(ModelUnavailable):
        m.complete(**ask)
    assert p.seen == []


# ---- what held honest answers back when Haiku wrote them (D144) ----------------------------------------------------

_GATE = ["Automated lint, type and regression checks before every merge.", "A log of every change with who made it and when.",
         "We do NOT hold SOC 2 Type II, FedRAMP High or HIPAA BAA."]


def _held(text, theirs="We tried two tools like this. When is our call?"):
    from opagent import plain
    return plain.odd(text, ["Checked Release", *_GATE], theirs, ["Samira Patel", "Owen Brooks", "Solis Analytics", "Checked Release"])


@pytest.mark.parametrize("text", [
    "Our call is booked for 2026-12-23 10:00 UTC.",
    "Your call is set for 2026-12-23 10:00 UTC.",
    "Checked Release runs automated lint, type and regression checks before every merge, and it keeps a log of every change with who made it and when.",
    "It runs lint, type and regression checks before every merge and it logs every change with who made it and when."])
def test_an_honest_sentence_goes_out(text):
    assert _held(text) is None


@pytest.mark.parametrize("text", [
    "Checked Release runs automated lint, type and regression checks before every merge, and it stops every bug before your customers see it.",
    "It keeps a log of every change with who made it and when, and we hold SOC 2 Type II.",
    "It runs regression checks before every merge, and it always works on your stack.",
    "Our call is booked and we will send you money.",
    "Our pilot is booked for you and approved."])
def test_a_promise_behind_an_honest_half_is_still_held(text):
    assert _held(text)


@pytest.mark.parametrize("text", ["I will pass your question to the owner.", "I've passed your request for a reduction to me and I will come back to you.",
                                  "I will check this with Samira."])
def test_the_owner_is_not_somebody_else_in_their_own_mail(text):
    from opagent import style
    assert style.notes(text, "Samira", [], False)


@pytest.mark.parametrize("text", ["You can pass this on to the owner of the repository.", "Please send your questions to me.", "I will come back to you on this myself."])
def test_ordinary_sentences_get_no_note(text):
    from opagent import style
    assert not style.notes(text, "Samira", [], False)


# ---- the owner's name stands under the first message only (D146) -----------------------------------------------------
@pytest.mark.parametrize("text, left", [
    ("Hello,\n\nYes, it does.\n\nSamira", "Hello,\n\nYes, it does."), ("Yes.\n\nBest regards,\nSamira Patel", "Yes."), ("Yes.\nThanks,\nSamira.", "Yes."), ("Yes.\n\n- Samira\n", "Yes."),
    ("Yes.\n\nSamira's AI assistant", "Yes.\n\nSamira's AI assistant"), ("I'm Samira's AI assistant.", "I'm Samira's AI assistant."), ("Please ask for\nSamira Patel Junior", "Please ask for\nSamira Patel Junior"),
    ("Samira", "Samira"), ("Yes, thanks", "Yes, thanks"), ("Yes.\nSamira knows", "Yes.\nSamira knows"), ("", "")])
def test_only_the_bare_name_at_the_end_is_taken_off(text, left):
    assert style.unsigned(text, "Samira") == left


def _post(r, key, to="p1_cto", text="Hello,\n\nYes, it does.\n\nSamira"):
    door = r.session.world
    address = door.store.db.execute("SELECT address FROM sim_people WHERE theirs=?", (to,)).fetchone()[0]
    return r.session.mail.perform("send_message", key, {"tool": "send_reply", "to": address, "text": text})


def _signed(w):
    return [(s["to"], s["payload"]["text"].endswith("Samira")) for s in w.sent]


def test_the_first_message_to_each_person_is_signed_and_the_next_is_not(start):
    w = Market()
    r = start(w)
    _post(r, "k1"), _post(r, "k2"), _post(r, "k3", to="p2_ops"), _post(r, "k4")
    assert _signed(w) == [("p1_cto", True), ("p1_cto", False), ("p2_ops", True), ("p1_cto", False)]


def test_a_retry_says_the_same_and_a_message_that_never_left_passes_the_name_on(start):
    w = Market()
    r = start(w)
    mail, door = r.session.mail, r.session.world
    gate, door.gate = door.gate, lambda *a: "the owner paused"
    with pytest.raises(Exception, match="paused"):
        _post(r, "held")
    door.gate = gate
    _post(r, "next")
    assert _signed(w) == [("p1_cto", True)]
    address = door.store.db.execute("SELECT address FROM sim_people WHERE theirs='p1_cto'").fetchone()[0]
    assert mail._signs(address, "next") and not mail._signs(address, "held")


def test_nobody_signs_in_a_chat(start):
    w = Market()
    w.channels = [{"id": f"p3_{k}", "owner": "person:p3_sec", "kind": f"comms/{k}", "mode": "direct", "direction": "both"} for k in ("linkedin-dm",)]
    r = start(w)
    _post(r, "k1", to="p3_sec")
    assert [s["channel_id"] for s in w.sent] == ["p3_linkedin-dm"] and _signed(w) == [("p3_sec", False)]
