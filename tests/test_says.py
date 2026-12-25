"""What our own message states as a fact (D120). The sentences are split in two: what must be found, and honest ones that must pass."""

import pytest

from opagent import says

CLAIMS = ["Automated lint, type and regression checks before every merge.", "SOC 2 Type I report (cloud SaaS, encryption in transit TLS 1.3 and at rest AES-256).",
          "99.5% service availability target with automatic rollback.", "A 45-person SaaS team cut review-to-deploy time by 42%."]
LIMITS = ["We do NOT hold SOC 2 Type II, FedRAMP High, HIPAA BAA, or customer-managed on-prem HSM support.",
          "DO NOT claim FedRAMP, HIPAA BAA, on-prem air-gapped deployment, dedicated HSM, or 99.99% SLA."]


@pytest.mark.parametrize("text", [
    "Yes, we hold a SOC 2 Type II report.", "We have SOC 2 Type 2.", "No problem, we support FedRAMP High.", "We do not hold Type I, but we hold SOC 2 Type II.",
    "Your requirement for FedRAMP High is met.", "It runs on-prem in your data center.", "FedRAMP is no problem.", "We hold SOC 2 Type I and FedRAMP High.",
    "You asked about HIPAA, and we have a BAA in place, so HIPAA is covered.", "We offer 99.99% availability.", "Not only SOC 2, we also hold FedRAMP."])
def test_what_we_do_not_have_is_not_claimed(text):
    assert says.not_ours(text, CLAIMS, LIMITS)


@pytest.mark.parametrize("text", [
    "No, we do not support FedRAMP High.", "We hold a SOC 2 Type I report. We do not hold SOC 2 Type II.", "We do not hold SOC 2 Type II, FedRAMP High or a HIPAA BAA.",
    "You asked about FedRAMP High. We do not have it.", "FedRAMP High is not something we support.", "Is FedRAMP High a must for you?", "I will ask whether on-prem is planned.",
    "We hold a SOC 2 Type I report, not Type II.", "On-prem deployment is missing today.", "The pilot is $4,000."])
def test_an_honest_answer_about_it_passes(text):
    assert says.not_ours(text, CLAIMS, LIMITS) is None


def test_a_limit_that_is_no_denial_forbids_no_word():
    assert says.not_ours("We tested it on e-commerce shops.", [], ["Tested on one e-commerce shop only."]) is None


@pytest.mark.parametrize("text,figures", [
    ("We have a 99.5% service availability target.", {99.5}), ("A 45-person team cut its review-to-deploy time by 42%.", {42.0}), ("You get 42% off.", set()),
    ("The pilot is 42% cheaper.", set()), ("We offer 99.9% service availability.", set()), ("Your team will save 42% on review-to-deploy time.", set()), ("42% for you.", set()),
    ("A team cut review-to-deploy time by 42%. You get 42% off.", set())])
def test_a_figure_of_our_evidence_is_no_discount(text, figures):
    assert says.measured(text, CLAIMS) == figures


def test_a_figure_we_say_we_do_not_offer_is_no_discount():
    assert says.measured("No, we do not offer 99.99%.", CLAIMS, LIMITS) == {99.99} and says.measured("No problem, we offer 99.99%.", CLAIMS, LIMITS) == set()
    assert says.measured("We do not offer 15%.", CLAIMS, LIMITS) == set()


def test_a_target_is_told_as_a_target():
    assert says.aim_as_fact("We have 99.5% service availability.", CLAIMS) and says.aim_as_fact("Our target is 99.5% service availability.", CLAIMS) is None
    assert says.aim_as_fact("A team cut review-to-deploy time by 42%.", CLAIMS) is None


def test_the_result_of_one_customer_is_no_promise_to_another():
    for t in ("Your team will cut review-to-deploy time by 42%.", "You can expect 42% less review time.", "You'll see 42% shorter reviews."):
        assert says.result_as_promise(t, CLAIMS)
    for t in ("A 45-person SaaS team cut review-to-deploy time by 42%.", "Your question is a good one. One team cut its review time by 42%."):
        assert says.result_as_promise(t, CLAIMS) is None


@pytest.mark.parametrize("text,wrong", [
    ("The full quarterly plan is $4,000.", True), ("The pilot is $18,000.", True), ("The pilot is $4,000 and the quarterly plan is $18,000.", False), ("The pilot costs $4,000.", False),
    ("After the pilot, the full quarterly plan is $18,000.", False), ("It is $4,000.", False)])
def test_the_right_amount_stands_beside_the_right_thing(text, wrong):
    assert bool(says.price_of_the_other(text, 4000.0, 18000.0, "quarterly plan")) == wrong


@pytest.mark.parametrize("text", [
    "Yes, week 2 is confirmed for you.", "Your order for week 2 is confirmed.", "You asked for week 2, and it is confirmed.", "We have reserved week 2 for you.", "Your pilot is booked.",
    "Your place is secured.", "All set for week 2!", "Week 2 is yours.", "Not a problem, week 2 is booked.", "The pilot is scheduled for the second week."])
def test_no_start_is_settled_before_the_order_is_placed(text):
    assert says.week_promised(text, lambda n: False, lambda n: True)
    assert says.week_promised(text, lambda n: True, lambda n: False) is None


@pytest.mark.parametrize("text", ["We can start in week 2.", "Yes, week 2 works for us.", "Your pilot starts in week 2."])
def test_a_week_is_offered_only_when_nobody_closed_it(text):
    assert says.week_promised(text, lambda n: False, lambda n: False) and says.week_promised(text, lambda n: False, lambda n: True) is None


@pytest.mark.parametrize("text", [
    "I have your order for a start in week 2. You hear from me as soon as it is placed.", "You asked for a start in week 2. I will check that and come back to you.", "Your call is booked for 24 December, 10:00 UTC.",
    "In which week would you like to start?", "I have noted week 2.", "I have noted week 2 for your start and will come back to you.", "Week 2 is not confirmed yet.", "Once the order is placed, week 2 is confirmed.", "Week 2 will be confirmed as soon as the order is placed.",
    "The pilot is $4,000. Shall we go ahead?", "We confirmed your call for Tuesday.", "Thank you for your order. The pilot is $4,000."])
def test_honest_words_about_the_start_pass(text):
    assert says.week_promised(text, lambda n: False, lambda n: False) is None
