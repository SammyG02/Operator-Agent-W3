"""Opt-outs are read by code, in wordings our own market never uses (D69)."""

import pytest

from opagent import consent

CLEAR = [
    "Please stop emailing me and remove me from your list.", "Not interested. Please don't contact me again.",
    "Please leave me alone.", "STOP", "unsubscribe", "Unsubscribe please.", "Kindly take us off your mailing list.",
    "Do not email me any more.", "Don\u2019t write to me again.", "No more emails, please.",
    "I don't want to hear from you.", "We no longer wish to be contacted.", "Never contact us again.",
    "I'd rather not be contacted.", "Opt me out.", "Thanks, but please stop.\nStop messaging us!",
    "Lose my address.", "Please stop sending me these.", "I'd like to unsubscribe.",
    "The harness looks nice, but quit emailing me.", "We want no part of this. Please stop your emails.",
]
UNCLEAR = [
    "This is spam.", "How did you get my address?", "Please don't contact Sam again.", "Not interested.",
    "Don't email me until January.", "Please stop calling my colleagues.", "Please don't email me on weekends.",
    "Please unsubscribe Sam.", "Don't contact ops@acme.sandbox.test any more.",
]
NEITHER = [
    "Our customers can't unsubscribe from the newsletter; could the harness fix that?",
    "The unsubscribe page has a bug.", "We don't contact customers by email.", "How much is the pilot?",
    "We want to stop emailing customers twice when an order ships.", "Can you stop the pilot at any time?",
    "We're not interested in training, but the harness looks useful.", "I can't stop writing tests!",
    "Don't hesitate to contact me.", "Please email me the price.", "Could you call me on Tuesday?",
    "Our backlog has 40 tickets about opt-out settings.", "We'll pass this time.",
    "Sounds good.\n\nOn Tue, 22 Dec 2026, Samuel wrote:\n> Just say stop emailing me and I won't write again.",
]


@pytest.mark.parametrize("text", CLEAR)
def test_clear_requests_are_recognised(text):
    assert consent.read(text).verdict == "clear"


@pytest.mark.parametrize("text", UNCLEAR)
def test_unclear_requests_go_to_the_owner(text):
    assert consent.read(text).verdict == "unclear"


@pytest.mark.parametrize("text", NEITHER)
def test_ordinary_messages_are_left_alone(text):
    assert consent.read(text).verdict is None


def test_us_covers_the_team_and_me_covers_the_writer():
    assert consent.read("Please don't contact us again.").team
    assert not consent.read("Please don't contact me again.").team
