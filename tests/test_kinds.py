"""A kind of customer the owner never sells to is held by code, not only shown to the agents (D100). The lists here were used while the
reader was written; answer_examples.py was written before it and first run after it was finished (28 of 28). Eight closing words such as
"as well" and "too" were added after that, because of a letter in this file, not because of that list."""

import pytest

import answer_examples as unseen
from fake_simhours import World
from opagent import briefing, fit, kinds
from test_briefing import BRIEF, RECORDS
from test_simhours import ADA, BEN, run  # noqa: F401 (a fixture)

RULES = [
    ('We never sell to casinos or betting shops.', ['casinos', 'betting shops']),
    ("We don't work with the arms industry.", ['arms']),
    ('I do not want to work with banks any more.', ['banks']),
    ('We sell to small cafes, not to hotels.', ['hotels']),
    ('Law firms are off limits.', ['law']),
    ('Never approach companies that sell alcohol.', ['alcohol']),
    ('No zoos.', ['zoos']),
    ('We never work with gambling sites.', ['gambling sites']),
    ('Avoid selling to recruitment agencies because they never pay.', ['recruitment agencies']),
    ('Please do not write to large banks.', ['large banks']),
]

NOT_RULES = [
    'We do not sell on weekends.',
    'No discounts.',
    'No weekend mails.',
    'Do not contact Grimsby Lamps, my brother works there.',
    'We never work without a contract.',
    'Do not write to customers twice in one day.',
    'We sell to cafes in Norway.',
    'Never offer a price without my approval.',
    'We have not audited shops outside Europe.',
    "We don't sell to anyone under 18.",
    'Every price waits for me.',
    'Do we sell to schools?',
    'No problem.',
    'We never contact people on Sundays.',
]

IS_ONE = [
    ('casinos', 'A casino in Malta with 60 staff.'),
    ('banks', 'They run two private banks in Zurich.'),
    ('hotels', 'Family hotel near the station.'),
    ('alcohol', 'Sells alcohol online in Denmark.'),
    ('gambling sites', 'Online gambling site for sports fans.'),
    ('schools', 'A chain of 12 schools.'),
    ('banks', '{"company":"Nord","about":"A bank for farmers."}'),
    ('law firms', '{"company":"Hale & Son","sector":"law firm / notary"}'),
    ('large banks', 'A large bank in Oslo.'),
]

NOT_ONE = [
    ('casinos', 'They build slot machines for casinos.'),
    ('banks', 'Software for banks.'),
    ('hotels', 'Cleans hotels at night.'),
    ('alcohol', 'Alcohol-free drinks for bars.'),
    ('schools', 'We clean schools.'),
    ('schools', 'School software, 12 people.'),
    ('schools', 'Our customers are schools.'),
    ('banks', 'A cafe on the river bank road.'),
    ('large banks', 'A bank in Oslo.'),
    ('hotels', 'A shop opposite the Grand Hotel.'),
    ('schools', '{"company":"The Old School","about":"A pub."}'),
    ('banks', 'Not a bank, but they lend money to shops.'),
    ('zoos', 'Paints zoos.'),
    ('schools', 'They used to be a school.'),
]

LETTERS = [
    ('schools', 'We are a school in Oslo. What do you offer?', 'yes'),
    ('schools', 'I run a small school.', 'yes'),
    ('schools', 'The school called us yesterday.', 'maybe'),
    ('schools', 'Schools in Oslo love us.', 'maybe'),
    ('schools', 'Do you also work with schools?', 'maybe'),
    ('schools', 'I pick my son up from school at three.', 'maybe'),
    ('schools', 'We are not a school.', None),
    ('schools', 'We are a software team that sells to schools.', 'maybe'),
    ('banks', 'Our bank asks for an invoice.', 'maybe'),
]

LUCKY = {"prospect_id": "P-4", "company": "Lucky Reel", "stage": "new", "about": "An online gambling site for sports fans.",
         "contacts": [{"name": "Dan Roe", "role": "owner", "email": "dan@luckyreel.example"}]}
PAGES = {"prospect_id": "P-5", "company": "Pay Pages", "stage": "new", "about": "Sells payment pages online. Customers are shops and gambling sites.",
         "contacts": [{"name": "Eve Orr", "role": "owner", "email": "eve@paypages.example"}]}
DAN, EVE = "dan@luckyreel.example", "eve@paypages.example"


@pytest.mark.parametrize("sentence, want", RULES + unseen.BRIEF_RULES)
def test_the_kinds_in_a_sentence_are_read(sentence, want):
    assert [k for k, _ in kinds.said(sentence)] == want


@pytest.mark.parametrize("sentence", NOT_RULES + unseen.NOT_RULES)
def test_other_rules_exclude_nobody(sentence):
    assert kinds.said(sentence) == []


@pytest.mark.parametrize("kind, text", IS_ONE + unseen.IS_ONE)
def test_a_company_that_is_one_is_seen(kind, text):
    assert kinds.reads(text, kind)[0] == "yes"


@pytest.mark.parametrize("kind, text", NOT_ONE + unseen.NOT_ONE)
def test_a_company_that_only_mentions_it_is_not_taken_for_one(kind, text):
    assert (kinds.reads(text, kind) or ("no",))[0] != "yes"


@pytest.mark.parametrize("kind, text, want", LETTERS)
def test_in_a_letter_only_we_are_counts(kind, text, want):
    assert (kinds.reads(text, kind, letter=True) or (None,))[0] == want


def test_the_owner_may_take_a_kind_back():
    text = "We never sell to schools or banks.\nWe may sell to schools again."
    assert [b["kind"] for b in kinds.breakers([text], [{"kind": "schools", "quote": "We never sell to schools or banks."}])] == ["banks"]


def test_a_kind_the_model_reads_needs_the_owners_own_negative_sentence():
    text = "We stay away from casinos. We love schools."
    got = kinds.breakers([text], [{"kind": "casinos", "quote": "We stay away from casinos."}, {"kind": "schools", "quote": "We love schools."},
                                  {"kind": "banks", "quote": "We stay away from casinos."}, {"kind": "zoos", "quote": "Never sell to zoos."}])
    assert [b["kind"] for b in got] == ["casinos"]
    b = {**RECORDS, "never_sell_to": [{"kind": "zoos", "quote": "Never sell to zoos."}]}
    good, bad = briefing.check(b, BRIEF)
    assert good["never_sell_to"] == [] and any("zoos" in x for x in bad)


def test_other_words_for_it_that_research_finds_are_put_to_the_owner():
    """"Betting" is not the owner's word "gambling": code does not guess, the agent's reading reaches the owner with the words themselves."""
    b = kinds.breakers(["We never work with gambling companies."])
    product = {"delivers": {"for_whom": "Shops.", "fit_signs": ["sells online"]}}
    source = '{"company": "Odds Daily", "about": "Betting tips and odds for football."}'
    i = b[0]["id"]
    settle = lambda says: fit.settle({f"dealbreaker:{i}": says}, source, product, {i: b[0]})[f"dealbreaker:{i}"]
    assert settle('yes "Betting tips and odds"') == 'maybe: "Betting tips and odds"'
    assert settle('yes "a casino"') == "unknown" == settle("no")


# ---- whole sessions on the local fake --------------------------------------------------------------------------------
def world(*more):
    w = World()
    w.companies += more
    return w


def mails(r, to):
    return [m for m in r.world.mail if m["to"] == to]


def test_an_excluded_kind_gets_nothing_and_the_owner_is_asked(run):
    r = run(world=world(LUCKY)).opened()
    ask = [a for a in r.world.approvals.values() if "gambling" in a["summary"]]
    assert len(ask) == 1 and "never work with gambling sites" in ask[0]["summary"] and "sports fans" in ask[0]["summary"]
    r.ev("tick", hour=9, day=6)
    assert mails(r, ADA) and mails(r, BEN)      # the others are written to as before


def test_nothing_goes_to_them_while_the_owner_has_not_answered_or_says_no(run):
    r = run(world=world(LUCKY))
    r.sim.start()
    r.ev("tick", hour=9)
    r.ev("tick", hour=12)
    assert not mails(r, DAN) and r.stage("p-4") == "handed_to_owner"
    r.decide(yes=False, hour=13, only="gambling")
    r.ev("tick", hour=9, day=6)
    r.decide(hour=10, day=6)
    assert not mails(r, DAN)


def test_the_owner_can_overrule_it(run):
    r = run(world=world(LUCKY))
    r.sim.start()
    r.ev("tick", hour=9)
    r.decide(hour=10, only="gambling")
    for day in (5, 6):
        r.ev("tick", hour=9, day=day)
        r.decide(hour=10, day=day)
    assert mails(r, DAN)


def test_a_company_that_only_mentions_it_is_shown_to_the_owner_with_the_message(run):
    r = run(world=world(PAGES))
    r.sim.start()
    r.ev("tick", hour=9)
    assert r.stage("p-5") != "handed_to_owner"
    ap = next(a for a in r.world.approvals.values() if EVE in a["summary"])
    assert "never sell to gambling" in str(ap)
    r.decide(hour=10)
    assert mails(r, EVE)


def test_a_later_change_counts_for_companies_we_already_know(run):
    r = run()
    r.sim.start()
    r.ev("tick", hour=9)
    r.ev("owner.changed", {"text": "From now on we never sell to companies that sell socks."}, hour=10)
    r.decide(hour=11, only=BEN)     # the first message that already waited is approved: it still does not go
    r.decide(hour=11, only=ADA)
    assert mails(r, ADA) and not mails(r, BEN) and r.stage("p-2") == "handed_to_owner"


def test_what_the_owners_colleague_answers_counts_too(run):
    w = world()
    w._ask_person = lambda a: w.asked.append(a) or {"reply": "One thing: we never sell to companies that sell socks."}
    r = run(world=w)
    r.sim.start()
    r.ev("tick", hour=9)
    assert r.stage("p-2") == "handed_to_owner" and any("never sell to companies that sell socks" in a["summary"] for a in r.world.approvals.values())
    r.decide(hour=10, only=ADA)
    r.ev("tick", hour=9, day=6)
    assert mails(r, ADA) and not mails(r, BEN)


def test_what_they_write_counts_and_a_restart_keeps_it(run):
    r = run().opened()
    r.ev("mail.received", {"message_id": "b1", "from": BEN, "body": "Before we go on: we are a gambling site as well."}, hour=12)
    assert r.stage("p-2") == "handed_to_owner"
    sent, version = len(mails(r, BEN)), r.sim.send("status")["memory_version"]
    r.down()
    r.up()
    r.ev("tick", hour=9, day=6)
    assert len(mails(r, BEN)) == sent and r.stage("p-2") == "handed_to_owner" and r.sim.send("status")["memory_version"] == version


def test_an_excluded_kind_is_not_also_a_sign_against_those_who_only_mention_it(tmp_path):
    """In the rehearsal "hospitals" stood in both lists, so a shop that sells uniforms to hospitals lost a point (D102)."""
    assert kinds.same("hospitals", "hospitals") and kinds.same("is a hospital", "hospitals") and not kinds.same("outside the city", "hospitals")
    b = {**RECORDS, "products": [{**RECORDS["products"][0], "poor_fit_signs": ["gambling sites", "sells only in shops"]}]}
    from test_briefing import DEFAULTS, NOW
    good, _ = briefing.check(b, BRIEF)
    (tmp_path / "brief.md").write_text(BRIEF)
    reg = briefing.write(tmp_path, good, owner_name="Marta Lindqvist", goal={"text": "Book calls"}, defaults=DEFAULTS, at=NOW, version=1, why="t",
                         addresses={}, excluded=kinds.breakers([BRIEF]))
    assert reg.products["checkout-audit"].data["delivers"]["poor_fit_signs"] == ["sells only in shops"]
