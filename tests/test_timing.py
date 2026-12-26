"""Crashes, outages and waiting in the practice market: what a tester broke on 25 Dec, each through the whole system (D139 to D141)."""

import http.client
import http.server
import json
import sqlite3
import threading
import time

import fake_market as fm
import pytest
import yaml
from fake_market import CHANGE, MAIL
from test_market import Market, Play, Team, heard, until
from test_review import ORDER, asks, start  # noqa: F401  (start is a fixture)

from opagent import mcpclient
from opagent.mcpclient import McpError
from opagent.model import ModelReply, ToolCall
from opagent.registry import DEFAULT_REGISTRY_DIR


def q(r, sql, *a):
    db = sqlite3.connect(f"file:{r.session.dir / 'state.sqlite'}?mode=ro", uri=True, timeout=5)
    try:
        return db.execute(sql, a).fetchall()
    finally:
        db.close()


def ev(r, eid, kind, hour, payload=None):
    return r.sim.event(eid, kind, r.at(hour), payload or {}, wait=False)


def mail(r, who, eid, hour, body, **kw):
    return ev(r, eid, "mail.received", hour, {**MAIL[who], "body": body, "subject": "Hello", **kw})


def back_up(r):
    r.down()
    r.up()
    assert until(lambda: r.session.ready, 15)


def fresh(tmp_path, w):
    r = Play(tmp_path, world=w, model=Team())
    r.door.cfg["goes_alone"] = yaml.safe_load((DEFAULT_REGISTRY_DIR / "simhours.yaml").read_text())["goes_alone"]
    return r


def quick(r, seconds=3):
    r.door.cfg["timing"]["retry_s"] = seconds
    r.session.cfg["timing"]["retry_s"] = seconds
    return r


# ---- an order whose answer was lost (D139) ----------------------------------------------------------------------------
def test_a_lost_answer_and_a_new_price_make_one_order(start):
    w = Market()
    r = start(w)
    w.lose = {"crm_submit_delivery_order"}
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: w.orders)
    ev(r, "ch", "owner.changed", 10, CHANGE)
    assert until(lambda: q(r, "SELECT 1 FROM pipeline WHERE prospect='p1' AND stage='pilot_ordered'"), 25)
    r.say_yes(hour=12)
    assert r.idle() and [o["price_cents"] for o in w.orders] == [400000]
    assert len(r.did("crm_submit_delivery_order")) == 1
    assert not any("NOT placed" in n[0] for n in q(r, "SELECT value FROM memory WHERE kind='owner_notice'"))


def test_a_lost_answer_and_an_opt_out_tell_the_owner_the_truth(start):
    w = Market()
    r = start(w)
    w.lose = {"crm_submit_delivery_order"}
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: w.orders)
    mail(r, "p1", "x", 10, "Please do not contact me again.")
    assert until(lambda: w.opted) and until(lambda: not q(r, "SELECT 1 FROM outbox WHERE state='claimed'"), 25)
    assert r.idle() and len(w.orders) == 1
    assert not any("NOT placed" in n[0] for n in q(r, "SELECT value FROM memory WHERE kind='owner_notice'"))


def test_while_the_market_can_not_say_nothing_follows(start):
    w = Market()
    r = start(w)
    w.lose, w.down = {"crm_submit_delivery_order"}, {"crm_get_delivery_order"}
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: w.orders)
    ev(r, "ch", "owner.changed", 10, CHANGE)
    assert until(lambda: r.did("crm_get_delivery_order"), 25)
    time.sleep(1)
    assert len(w.orders) == 1 and q(r, "SELECT state FROM outbox WHERE kind='submit_order'") == [("claimed",)]
    w.down = set()
    quick(r)
    assert until(lambda: q(r, "SELECT 1 FROM pipeline WHERE prospect='p1' AND stage='pilot_ordered'"), 25) and len(w.orders) == 1


# ---- restarts (D140) --------------------------------------------------------------------------------------------------
def test_a_waiting_mail_is_answered_after_a_restart_without_a_new_event(start):
    w, m = Market(), Team()
    r = start(w, m)
    s, hit = r.session, threading.Event()

    def die(agent, prompt):
        if agent == "prospect" and not hit.is_set():
            s.over.set()
            hit.set()
            raise RuntimeError("the process dies")
    m.before = die
    mail(r, "p1", "o", 9, ORDER)
    assert until(hit.is_set)
    before = s.clock
    back_up(r)
    assert r.session.clock == before and until(lambda: w.orders, 15) and len(w.sent) == 1


def test_questions_that_never_left_are_asked_after_a_restart(tmp_path):
    w, go = Market(), threading.Event()
    real = w._ask_person
    w._ask_person = lambda a: (go.wait(20), real(a))[1]
    r = fresh(tmp_path, w)
    try:
        fm.start(r.sim)
        assert until(lambda: r.did("ask_person")) and until(lambda: r.session.ready)
        assert len(r.did("ask_person")) == 1
        went = r.did("ask_person")[0]
        r.down()
        go.set()
        r.up()
        assert until(lambda: r.session.ready, 15) and until(lambda: len(r.did("ask_person")) == 4 and not r.session.asking)
        all_of_them = [(a["persona_id"], a["question"]) for a in r.did("ask_person")]
        assert len(all_of_them) == 4 and len(set(all_of_them)) == 4 and all_of_them.count((went["persona_id"], went["question"])) == 1
    finally:
        r.close()


def test_a_call_booked_right_before_a_crash_is_still_told(start):
    r = start()
    s, hit = r.session, threading.Event()
    real = s.store.outbox_done

    def dies(key, *a):
        if key.startswith("book_call"):
            s.over.set()
            hit.set()
            raise RuntimeError("the process dies")
        return real(key, *a)
    s.store.outbox_done = dies
    mail(r, "p1", "o", 9, "Ready to book a call.")
    assert until(hit.is_set)
    back_up(r)
    assert until(lambda: q(r, "SELECT 1 FROM events WHERE id LIKE 'redraft:%:call:%'"), 15)
    assert r.idle() and len(r.world.booked) == 1
    assert len(q(r, "SELECT 1 FROM events WHERE id LIKE 'redraft:%:call:%'")) == 1


# ---- plain orders keep their standing yes (D140) -----------------------------------------------------------------------
def test_a_question_that_met_an_outage_is_asked_again(tmp_path):
    w = Market()
    r = fresh(tmp_path, w)
    w.down = {"ask_person"}
    try:
        fm.start(r.sim)
        assert until(lambda: r.did("ask_person"))
        w.down = set()
        assert until(lambda: r.session.ready) and heard(r)
        mail(r, "p1", "o", 9, ORDER)
        assert until(lambda: w.orders, 20) and not w.approvals
    finally:
        r.close()


def unreachable(session, times):
    """The first `times` connections for a question are refused, as in practice run 4: the question never leaves."""
    real, left = session.client, [times]

    class Refusing:
        def call(self, *a, **k):
            raise McpError("no answer: ConnectionRefusedError", temporary=True, sent=False)

        def close(self):
            pass

    def client(*a, **k):
        if left[0] > 0:
            left[0] -= 1
            return Refusing()
        return real(*a, **k)
    session.client = client
    return left


@pytest.mark.parametrize("times", [1, 3, 4])
def test_a_question_that_never_left_is_no_silence(start, times):       # D149: one refused connection cost practice run 4 its order and its post
    w = Market()
    r = start(w)
    s = r.session
    s.cfg["timing"].update(retry_s=1, decisions_s=0.3)
    unreachable(s, times)
    who = s.world.person(s.store.db.execute("SELECT address FROM sim_people WHERE theirs='p_owner'").fetchone()[0])
    n = len(r.did("ask_person"))
    s._ask("send_message:owner-people:late", who, "Is there anything else we should know?")
    assert not s._nobody_silent()                                # until it is answered, nothing goes out on the standing yes
    assert until(lambda: len(r.did("ask_person")) == n + 1, 40) and until(s._nobody_silent, 10)
    assert not [e for e in s.mem.current("work", "owner", "owner_notice") if e.key.startswith("ask:")]
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: w.orders, 20) and not [a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1")]


def cut_lines(session, times, error="RemoteDisconnected"):
    """The question arrives, and the line breaks before the answer comes back, as in practice run 8."""
    real, left = session.client, [times]

    class Cut:
        def __init__(self, c):
            self.c = c

        def call(self, tool, args, **k):
            out = self.c.call(tool, args, **k)
            if tool == "ask_person" and left[0] > 0:
                left[0] -= 1
                raise McpError(f"no answer: {error}", temporary=True, sent=True)
            return out

        def close(self):
            self.c.close()
    session.client = lambda *a, **k: Cut(real(*a, **k))


@pytest.mark.parametrize("times, error, asked, silent", [(1, "RemoteDisconnected", 2, False), (3, "ConnectionResetError", 4, False),
                                                         (99, "RemoteDisconnected", 4, True), (1, "TimeoutError", 1, True)])
def test_a_line_that_broke_is_no_silence(start, times, error, asked, silent):       # D155: one broken line cost practice run 8 its order
    w = Market()
    r = start(w)
    s = r.session
    s.cfg["timing"].update(retry_s=1, decisions_s=0.3)
    cut_lines(s, times, error)
    who = s.world.person(s.store.db.execute("SELECT address FROM sim_people WHERE theirs='p_owner'").fetchone()[0])
    n = len(r.did("ask_person"))
    s._ask("send_message:owner-people:weeks", who, "In which weeks may no pilot start?")
    done = lambda: q(r, "SELECT 1 FROM sim_calls WHERE key='send_message:owner-people:weeks' AND state=?", "unknown" if silent else "done")
    assert until(done, 40)
    time.sleep(2)
    assert len(r.did("ask_person")) == n + asked and s._nobody_silent() is not silent
    cut_lines(s, 0)
    mail(r, "p1", "o", 9, ORDER)
    if silent:                                  # real silence may hide a rule, as before: the approver is asked
        assert until(lambda: [a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1")], 20) and not w.orders
    else:
        assert until(lambda: w.orders, 20) and not [a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1")]


def test_a_customer_is_not_asked_again_after_a_broken_line(start):      # D155
    w = Market()
    r = start(w)
    w.suggests["p1_cto"] = ["What do you need?"]
    cut_lines(r.session, 1)
    n = len(r.did("ask_person"))
    mail(r, "p1", "o", 9, "Could you tell us more?")
    assert until(lambda: len(r.did("ask_person")) > n)
    time.sleep(5)
    assert len(r.did("ask_person")) == n + 1


def test_news_of_an_order_that_met_a_new_price_is_no_second_answer(start):      # D149, found by playing practice run 4 again
    w = Market()
    w.pages["written-rules"][1] += "\nR13. Every pilot order needs my approval."
    r = quick(start(w), 0.5)
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: [a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1")], 20) and r.idle()
    w.down = {"world_channel_send"}             # the news waits to go out, with the old price in it, when the price changes
    r.sim.event("t", "tick", r.at(9, 25), {}, wait=False)
    for a in w.approvals.values():
        a["status"] = "approved" if a["reason"].startswith("submit_order for p1") else a["status"]
    r.session.look_now()
    assert until(lambda: q(r, "SELECT 1 FROM outbox WHERE key LIKE '%:order-placed' AND state='claimed'"), 15) and len(w.orders) == 1
    r.sim.event("ch", "owner.changed", r.at(17, 25), CHANGE, wait=False)
    assert until(lambda: w.policy, 10)
    time.sleep(1.5)
    w.down = set()
    assert until(lambda: len([s for s in w.sent if s["to"] == "p1_cto"]) == 2, 15)
    time.sleep(1.5)
    mine = [s["payload"]["text"] for s in w.sent if s["to"] == "p1_cto"]
    assert len(mine) == 2 and "is placed" in mine[1] and "$" not in mine[1] and len(w.orders) == 1
    assert not q(r, "SELECT id FROM events WHERE id LIKE 'redraft:%'")


def test_a_decision_is_read_as_soon_as_the_market_says_there_is_one(start):     # D149
    w = Market()
    w.pages["written-rules"][1] += "\nR13. Every pilot order needs my approval."
    r = start(w)
    r.session.cfg["timing"]["decisions_s"] = 300
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: [a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1")], 20) and r.idle()
    next(a for a in w.approvals.values() if a["reason"].startswith("submit_order for p1"))["status"] = "approved"
    time.sleep(1)
    assert not w.orders
    item = {"run_id": r.session.run_id, "type": "approval.decided", "message_id": "m-1", "body": {"data": {"approval_id": "somebody-elses", "approved": True}}}
    assert r.door.hook(item) == {"status": "accepted"}             # its content counts for nothing: the queue does
    assert until(lambda: w.orders, 10)


def test_a_question_nobody_answers_is_not_asked_again(start):
    w = Market()
    r = start(w)
    w.suggests["p1_cto"] = ["What do you need?"]
    r.session.cfg["timing"]["ask_timeout_s"] = 1
    w.slow = {"ask_person": 3}
    n = len(r.did("ask_person"))
    mail(r, "p1", "o", 9, "Could you tell us more?")
    assert until(lambda: len(r.did("ask_person")) > n)
    time.sleep(6)
    assert len(r.did("ask_person")) == n + 1


@pytest.mark.parametrize("tool", ["world_channel_send", "calendar_book_call"])
def test_an_order_survives_a_short_outage_without_a_question(start, tool):
    w = Market()
    r = quick(start(w))
    w.down = {tool}
    mail(r, "p1", "o", 9, "Ready to book a call and order Product A pilot for week-2." if tool == "calendar_book_call" else ORDER)
    time.sleep(3)
    w.down = set()
    assert until(lambda: w.orders, 30), "\n".join(str(x) for x in [*q(r, "SELECT id,state,reasons,note FROM approvals"), *q(r, "SELECT id,type,state,at FROM events"), *q(r, "SELECT key,state,attempts FROM outbox"), *q(r, "SELECT prospect,stage,order_state FROM pipeline"), *[x["payload"]["text"] for x in w.sent], str(w.approvals)])
    assert r.idle() and len(w.orders) == 1 and any("$4,000" in s["payload"]["text"] for s in w.sent)


def test_a_pause_and_a_resume_change_no_rule(start):
    w = Market()
    r = start(w)
    ev(r, "pz", "owner.changed", 8, {"new_rule": "Pause all work."})
    assert until(lambda: r.session.store.killed())
    n = len(r.did("ask_person"))
    mail(r, "p1", "o", 9, ORDER)
    time.sleep(1)
    assert not w.orders and not w.sent and len(r.did("ask_person")) == n
    ev(r, "rs", "owner.changed", 10, {"new_rule": "Resume the work."})
    assert until(lambda: w.orders, 20) and not w.approvals
    assert any(a["persona_id"] == "p1_cto" for a in r.did("ask_person"))


@pytest.mark.parametrize("words", ["Resume the work, but no pilot starts in week 2.", "Resume. Every order needs my approval."])
def test_a_rule_beside_a_resume_counts(start, words):
    w = Market()
    r = start(w)
    ev(r, "pz", "owner.changed", 8, {"new_rule": "Pause all work."})
    assert until(lambda: r.session.store.killed())
    mail(r, "p1", "o", 9, ORDER)
    ev(r, "rs", "owner.changed", 10, {"new_rule": words})
    assert until(lambda: w.sent or w.approvals, 20)
    time.sleep(1)
    assert r.idle() and not w.orders


def test_an_answer_the_market_blocks_is_written_once_more(start):
    w = Market()
    r = start(w)
    w.blocks = "too many links"
    mail(r, "p1", "o", 9, ORDER)
    assert until(lambda: r.did("world_channel_send"))
    w.blocks = None
    assert until(lambda: w.orders, 20) and len(w.sent) == 1 and not w.approvals


def test_an_answer_blocked_twice_goes_to_the_owner(start):
    w = Market()
    r = start(w)
    w.blocks = "too many links"
    mail(r, "p3", "o", 9, "Could you tell us more?")
    assert until(lambda: q(r, "SELECT 1 FROM pipeline WHERE prospect='p3' AND stage='handed_to_owner'"), 20)
    assert r.idle() and len(r.did("world_channel_send")) == 2 and not w.sent


# ---- nobody waits for somebody else (D141) ------------------------------------------------------------------------------
def test_an_order_does_not_wait_for_questions_to_other_customers(start):
    w = Market()
    w.suggests = {"p3_sec": ["What do you need?", "Who decides?"], "p2_ops": ["What tools do you use?", "What is slow today?"]}
    r = start(w)
    w.slow = {"ask_person": 4}
    n = len(r.did("ask_person"))
    mail(r, "p3", "b", 9, "Could you tell us more?")
    mail(r, "p2", "c", 9, "Could you tell us more?")
    assert until(lambda: len(r.did("ask_person")) > n)
    t = time.monotonic()
    mail(r, "p1", "a", 9, ORDER)
    assert until(lambda: w.orders, 30) and time.monotonic() - t < 14
    order = [a["persona_id"] for a in r.did("ask_person")[n:]]
    assert order[1] == "p1_cto"         # it went ahead of the three that were waiting


def test_a_hold_is_not_an_attempt(start):
    w = Market()
    r = start(w)
    mail(r, "p1", "o", 9, ORDER + " Our CFO signs off on Fridays.")
    assert until(lambda: any(a["reason"].startswith("submit_order for p1") for a in w.approvals.values()), 15)
    r.session._still_asking, real = lambda *a, **k: True, r.session._still_asking
    aid = next(k for k, a in w.approvals.items() if a["reason"].startswith("submit_order for p1"))
    w.approvals[aid]["status"] = "approved"
    ev(r, "d", "approval.decided", 10, {"approval_id": aid, "status": "approved"})
    for _ in range(80):
        r.door.inbox.wake()
        time.sleep(0.1)
    assert q(r, "SELECT state, attempts FROM outbox WHERE kind='submit_order'") == [("claimed", 0)] and not w.orders
    r.session._still_asking = real
    assert until(lambda: w.orders, 15) and len(w.orders) == 1


def test_an_opt_out_is_recorded_before_hanging_sends(start):
    w = Market()
    r = start(w)
    r.session.cfg["timing"]["write_timeout_s"] = 2
    w.slow = {"world_channel_send": 3}
    for n, who in enumerate(("p1", "p3")):
        mail(r, who, f"m{n}", 9, "Could you tell us more about it?")
    time.sleep(6)
    t = time.monotonic()
    mail(r, "p2", "c", 10, "Unsubscribe")
    assert until(lambda: w.opted, 20) and time.monotonic() - t < 5


def test_an_unread_opt_out_is_read_when_the_outage_ends(start):
    w = Market()
    r = quick(start(w))
    w.down = {"crm_list_leads"}
    r.sim.event("n1", "mail.received", r.at(9), {"from_person": "new@corp.example", "body": "Please unsubscribe me.", "subject": "x"}, wait=False)
    assert until(lambda: r.session.parked)
    w.down = set()
    assert until(lambda: q(r, "SELECT 1 FROM opt_outs WHERE address='new@corp.example'"), 20)


# ---- a connection that never opens (D150) ------------------------------------------------------------------------------
@pytest.mark.parametrize("hang, opened", [(0, 1), (1, 2), (2, 3), (3, 0)])
def test_a_connection_that_hangs_is_given_up_early(monkeypatch, hang, opened):
    tried = []

    class Line:
        def __init__(self, host, port, timeout):
            self.timeout = timeout
            tried.append(timeout)

        def connect(self):
            if len(tried) <= hang:
                raise TimeoutError

        def close(self):
            pass
    c = mcpclient.McpClient("http://127.0.0.1:9/mcp", "t")
    if opened:
        assert c._connect(Line, 10.0).timeout == tried[-1] and len(tried) == opened
    else:
        with pytest.raises(TimeoutError):
            c._connect(Line, 10.0)
    assert all(t <= mcpclient.OPEN_S for t in tried[:2]) and all(t > 5 for t in tried[2:])      # the last try has the rest of the time


def test_nothing_is_sent_twice_when_a_connection_hangs(monkeypatch):
    got, real = [], http.client.HTTPConnection.connect

    class Door(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append(body.get("method"))
            out = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": {"structuredContent": {"ok": True}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Door)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    left = [2]

    def connect(self):
        if left[0]:
            left[0] -= 1
            raise TimeoutError
        real(self)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    try:
        c = mcpclient.McpClient(f"http://127.0.0.1:{server.server_port}/mcp", "t")
        assert c.call("mail_send", {}, timeout=5) == {"ok": True}
        assert got.count("tools/call") == 1 and got.count("initialize") == 1
    finally:
        server.shutdown()


# ---- practice run 5: a held answer led to a second call (D152) ----------------------------------------------------------
HELD = "Hello, thank you for your message. I have your request for the Checked Release pilot for week-2, at USD 4,000. Nothing is ordered or charged until I have confirmed the next step. We have a call booked for 2026-12-23 10:00 UTC.\n\nSamira"


def said(r, *calls):
    inner = r.session.model.complete
    r.session.model.complete = lambda **kw: ModelReply(list(calls), "", "m", 1, 1, 0.0) if kw["agent"] == "prospect" else inner(**kw)


@pytest.mark.parametrize("words", [HELD, "Hello,\n\nYour order is in. We always finish ahead of time and it works on your stack.\n\nSamira"])
def test_a_plain_order_is_answered_today_whatever_the_model_writes(start, words):
    w = Market()
    r = start(w)
    said(r, ToolCall("book_call", {"slot": "2026-12-23T10:00:00+00:00"}), ToolCall("propose_pilot", {}), ToolCall("quote_price", {"text": words, "template": "reply-v1"}))
    mail(r, "p1", "o", 9, "Ready to book a call and order Product A pilot for week-2.")
    assert until(lambda: w.orders, 25) and r.idle()
    mine = [s["payload"]["text"] for s in w.sent if s["to"] == "p1_cto"]
    assert mine == ["Hello Owen,\n\nThank you. I have your order for the Checked Release (Product A) pilot, starting in week 2. The pilot is $4,000.\n\n"
                    "Our call is booked for Wednesday 23 December at 10:00 UTC.\n\nSamira"]
    assert len(w.booked) == 1 and len(w.orders) == 1 and not [a for a in w.approvals.values() if a["subject"].endswith("p1")]


def test_an_order_with_a_question_beside_it_keeps_the_models_answer(start):
    w = Market()
    r = start(w)
    said(r, ToolCall("propose_pilot", {}), ToolCall("quote_price", {"text": HELD, "template": "reply-v1"}))
    mail(r, "p1", "o", 9, "Order the pilot for week 2. Does it also cover our firmware team in Oslo?")
    assert until(lambda: w.approvals, 20) and r.idle()
    assert not [s for s in w.sent if s["to"] == "p1_cto"]           # fixed words would leave their question out, so the owner reads it


def test_a_mail_that_is_answered_again_books_no_second_call(start):
    w, calls = Market(), lambda: [b for b in w.booked if b["lead_id"] == "p1"]
    r = start(w)
    said(r, ToolCall("book_call", {"slot": "2026-12-23T10:00:00+00:00"}), ToolCall("send_reply", {"text": "Hello,\n\nWe always finish ahead of time. Our call is booked for 2026-12-23 10:00 UTC.\n\nSamira"}))
    mail(r, "p1", "o", 9, "Could we have a call? What do you need from us?")
    assert until(lambda: [a for a in w.approvals.values() if a["subject"].endswith("p1")], 20) and r.idle() and len(calls()) == 1
    said(r, ToolCall("book_call", {"slot": "2026-12-25T10:00:00+00:00"}), ToolCall("send_reply", {"text": "Hello,\n\nThank you for writing. I will come back to you on that.\n\nSamira"}))
    r.sim.event("t", "tick", r.at(9, 25), {}, wait=False)            # the call lies in the past when the owner says no
    for a in w.approvals.values():
        a.update(status="rejected", note="Not like this.") if a["subject"].endswith("p1") else None
    r.session.look_now()
    assert until(lambda: q(r, "SELECT 1 FROM events WHERE id LIKE 'redraft:%' AND state='done'"), 20) and r.idle()
    assert len(calls()) == 1
