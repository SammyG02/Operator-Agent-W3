"""Three faults read in real models' messages (D109): a question the profile answers, an example of our work nobody gave, "she" for the owner."""

import pytest

from opagent import fit, guard

OWN = "We clean and service the coffee machines of offices. We do not repair vending machines."


@pytest.mark.parametrize("question,detail", [
    ("Which coffee machines stand in the kitchen?", "Two large coffee machines stand in the kitchen."),
    ("Your lobby machine serves staff and visitors \u2014 which staff does it serve?", "The coffee machine in the lobby serves staff and visitors."),
    ("Do you have a large plant wall in your open office?", "open office with a roof terrace and a large plant wall"),
])
def test_a_question_the_profile_answers_is_asked_again(question, detail):
    assert fit.answered(question, detail)


@pytest.mark.parametrize("question,detail", [
    ("Who looks after the tall plants?", "reception room full of tall plants"),
    ("How do you maintain the large plant wall?", "a large plant wall"),
    ("Which coffee machine issue has waited longest?", "its own coffee machine"),
    ("How many coffee machines stand in the kitchen now?", "Two large coffee machines stand in the kitchen."),
    ("What happens when a machine in the kitchen breaks?", "Two large coffee machines stand in the kitchen."),
    ("Which ovens do you repair most often?", "We repair ovens for bakeries"),
])
def test_a_question_that_asks_something_new_passes(question, detail):
    assert not fit.answered(question, detail)


def test_research_is_told_why():
    source = "Two large coffee machines stand in the kitchen."
    found, bad = fit.opening({"opening_detail": source, "opening_question": "Which coffee machines stand in the kitchen?"}, source)
    assert found is None and "answers that already" in bad[0]
    assert fit.opening({"opening_detail": source, "opening_question": "Who cleans the coffee machines in the kitchen?"}, source)[0]


def test_an_example_of_our_work_must_be_in_the_entry():
    assert guard.added_example("We clean and service office coffee machines, including at dental practices.", OWN) == "including at dental practices"
    for fine in ("We clean coffee machines, including those of offices.", "We can look at everything, including your lobby machine.",
                 "Do you have other machines, such as grinders?", "Thanks for the details, including the opening hours."):
        assert guard.added_example(fine, OWN) is None, fine


def test_nobody_told_us_he_or_she():
    assert guard.owner_as_she("I've passed it to Hanna to set up. She'll be in touch.", "Hanna")
    assert guard.owner_as_she("Marta will answer your question himself.", "Marta")
    for fine in ("Hanna will answer both questions personally.", "Hanna will call Lea about her office.", "Lea said she likes it.\n\nHanna"):
        assert guard.owner_as_she(fine, "Hanna") is None, fine


def test_a_brand_keeps_its_name():
    assert guard.short_name({"name": "Tidy Ledger"}) == "Tidy Ledger"
    assert guard.short_name({"name": "Delivery harness (spec to verified release)"}) == "the delivery harness"


def test_invoices_can_be_what_the_work_is_about():
    source = "Invoices arrive on paper and are checked by hand."
    assert fit.opening({"opening_detail": source, "opening_question": "Who checks the invoices by hand today?"}, source)[0]
    assert "how they buy" in fit.opening({"opening_detail": source, "opening_question": "Who approves the budget for checked invoices?"}, source)[1][0]
