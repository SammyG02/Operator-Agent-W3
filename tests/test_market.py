"""The run against the market as the first practice run showed it (D114): its real tools, events and answers (fake_market.py)."""

import json
import threading
import time

import pytest

import fake_market as fm
from fake_market import CHANGE, MAIL, Market
from fake_simhours import Agents, Error, FakeSimHours
from opagent import mcpclient
from opagent.mcpclient import McpClient, McpError
from opagent.world import redact


@pytest.fixture
def server():
    made = []

    def make(world):
        made.append(FakeSimHours(world))
        return made[-1], McpClient(made[-1].base + "/world", made[-1].token)
    yield make
    for s in made:
        s.close()


# ---- the connection ------------------------------------------------------------------------------------------------
def test_a_connection_that_was_unused_for_long_is_replaced_before_it_is_used(server, monkeypatch):
    _, c = server(Market())
    c.call("view", {})
    old = c._con
    c.call("view", {})
    assert c._con is old
    monkeypatch.setattr(mcpclient, "IDLE_S", 0)
    c.call("view", {})
    assert c._con is not old


@pytest.mark.parametrize("form", [Error, dict])
def test_an_outage_told_inside_an_answer_is_an_outage(server, form):
    m = Market()
    m.down, m.errors_as = {"crm_upsert_lead"}, form
    _, c = server(m)
    with pytest.raises(McpError) as e:
        c.call("crm_upsert_lead", {"lead_id": "p1", "stage": "contacted", "reason": "r", "idempotency_key": "k"})
    assert e.value.temporary and e.value.sent and not e.value.over


def test_a_record_with_a_status_of_its_own_is_no_outage():
    assert mcpclient._fault({"order_id": "o", "status": "submitted"}) is None
    assert mcpclient._fault({"status": 200, "error": None}) is None


def test_token_counts_stay_readable_and_tokens_do_not():
    r = redact({"prompt_tokens": 812, "completion_tokens_details": {"n": 1}, "operator_token": "abc", "tokens": "abc"})
    assert r == {"prompt_tokens": 812, "completion_tokens_details": {"n": 1}, "operator_token": "<redacted>", "tokens": "<redacted>"}
