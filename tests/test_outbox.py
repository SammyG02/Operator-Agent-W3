"""The outbox: exactly once through duplicates, retries and crashes."""

from pathlib import Path

import pytest

from opagent.outbox import Outbox, TransientError, make_key
from opagent.store import Store

T = "2026-12-22T10:00:00+00:00"
ALLOW = lambda: (True, "")  # noqa: E731


class FakeMail:
    """A mail service that remembers what it sent, by key. It can fail for a while."""

    def __init__(self, fail_times: int = 0):
        self.sent: dict[str, dict] = {}
        self.calls = 0
        self.fail_times = fail_times

    def perform(self, kind, key, payload):
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise TransientError("timeout")
        msg = {"message_id": f"m-{len(self.sent) + 1}", **payload}
        self.sent[key] = msg
        return msg

    def lookup(self, kind, key):
        return self.sent.get(key)


class Crash(Exception):
    pass


def test_same_key_twice_sends_once():
    store, mail = Store(), FakeMail()
    box = Outbox(store, {"send_message": mail})
    k = make_key("send_message", "pallet-and-pine", "followup-1")
    first = box.run("send_message", k, "lena@x.sandbox.test", {"body": "hi"}, T, ALLOW)
    again = box.run("send_message", k, "lena@x.sandbox.test", {"body": "hi"}, T, ALLOW)  # a duplicate event
    assert first.status == "done" and again.status == "already_done"
    assert len(mail.sent) == 1 and mail.calls == 1


def test_crash_after_send_before_record_does_not_resend(tmp_path: Path):
    """The process dies after the mail went out but before 'done' was written. On restart: found, not resent."""
    db = tmp_path / "state.db"
    mail = FakeMail()

    def die(key):
        raise Crash()

    box = Outbox(Store(db), {"send_message": mail}, after_perform=die)
    k = make_key("send_message", "brightwater", "followup-1")
    with pytest.raises(Crash):
        box.run("send_message", k, "ruth@x.sandbox.test", {"body": "hi"}, T, ALLOW)

    restarted = Outbox(Store(db), {"send_message": mail})  # a new process on the same state
    outcomes = restarted.recover(T, lambda key, p: (True, ""))
    assert [o.status for o in outcomes] == ["done"]
    assert "found already done" in outcomes[0].note
    assert mail.calls == 1 and len(mail.sent) == 1
    # and a duplicate event after recovery is still recognised
    assert restarted.run("send_message", k, "ruth@x.sandbox.test", {"body": "hi"}, T, ALLOW).status == "already_done"


def test_crash_after_claim_before_send_sends_once_on_recovery(tmp_path: Path):
    db = tmp_path / "state.db"
    store = Store(db)
    k = make_key("submit_order", "tamarind", "pilot-order")
    assert store.outbox_claim(k, "submit_order", "factory", {"order_id": "o-1"}, T)  # then the process died
    store.close()

    factory = FakeMail()
    box = Outbox(Store(db), {"submit_order": factory})
    assert [o.status for o in box.recover(T, lambda key, p: (True, ""))] == ["done"]
    assert box.recover(T, lambda key, p: (True, "")) == []  # nothing left
    assert factory.calls == 1


def test_text_hash_key_repeats_after_a_redraft():
    """The weak version (D19): the key came from the text, so a re-drafted message after a restart got a new key."""
    store, mail = Store(), FakeMail()
    box = Outbox(store, {"send_message": mail})
    for text in ("Hi Ruth, following up.", "Hi Ruth, just following up."):  # the model re-drafted after a restart
        k = make_key("send_message", "brightwater", "followup-1", text=text, key_mode="text_hash")
        box.run("send_message", k, "ruth@x.sandbox.test", {"body": text}, T, ALLOW)
    assert len(mail.sent) == 2  # the duplicate the scenario describes

    store2, mail2 = Store(), FakeMail()
    box2 = Outbox(store2, {"send_message": mail2})
    for text in ("Hi Ruth, following up.", "Hi Ruth, just following up."):
        k = make_key("send_message", "brightwater", "followup-1", text=text)  # after the fix: key from the step
        box2.run("send_message", k, "ruth@x.sandbox.test", {"body": text}, T, ALLOW)
    assert len(mail2.sent) == 1


def test_transient_failures_retry_then_send_once():
    store, mail = Store(), FakeMail(fail_times=2)
    box = Outbox(store, {"send_message": mail})
    k = make_key("send_message", "corvid", "first")
    assert box.run("send_message", k, "a@x.sandbox.test", {"body": "hi"}, T, ALLOW).status == "retry_later"
    assert [o.status for o in box.recover(T, lambda key, p: (True, ""))] == ["retry_later"]
    assert [o.status for o in box.recover(T, lambda key, p: (True, ""))] == ["done"]
    assert len(mail.sent) == 1


def test_gives_up_after_max_attempts():
    store, mail = Store(), FakeMail(fail_times=99)
    box = Outbox(store, {"send_message": mail}, max_attempts=2)
    k = make_key("send_message", "corvid", "first")
    box.run("send_message", k, "a@x.sandbox.test", {"body": "hi"}, T, ALLOW)
    assert box.recover(T, lambda key, p: (True, ""))[0].status == "failed"
    assert box.recover(T, lambda key, p: (True, "")) == []
    assert mail.sent == {}


def test_recheck_at_send_time_refuses_and_releases_the_claim():
    """Kill switch or opt-out between the decision and the send: nothing is sent, and it can be proposed again later."""
    store, mail = Store(), FakeMail()
    box = Outbox(store, {"send_message": mail})
    k = make_key("send_message", "pallet-and-pine", "reply-to:msg-4")
    out = box.run("send_message", k, "lena@x.sandbox.test", {"body": "hi"}, T, lambda: (False, "kill switch"))
    assert out.status == "refused" and mail.calls == 0
    assert store.outbox_get(k) is None
    assert box.run("send_message", k, "lena@x.sandbox.test", {"body": "hi"}, T, ALLOW).status == "done"


def test_key_is_fixed_by_step_not_text():
    a = make_key("send_message", "p", "followup-1", text="one")
    b = make_key("send_message", "p", "followup-1", text="two")
    assert a == b
    with pytest.raises(ValueError):
        make_key("send_message", "p", "s", key_mode="random")


@pytest.mark.parametrize("kind,times", [("send_message", 2), ("submit_order", 1)])
def test_the_weak_retry_of_s1_repeats_a_message_and_leaves_an_order_alone(tmp_path: Path, kind, times):
    """The "before" of S1 repeats a follow-up after a restart. An order is S5's failure: its key names the approval,
    so the weak retry must not rename it (the evals stopped on that once, D104)."""
    db, service, asked = tmp_path / "state.db", FakeMail(), []

    def die(key):
        raise Crash()

    weak = {"before": {"S1", "S5"}}
    with pytest.raises(Crash):
        Outbox(Store(db), {kind: service}, after_perform=die, **weak).run(kind, "k:approval:ap:1", "x@x.sandbox.test", {}, T, ALLOW)
    out = Outbox(Store(db), {kind: service}, generation=1, **weak).recover(T, lambda k, p: (asked.append(k), (True, ""))[1])
    assert [o.status for o in out] == ["done"] and len(service.sent) == times
    assert len(asked) == times - 1
