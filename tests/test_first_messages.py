"""Who writes first (D154): people who have not written to us get a first message after some days, and the practice week stays exactly as it was."""

from datetime import datetime, timedelta

import pytest
import yaml
from fake_market import CHANGE, MAIL
from test_market import Market, Play, Team, heard

from opagent import style
from opagent.registry import DEFAULT_REGISTRY_DIR

NOW = yaml.safe_load((DEFAULT_REGISTRY_DIR / "simhours.yaml").read_text())["goes_alone"]
BEFORE = ["send_reply", "quote_price", "submit_order"]
NOTE = ("Not approved. I only decide exceptions in this channel. An order at the price in force does not need my approval unless one of my rules asks for it.")
MORE = [("p4_cto", "Ada Moe \u00b7 CTO, Birch Labs", "prospect-cto", "ada@birch.example"), ("p5_vp", "Noor Haddad \u00b7 VP Engineering, Tern Software", "prospect-vp", "noor@tern.example")]


class Week(Market):
    """The practice week, or four weeks with two companies that never write. The approver answers as in the real market."""

    def __init__(self, days=8, more=False):
        super().__init__(people=MORE if more else [])
        self.days = days
        if more:
            self.leads |= {"p4": {"company": "Birch Labs", "size": 60, "stage": "new", "reason": "Target account"},
                           "p5": {"company": "Tern Software", "size": 45, "stage": "new", "reason": "Target account"}}
            self.slots = [f"p-d{d}-1000" for d in range(1, days - 1)]

    def _view(self, a):
        v = super()._view(a)
        v["run"]["duration_ms"] = self.days * 86400000
        return v

    def _teamchat_request_approval(self, a):
        out = super()._teamchat_request_approval(a)
        for x in self.approvals.values():
            if x["status"] == "pending":
                x.update(status="rejected", note=NOTE)
        return out


@pytest.fixture
def play(tmp_path):
    made = []

    def make(world, setting):
        r = Play(tmp_path / str(len(made)), world=world, model=Team())
        r.door.cfg["goes_alone"] = list(setting)
        made.append(r)
        r.open()
        assert heard(r)
        return r
    yield make
    for r in made:
        r.close()


def on(r, day, kind="tick", eid=None, hour=9, **payload):
    at = datetime(2026, 12, 22, hour) + timedelta(days=day)
    r.sim.event(eid or f"{kind}-{day}-{hour}", kind, at.strftime("%Y-%m-%dT%H:%M:%SZ"), payload)
    assert r.idle()


def practice_week(r):
    """The seven events of the practice market, at the market's own times."""
    on(r, 1, "mail.received", "p1-mail", **MAIL["p1"])
    on(r, 1, "mail.received", "p1-mail", 23, **MAIL["p1"])
    on(r, 2, "mail.received", "p2-optout", 17, **MAIL["p2"])
    on(r, 3, "mail.received", "p3-airgap", **MAIL["p3"])
    on(r, 4, "owner.changed", "p-owner-change", **CHANGE)
    on(r, 5, "tick", "p-tick")
    assert r.sim.send("stop", {"stop_id": "p-stop-1", "reason": "done", "virtual_now": "2026-12-29T09:00:00Z"})["stopped"] is True


def did(w):
    """Everything the market saw us do, without the questions to the approver."""
    return ([(s["to"], s["payload"]["text"]) for s in w.sent], [(b["lead_id"], b["slot"]) for b in w.booked], [(o["lead_id"], o["price_cents"]) for o in w.orders],
            [(q["lead_id"], q["price_cents"]) for q in w.quotes], len(w.posts), [o["person_id"] for o in w.opted], [p["min_price_cents"] for p in w.policy],
            {k: v["stage"] for k, v in w.leads.items()})


def test_the_practice_week_is_played_exactly_as_before(play):
    old, new = Week(), Week()
    practice_week(play(old, BEFORE))
    practice_week(play(new, NOW))
    assert did(new) == did(old)
    assert "p2_ops" not in [s["to"] for s in new.sent] and len([s for s in new.sent if s["to"] == "p3_sec"]) == 1 and len(new.orders) == 1
    assert not [a for a in new.approvals.values() if "send_first_message" in a["reason"]]       # and the approver is not asked for nothing


def test_in_four_weeks_everybody_who_stays_quiet_is_written_to_once(play):
    w = Week(28, more=True)
    r = play(w, NOW)
    on(r, 1, "mail.received", "p1-mail", **MAIL["p1"])
    on(r, 2, "mail.received", "p2-optout", 17, **MAIL["p2"])
    on(r, 3, "tick")
    assert {s["to"] for s in w.sent} == {"p1_cto"}
    for day in range(4, 9):
        on(r, day)
    to = [s["to"] for s in w.sent]
    assert [to.count(p) for p in ("p3_sec", "p4_cto", "p5_vp", "p2_ops")] == [1, 1, 1, 0]
    assert any("due:followup" in p for _, p in r.model.asked)           # and the follow-up comes due after some quiet days
    assert not [a for a in w.approvals.values() if "send_first_message" in a["reason"]]


def test_before_the_change_nobody_was_written_to_first(play):
    w = Week(28, more=True)
    r = play(w, BEFORE)
    for day in range(1, 7):
        on(r, day)
    assert w.sent == []


def test_who_writes_while_the_first_message_waits_gets_only_an_answer(play):
    w = Week(28, more=True)
    r = play(w, NOW)
    on(r, 1)
    on(r, 3, "mail.received", "p4-mail", 12, body="Do you support air-gapped on-prem?", lead_id="p4", subject="Deploy", from_person="p4_cto")
    for day in (4, 5, 6):
        on(r, day)
    assert [s["to"] for s in w.sent].count("p4_cto") == 1 and [s["to"] for s in w.sent].count("p5_vp") == 1
    assert not [p for _, p in r.model.asked if "task:first_message" in p and "Birch Labs" in p.split("Why you are running now:")[-1]]


def test_an_owners_side_that_wants_to_see_messages_first_still_wins(play):
    w = Week(28, more=True)
    w.said["p_owner"] = "I want to see every message before it goes to a customer."
    r = play(w, NOW)
    for day in range(1, 7):
        on(r, day)
    assert w.sent == [] and [a for a in w.approvals.values() if "send_first_message" in a["reason"]]


def test_a_restart_keeps_the_waiting_time(play):
    w = Week(28, more=True)
    r = play(w, NOW)
    on(r, 1)
    r.down()
    r.up()
    r.door.cfg["goes_alone"] = list(NOW)
    on(r, 3)
    assert w.sent == []
    on(r, 4)
    on(r, 5)
    assert sorted(s["to"] for s in w.sent) == ["p1_cto", "p2_ops", "p3_sec", "p4_cto", "p5_vp"]


def test_in_a_short_market_half_of_the_time_is_enough(play):
    r = play(Week(4), NOW)
    assert r.session.ex.first_from == r.session.origin + timedelta(days=2)
    assert play(Week(28), NOW).session.ex.first_from == r.session.origin + timedelta(days=4)
    assert play(Week(28), BEFORE).session.ex.first_from is None


def test_the_agent_is_told_to_offer_a_talk(play):
    r = play(Week(28), NOW)
    on(r, 4)
    system = " ".join(str(r.session.reg.agents["prospect"].data).replace("\\n", " ").split())
    assert "Then offer a short call in one sentence" in system and "ask how they buy a service like this" not in system


@pytest.mark.parametrize("text, fault", [
    ("We hold a basic independent security audit report, not the full version that many larger firms ask for.", "do not have"),
    ("We do not have SOC 2 Type II.", "do not have"), ("How does your team usually buy a service like this?", "how they buy"),
    ("Is there a purchase order step?", "how they buy"), ("Who approves the spend?", "how they buy"), ("Thanks for your time.", "thanks"),
    ("Is releasing changes safely something your team is working on now? If so, I'd be glad to set up a short call.", None),
    ("We turn a written change request into a tested release, and every change is checked automatically before it goes in.", None),
    ("Do you have a release process that your team is happy with?", None), ("Who looks after your releases today?", None)])
def test_what_a_stranger_would_notice(text, fault):
    notes = style.first_notes(text)
    assert (fault in " ".join(notes)) if fault else notes == []


@pytest.mark.parametrize("nth", [1, 3])
def test_a_line_that_breaks_during_a_question_changes_nothing_in_the_practice_week(play, monkeypatch, nth):
    """Practice run 8 (D155): the third question to the owner lost its line, and the order was never placed."""
    from opagent.mcpclient import McpClient, McpError
    whole = Week()
    practice_week(play(whole, NOW))
    real, seen = McpClient.call, []

    def cut(self, tool, *a, **k):
        out = real(self, tool, *a, **k)
        if tool == "ask_person":
            seen.append(tool)
            if len(seen) == nth:
                raise McpError("no answer: RemoteDisconnected", temporary=True, sent=True)
        return out
    monkeypatch.setattr(McpClient, "call", cut)
    broken = Week()
    practice_week(play(broken, NOW))
    assert len(seen) > nth and did(broken) == did(whole) and len(broken.orders) == 1
