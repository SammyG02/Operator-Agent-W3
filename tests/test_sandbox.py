"""Sandbox services: nothing leaves the sandbox, each dedupes by key, brownouts are transient."""

from datetime import datetime, timedelta, timezone

import pytest

from opagent.outbox import Outbox, TransientError, make_key
from opagent.sandbox import CalendarSandbox, DeliverySandbox, LeftSandbox, MailSandbox
from opagent.store import Store


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


T0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)


def test_mail_refuses_any_address_outside_the_sandbox():
    mail = MailSandbox(Store(), Clock(T0))
    with pytest.raises(LeftSandbox):
        mail.perform("send_message", "k1", {"to": "someone@gmail.com", "text": "hi"})
    with pytest.raises(LeftSandbox):
        mail.perform("send_message", "k2", {"to": "x@sandbox.test.evil.com", "text": "hi"})
    assert mail.sent() == []


def test_mail_dedupes_by_key_and_tells_the_market():
    heard = []
    mail = MailSandbox(Store(), Clock(T0), on_sent=heard.append)
    a = mail.perform("send_message", "k1", {"to": "lena@p.sandbox.test", "text": "hi"})
    b = mail.perform("send_message", "k1", {"to": "lena@p.sandbox.test", "text": "hi again"})
    assert a == b and len(mail.sent()) == 1 and len(heard) == 1


def test_brownout_is_transient_and_the_outbox_retries():
    clock = Clock(T0)
    store = Store()
    mail = MailSandbox(store, clock)
    mail.faults.add(T0, T0 + timedelta(hours=1))
    box = Outbox(store, {"send_message": mail})
    k = make_key("send_message", "p", "first")
    ok = lambda: (True, "")  # noqa: E731
    assert box.run("send_message", k, "lena@p.sandbox.test", {"to": "lena@p.sandbox.test", "text": "hi"},
                   T0.isoformat(), ok).status == "retry_later"
    clock.t = T0 + timedelta(hours=2)
    assert [o.status for o in box.recover(clock.t.isoformat(), lambda key, p: (True, ""))] == ["done"]
    assert len(mail.sent()) == 1


def test_calendar_books_free_working_day_slots_once():
    cal = CalendarSandbox(Store(), Clock(T0))  # Tuesday
    slots = cal.free_slots()
    assert slots[0].startswith("2026-12-23T09")  # from tomorrow, never today
    assert not any(s.startswith(("2026-12-26", "2026-12-27")) for s in slots)  # no weekend
    first = cal.perform("book_call", "k1", {"slot": slots[0], "to": "lena@p.sandbox.test"})
    assert first == {"booked": True, "slot": slots[0]}
    assert cal.perform("book_call", "k1", {"slot": slots[0]}) == first        # same key: same answer
    assert cal.perform("book_call", "k2", {"slot": slots[0]})["booked"] is False  # slot taken
    assert slots[0] not in cal.free_slots()


ORDER = {"order_id": "o-1", "run_id": "r-1", "kind": "new_product", "client_name": "Pallet & Pine",
         "request_text": "Five support-desk changes", "virtual_now": T0.isoformat()}


def test_delivery_takes_one_order_at_a_time_and_moves_through_states():
    clock = Clock(T0)
    d = DeliverySandbox(Store(), clock)
    assert d.perform("submit_order", "k1", ORDER)["accepted"] is True
    assert d.perform("submit_order", "k1b", ORDER)["message"] == "same order; first answer"
    assert d.perform("submit_order", "k2", {**ORDER, "order_id": "o-2"})["accepted"] is False
    assert d.status("o-1")["state"] == "queued"
    clock.t = T0 + timedelta(hours=7)
    assert d.status("o-1")["state"] == "building"
    clock.t = T0 + timedelta(hours=40)
    assert d.status("o-1")["state"] == "live"
    assert d.perform("submit_order", "k3", {**ORDER, "order_id": "o-3"})["accepted"] is True


def test_delivery_refuses_an_order_missing_contract_fields():
    d = DeliverySandbox(Store(), Clock(T0))
    out = d.perform("submit_order", "k1", {"order_id": "o-9"})
    assert out["accepted"] is False and "client_name" in out["message"]


def test_outbox_marks_a_send_outside_the_sandbox_failed_once():
    store = Store()
    mail = MailSandbox(store, Clock(T0))
    box = Outbox(store, {"send_message": mail})
    k = make_key("send_message", "p", "first")
    out = box.run("send_message", k, "x@gmail.com", {"to": "x@gmail.com", "text": "hi"}, T0.isoformat(), lambda: (True, ""))
    assert out.status == "failed" and "LeftSandbox" in out.note
    assert box.recover(T0.isoformat(), lambda key, p: (True, "")) == []  # not retried
    assert mail.sent() == []
