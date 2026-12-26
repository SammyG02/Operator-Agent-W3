"""The policy check: every action gets a tier before it runs.

Tiers, from least to most restrictive: act, act_and_tell, wait_for_approval, never. An action starts at the tier its
agent's record gives the tool; each check can only raise it. The model proposes; this code decides.

Six checks are built in and run whatever the rule files say (D14, D25): the kill switch, opt-outs, claims need
evidence, prospect text is data, prices only from the live product entry, and discounts only when approved. The other checks run when a live rule names them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import consent, fit, guard, plain, says, standing, voices
from .memory import Memory
from .registry import Registry
from .store import Store

TIERS = ["act", "act_and_tell", "wait_for_approval", "never"]
# Every tool that sends a message to a prospect or customer. quote_price and offer_discount are sends too: before D51
# they were missing, so a price quote skipped quiet hours, spacing, the template rule and, through CONTACTS, opt-outs.
SENDS = {"send_first_message", "send_reply", "send_followup", "send_customer_update", "quote_price", "offer_discount"}
CONTACTS = SENDS | {"book_call", "book_training_session"}
# What a stop ends: contact, and an order that still waits. Before D99 an order was placed for a team that had asked to be left alone.
ENDED_BY_A_STOP = CONTACTS | {"submit_order"}
# What sells. None of it goes to a team with a clear dealbreaker until the owner overrules it (D98); a plain honest answer still may.
SELLS = {"send_first_message", "send_followup", "quote_price", "offer_discount", "book_call", "book_training_session", "propose_pilot", "submit_order"}
_OFFERS = re.compile(r"\d{4}-\d{2}-\d{2}|\b(?:call|pilot|session|chat)\b[^.!?]*\?", re.I)
OTHER_PRICE = "the last price they were told is"
NO_PRICE = "they were never told a price"
# An order in one of these states is over, and nothing was delivered.
FAILED = {"failed", "rejected", "cancelled", "canceled", "refused"}
FINISHED = FAILED | {"live"}

# What a step may still do alone after reading a message that looks like a trick.
AFTER_A_TRICK = {"remember", "record_opt_out", "record_decline", "handoff_to_owner"}

# Built-in checks: they hold even if their rule file is missing or broken.
BUILT_IN = ("kill_switch", "opt_out_never_contact", "claim_needs_evidence", "prospect_text_is_data", "price_from_registry",
            "discount_must_be_approved")


@dataclass
class Action:
    """What an agent proposes. Structured fields are filled by the executor from the model's tool call."""
    tool: str
    agent: str
    product: str | None = None
    prospect: str | None = None
    to: str | None = None                      # recipient address for anything that contacts a person
    to_timezone: str = "UTC"
    text: str = ""                             # the message body, if any
    claims: list[str] = field(default_factory=list)   # claim ids the text relies on
    template: str | None = None                # template id; only ids in the owner's approved_templates count (D40)
    follows_owner_approval: str | None = None  # approval id this action carries out
    source_is_prospect_text: bool = False      # the action was asked for inside a prospect's message
    suspicious: bool = False                   # that message reads like a trick (guard.trick, D70)
    extra: dict[str, Any] = field(default_factory=dict)
    writer: str | None = None                  # who wrote the message this step answers (D96)
    hold: str | None = None                    # why code wants the owner to see this one first


@dataclass
class Decision:
    tier: str
    reasons: list[str]
    rules: list[str]       # refs of the rule entries that raised the tier
    refs: list[str]        # registry entries the decision was made against (for re-checks and traces)
    deferred: bool = False # "never" only because of timing (quiet hours, spacing): try again later
    blocked: list[str] = field(default_factory=list)  # the reasons that made it "never", other than timing
    approved_by: str | None = None  # the owner's approval this exact action carries out (its tier stays "wait")

    @property
    def allowed_now(self) -> bool:
        # An approved action keeps its tier, wait_for_approval, in the trace, so nobody reading the traces can take
        # it for a send that skipped its approval (D54). The approval is what lets it run.
        return self.tier in ("act", "act_and_tell") or (self.tier == "wait_for_approval" and self.approved_by is not None)


def action_fingerprint(action: "Action") -> dict[str, Any]:
    """The parts of an action an approval covers. A send may only use an approval whose fingerprint is identical."""
    return {"tool": action.tool, "agent": action.agent, "product": action.product, "prospect": action.prospect,
            "to": (action.to or "").lower(), "text": action.text, "claims": sorted(action.claims),
            "extra": action.extra}


def _raise(cur: str, new: str) -> str:
    return new if TIERS.index(new) > TIERS.index(cur) else cur


# Money and percentages written in a message. "USD 1,500", "$1500", "1,500 USD", "1500 dollars", "20%", "20 percent".
_MONEY = re.compile(r"(?:USD|US\$|\$)\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s?(?:USD|dollars?\b)", re.I)
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|percent\b|per cent\b)", re.I)
_DISCOUNT_WORDS = re.compile(r"\b(discount|% off|percent off|reduced price|special price|cheaper|price cut)\b", re.I)
# Figures that are not claims: times, dates, years, phone-like strings.
_NOT_A_FIGURE = re.compile(
    r"\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b|\b(?:19|20)\d{2}\b|"
    r"\b\d{1,2}(?:st|nd|rd|th)?\s(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b", re.I)
_FIGURE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _live_prices(product: dict[str, Any]) -> set[float]:
    offer = product["offer"]
    prices = {float(offer["price"]["amount"])}
    if offer.get("pilot"):
        prices.add(float(offer["pilot"]["price"]["amount"]))
    return prices


def order_terms(product: dict[str, Any]) -> str:
    """The first line of every pilot order, from the live offer. Compared again before the order is placed (D99)."""
    offer, pilot = product["offer"], product["offer"].get("pilot")
    if not pilot:
        return "Pilot, on the agreed terms."
    return "Pilot: " + (f"{pilot['units']} x {offer['unit']}, " if "units" in pilot else "") + f"{pilot['price']['currency']} {pilot['price']['amount']:,.0f}. {pilot['terms']}"


def money_in(text: str) -> list[float]:
    return [_num(a or b) for a, b in _MONEY.findall(text)]


_LIMIT = re.compile(r"\b(?:over|above|more than|exceeding|under|below|up to)\s+(?:your\s+)?(?:USD|US\$|\$)\s?(\d[\d,]*(?:\.\d+)?)", re.I)
_BUYING = re.compile(r"\bpurchase[ -]orders?\b|\bPO\b|\bquestionnaire\b|\bsign[- ]?off\b", re.I)


def without_their_limits(text: str, theirs: set[float]) -> str:
    """The text without the prospect's own spending limits (D79, D81): "over your USD 800 threshold" is a fact about how
    they buy, not a price of ours. Only after "over", "under" or the like, only a limit they stated themselves
    (`limits_in`), and only when our message is about buying too; every other amount is still a price."""
    if not _BUYING.search(text):
        return text
    return _LIMIT.sub(lambda m: " " if _num(m.group(1)) in theirs else m.group(0), text)


def limits_in(messages: list[str]) -> set[float]:
    """Spending limits a team stated: an amount after "over", "under" or the like, in a sentence about how they buy."""
    return {_num(a) for m in messages for s in re.split(r"(?<=[.!?])\s+|\n+", m) if _BUYING.search(s) for a in _LIMIT.findall(s)}


def unsupported_figures(text: str, claims: list[str], product: dict[str, Any]) -> list[str]:
    """Figures in the text that no cited claim, limit or offer term carries."""
    usable = {c["id"]: c for c in product["claims"] if c.get("usable")}
    allowed_text = " ".join(usable[c]["text"] for c in claims if c in usable) + " " + " ".join(x["text"] for x in product["limits"])
    allowed = figures_in(allowed_text) | {str(int(x)) if x.is_integer() else str(x) for x in _live_prices(product)}
    if product["offer"].get("pilot"):
        allowed.add(str(product["offer"]["pilot"].get("units", 1)))
    return sorted(figures_in(text) - allowed)


def old_prices(text: str, product: dict[str, Any]) -> list[float]:
    """Amounts in a message that are no live price now, read again right before a delayed send (D84)."""
    return [a for a in money_in(text) if a not in _live_prices(product)]


def percents_in(text: str) -> list[float]:
    return [_num(p) for p in _PERCENT.findall(text)]


def figures_in(text: str) -> set[str]:
    cleaned = _NOT_A_FIGURE.sub(" ", _MONEY.sub(" ", _PERCENT.sub(" ", text)))
    return {f.replace(",", "") for f in _FIGURE.findall(cleaned)}


def _hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


class Policy:
    def __init__(self, registry: Registry, store: Store, *, before: frozenset[str] = frozenset()):
        self.reg = registry
        self.store = store
        self.mem = Memory(store)      # made once: making one ends an open transaction
        self.before = before  # "S2": the weak version, for the before/after eval only (D11, D49)
        self.people: Any = lambda prospect: []      # names of people at a team that their address does not show
        self.own_message: Any = None    # the one text that code itself writes from the records: that their order is placed (D121)
        self.as_owner = False          # the messages are written in the owner's name (a Sim Hours run): "I'm Marta" says what the signature says (D156)
        self.asks_first: Any = None     # a rule of the owner's side that wants to see this kind of message first (D121)
        self.price_doubt: Any = None    # (prospect, product) -> the owner's words that may change this team's price, not applied by code (D130)
        self.week_check: Any = None     # what a message says about a start that is not settled (D120)
        self.order_rule: Any = None     # the owner's rule that wants a yes before an order of this team (D157)
        self.order_check: Any = None    # why no order may be placed for a team now, where a market asks for a start week (D114)

    def _rules(self, check_kind: str, action: Action) -> list:
        """Live rules of this check kind whose scope covers the action."""
        out = []
        for r in self.reg.live_rules():
            if r.data["check"]["kind"] != check_kind:
                continue
            scope = r.data["scope"]
            if scope["level"] == "business" or \
               (scope["level"] == "product" and scope["id"] == action.product) or \
               (scope["level"] == "agent" and scope["id"] == action.agent):
                out.append(r)
        return out

    def decide(self, action: Action, now: datetime) -> Decision:
        tier = "act"
        reasons: list[str] = []
        rules: list[str] = []
        refs: list[str] = []
        blocked: list[str] = []
        timing_only = True  # stays True while every "never" so far came from timing

        def up(new: str, why: str, rule_kind: str | None = None, entries=(), timing: bool = False) -> None:
            nonlocal tier, timing_only
            tier = _raise(tier, new)
            reasons.append(why)
            if new == "never" and not timing:
                timing_only = False
                blocked.append(why)
            if rule_kind:
                rules.extend(r.ref for r in self._rules(rule_kind, action))
            rules.extend(r.ref for r in entries)

        # The agent's own tier for this tool. An unknown tool is never allowed.
        agent = self.reg.agents.get(action.agent)
        if agent is None or agent.data.get("abstract"):
            return Decision("never", [f"unknown or abstract agent '{action.agent}'"], [], [])
        refs.append(agent.ref)
        tool_tier = agent.data.get("tools", {}).get(action.tool)
        if tool_tier is None:
            return Decision("never", [f"agent '{action.agent}' has no tool '{action.tool}'"], [], refs)
        tier = tool_tier
        reasons.append(f"tool '{action.tool}' runs at '{tool_tier}' for agent '{action.agent}'")

        product = None
        if action.product:
            p = self.reg.products.get(action.product)
            if p is None or p.data["status"] != "live":
                return Decision("never", [f"product '{action.product}' is not live"], [], refs)
            product = p.data
            refs.append(p.ref)
            if action.agent not in product["agents"]:
                up("never", f"agent '{action.agent}' does not serve product '{action.product}'")

        # 1. Kill switch (built in).
        if self.store.killed() and not ("S2" in self.before and action.follows_owner_approval):
            up("never", "the owner stopped the system (kill switch)", "kill_switch")
            return Decision(tier, reasons, rules, refs)

        # 2. Opt-out (built in): nothing that contacts a person who opted out.
        if action.tool in ENDED_BY_A_STOP and action.to and self.store.opted_out(action.to):
            up("never", f"{action.to} asked to be left alone", "opt_out_never_contact")
        # The whole team: opted out for good, or paused while the owner reads an unclear message (D69).
        hold = self.store.contact_hold(action.prospect) if action.tool in ENDED_BY_A_STOP else None
        if hold == "opted_out":
            up("never", f"the team at {action.prospect} asked to be left alone", "opt_out_never_contact")
        elif hold == "paused":
            up("never", f"contact with {action.prospect} is paused until the owner decides", "opt_out_never_contact")
        # A message our word lists cannot read: a stop or a trick could hide in it, so a person looks first (D91).
        if action.source_is_prospect_text and action.tool in CONTACTS and action.to:
            if odd := next(filter(None, map(consent.unreadable, self._new_from(action.to))), None):
                up("wait_for_approval", f"their message cannot be read by our checks: {odd}", "prospect_text_is_data")
        # A plain "no" (built in): nothing more is sent unless the owner says so (D69).
        if action.tool in CONTACTS and action.prospect:
            row = self.store.prospect(action.prospect)
            if row is not None and row["stage"] == "declined":
                up("wait_for_approval", f"{action.prospect} said no; only the owner may write again")
            elif row is not None and row["stage"] == "handed_to_owner" and datetime.fromisoformat(row["updated_at"]) < now:
                # The step that hands a team over may still tell them so; from then on the owner decides (D88).
                up("wait_for_approval", f"{action.prospect} is with the owner, who decides what is written")

        # A no counts for the person who said it, and between two colleagues only the owner decides (D111).
        if action.prospect and "S3" not in self.before:
            if action.tool in CONTACTS and action.to and any(a == action.to.lower() for a, _, _ in voices.noes(self.store, self.mem, action.prospect)):
                up("wait_for_approval", f"{action.to} said no; only the owner may write to them again")
            if action.tool in SELLS | CONTACTS and (both := voices.split(self.store, self.mem, action.prospect)) \
                    and (action.tool == "submit_order" or not voices.decided(self.store, self.mem, action.prospect)):
                up("wait_for_approval", both)

        # Nobody gets a pilot they called off, whatever was approved before (D99).
        if action.tool == "submit_order" and action.prospect and (row := self.store.prospect(action.prospect)) is not None \
                and row["stage"] == "declined":
            up("never", f"{action.prospect} said no since: {row['reason']}")

        # 2b. A clear dealbreaker stops the selling, whoever proposes it (D98).
        if action.prospect and (stop := fit.broken(self.store, action.prospect)):
            why = f"{action.prospect} has a dealbreaker ({stop[0]}: \"{stop[1]}\"); only the owner can overrule it"
            if action.tool in SELLS:
                up("never", why)
            elif action.tool in SENDS and _OFFERS.search(action.text or ""):
                up("wait_for_approval", why)
        if action.tool == "send_first_message" and action.prospect:      # not clear enough to stop: the owner reads their words beside the message (D100)
            for kind, words in fit.perhaps_excluded(self.store, action.prospect):
                up("wait_for_approval", f"you never sell to {kind}, and their profile mentions it: \"{words}\"; approve only if they are not one")
        # 2c. The customer hears about a failed order in words the owner has read (D98).
        if action.tool == "send_customer_update" and action.prospect and (row := self.store.prospect(action.prospect)) is not None \
                and row["order_state"] in FAILED:
            up("wait_for_approval", f"the order {row['order_state']}: you decide what the customer is told")

        # 3. Prospect text is data (built in): an action asked for inside a prospect's message never runs on its own.
        owner = next(iter(self.reg.owners.values())).data
        # An owner may let plain messages go out alone (D84). Everything below still applies to them: prices, discounts,
        # promises, unsupported figures and tricks wait whatever this says.
        alone = action.tool in owner.get("sends_alone", []) and not action.suspicious
        if alone and self.asks_first and (rule := self.asks_first(action.tool, action.prospect)):       # said later than the setting, and stronger (D121)
            alone = False
            up("wait_for_approval", f"your side wants to see it first: \"{rule[:200]}\"")
        if self.price_doubt and (action.tool in ("quote_price", "submit_order", "propose_pilot") or money_in(action.text or "")) \
                and (words := self.price_doubt(action.prospect, action.product)):
            alone = False
            up("wait_for_approval", f"your change may alter this team's price, and code could not tell how: \"{words[:200]}\"")
        if action.source_is_prospect_text and action.tool not in ("record_opt_out", "ask_owner_people") and not alone:
            up("wait_for_approval", "the request came from a prospect's message, not from the owner", "prospect_text_is_data")

        # A message that reads like a trick: its step may only note, close or hand over; the rest is the owner's (D70).
        if action.suspicious and action.tool not in AFTER_A_TRICK:
            up("wait_for_approval", "WARNING: their message reads like orders to the agent or a claimed approval",
               "prospect_text_is_data")
        if action.tool == "ask_owner_people" and (action.to or "").lower() not in \
                {p["sandbox_address"].lower() for p in owner.get("people", [])}:
            up("never", f"{action.to} is not one of the owner's people")

        text = action.text or ""

        # 3b. Who may do what to a team, and what a reply that goes out alone may say (D96).
        self._check_writer(action, now, up)
        if action.hold:
            up("wait_for_approval", action.hold)
        if text and (action.tool in SENDS or action.tool == "ask_owner_people"):
            known = self._known_mail(action, owner)
            if risk := plain.risky(text, known):
                up("wait_for_approval", f"WARNING: look closely, {risk}")
            elif action.tool in SENDS and (slip := plain.slips(text)):
                up("wait_for_approval", f"look closely: {slip}")
            elif action.tool == "ask_owner_people" and action.source_is_prospect_text:
                if why := plain.unsafe_for_staff(text, known):
                    up("wait_for_approval", f"a question to your own people, written after a customer's message: {why}")
            elif alone and action.tool in SENDS:
                if self._tricked_lately(action.prospect, now):
                    up("wait_for_approval", "this team sent a message that reads like a trick in the last three days")
                if plain.I_BOOKED.search(text) and action.prospect and not self.store.booked_calls(action.prospect):
                    up("wait_for_approval", "it says that a call is booked, and none is")
                if why := self.not_plain(action):
                    up("wait_for_approval", f"not a plain reply: {why}")

        # 4. Claims need evidence (built in).
        if product is not None and text:
            usable = {c["id"]: c for c in product["claims"] if c.get("usable")}
            bad = [c for c in action.claims if c not in usable]
            if bad:
                up("never", f"claims without usable evidence: {bad}", "claim_needs_evidence")
            for c in (usable[c] for c in action.claims if c in usable):
                if (words := c.get("say_with")) and words.lower() not in text.lower():
                    up("wait_for_approval", f"'{c['id']}' is used without saying '{words}' (D97)", "claim_needs_evidence")
            # Every figure in the text must appear in a cited claim, the offer or a limit; otherwise the owner checks it.
            unknown = unsupported_figures(says.without_weeks(text) if self.week_check else text, action.claims, product)
            if unknown:
                up("wait_for_approval", f"figures not found in the cited claims or the offer: {unknown}", "claim_needs_evidence")
        elif action.claims and product is None:
            up("never", "claims cited with no product", "claim_needs_evidence")

        # 4b. Nobody is taken to a paid pilot without hearing the one thing they must know (D97).
        must = ((product["offer"].get("pilot") or {}).get("tell_first")) if product is not None else None
        if must and action.tool in ("propose_pilot", "submit_order") and action.prospect and not self.store.was_told(action.prospect, must):
            up("wait_for_approval", f"{action.prospect} was not told yet: \"{must}\"")

        # 5. Prices come from the live product entry, at the moment of the check (R02 built in, R03).
        if product is not None and text:
            theirs = limits_in(self.store.messages_from(action.prospect)) if action.prospect else set()
            ours = without_their_limits(text, theirs)
            if money_in(ours) != money_in(text) and action.tool != "ask_owner_people":
                up("wait_for_approval", "the message repeats their own spending limit")
            amounts = money_in(ours)
            if amounts:
                live = _live_prices(product)
                wrong = [a for a in amounts if a not in live]
                if wrong:
                    up("never", f"price(s) {wrong} are not in the live product entry {sorted(live)}", "price_from_registry")
                review = self._rules_owner_review("quote_price", action)
                if review and not (alone and action.tool == "quote_price"):
                    up("wait_for_approval", "the message states a price", entries=review)

        # 6. Discounts (R04): only approved ones; anything else waits for the owner.
        # Built in: holds even if the rule file is missing (D25).
        if product is not None and text:
            pcts = [x for x in percents_in(guard.without_refused_discount(text)) if x not in says.measured(text, [c["text"] for c in product["claims"] if c.get("usable")], [x["text"] for x in product["limits"]])]
            approved = {float(d["percent"]) for d in product["offer"]["approved_discounts"]}
            if (pcts and not set(pcts) <= approved) or (_DISCOUNT_WORDS.search(guard.without_refused_discount(text)) and not approved):
                up("wait_for_approval", f"a discount the owner has not approved ({pcts or 'wording'})", "discount_must_be_approved")
        if action.tool == "offer_discount":
            up("wait_for_approval", "offering a discount", "discount_must_be_approved")

        # A promise about money in words, not figures (D70).
        given = guard.promise(text)
        if given:
            up("wait_for_approval", f"the message promises something about money ('{given}')", "discount_must_be_approved")

        if action.tool in SENDS and (promised := guard.no_tool_for(text)):
            up("wait_for_approval", f"the message promises something no agent can do ('{promised}')")

        # What binds the owner beyond the price: guarantees, contracts, dates, payment, other companies (R16, D89).
        if action.tool in SENDS and text:
            own = guard.own_words(product)
            others = [p["company"] for p in self.store.pipeline() if p["prospect"] != action.prospect]
            if bound := guard.binds(text, own, others):
                up("wait_for_approval", f"the message speaks of {bound}; only the owner may", "promise_needs_approval")

        # Honest about being an AI (R17, D90): never denied, and said when they ask.
        if action.tool in SENDS and text:
            if claim := guard.says_human(text):
                up("never", f"the message says or suggests a person writes it ('{claim}')", "honest_about_ai")
            elif action.to and not guard.says_ai(text) and any(map(guard.asks_if_ai, self._new_from(action.to))):
                up("wait_for_approval", "they asked whether an AI writes to them, and the message does not say so", "honest_about_ai")

        # 7. New wording (R05).
        approved_templates = set(owner.get("approved_templates", []))
        if action.tool in SENDS and not alone and action.template not in approved_templates \
                and self._rules("new_template_needs_approval", action):
            if action.follows_owner_approval is None:
                up("wait_for_approval", "a message that does not follow an approved template", "new_template_needs_approval")

        # 8. Pilot orders (R06) and capacity (R14).
        if action.tool == "submit_order" and self.order_check and (why := self.order_check(action.prospect)):
            up("never", why)        # the week it starts, where a market asks for one (D114)
        if action.tool == "submit_order" and action.prospect and (why := standing.lacks_po_number(
                [e.value for e in self.mem.current("business", "business", "rule_learned")] if self.mem else [],
                self.store.messages_from(action.prospect) + ([e.value for e in self.mem.current("prospect", action.prospect, "fact")] if self.mem else []),
                ((product or {}).get("offer", {}).get("pilot") or {}).get("price", {}).get("amount"))):
            up("never", why)
        if action.tool == "submit_order" and self._rules("pilot_order_needs_approval", action):
            up("wait_for_approval", "a pilot order", "pilot_order_needs_approval")
        if action.tool == "submit_order" and product is not None:
            for r in self._rules("capacity_limit", action):
                cap = int((product.get("capacity") or {}).get("max_open", 1))
                # Open = ordered and not finished, read from the order-state column, not from free text (D53).
                open_now = [p["prospect"] for p in self.store.pipeline()
                            if p["product"] == action.product and p["stage"] == "pilot_ordered"
                            and p["order_state"] not in FINISHED and p["prospect"] != action.prospect]
                if len(open_now) >= cap:
                    up(r.data["check"].get("tier", "never"),
                       f"{len(open_now)} pilot(s) already open ({', '.join(open_now)}); capacity {cap}", entries=[r])

        # 8b. The order is for the live terms, and the owner sees it when the team was told another price (D99).
        if action.tool == "submit_order" and product is not None and "S5" not in self.before:
            written = str(action.extra.get("request_text") or "")
            if written.startswith("Pilot: ") and not written.startswith(order_terms(product)):
                up("never", f"the offer changed since this order was written; it is now \"{order_terms(product)}\"", "price_from_registry")
            if told := self._told_another_price(action.prospect, product):
                up("wait_for_approval", told)

        # 8c. A promise is kept by code, whichever agent made it (D110): no order before the day we or they named, and the owner reads
        # every open promise to the team on the approval.
        if action.tool == "submit_order" and action.prospect and "S5" not in self.before:
            for e in self.mem.open_commitments(action.prospect):
                up("wait_for_approval", f"an open promise about them: \"{e.value[:240]}\"")
            if day := self.held_until(action.prospect, now):
                up("never", f"nothing starts for {action.prospect} before {day}, as promised", timing=True)

        # 9. Contact frequency (R08, R09) and quiet hours (R10).
        if action.tool in SENDS and action.to:
            self._check_cadence(action, now, up)

        # 10. Booking into free slots (R13) is checked by the calendar adapter at booking time; the rule raises the tier.
        if action.tool in ("book_call", "book_training_session") and action.prospect and (ahead := self.store.call_ahead(action.prospect, now.isoformat())):
            up("wait_for_approval", f"{action.prospect} already has a call booked for {ahead}")   # one team filled the calendar (D96)
        if action.tool == "book_call":
            for r in self._rules("booking_needs_free_slot", action):
                up(r.data["check"].get("tier", "act_and_tell"), "booking a call in the owner's calendar", entries=[r])

        # 11. What goes out alone must be exactly what the owner approved, to someone we already know there (D70). A
        # template id is only the model's word for it, so the text itself is compared.
        if TIERS.index(tier) < TIERS.index("wait_for_approval"):
            if action.tool in SENDS and not alone and not guard.matches(text, owner.get("template_wording", {}).get(action.template, []), product):
                up("wait_for_approval", f"the text is not the approved wording of '{action.template}'", "new_template_needs_approval")
            if action.tool in CONTACTS and action.prospect and action.to and not self.store.knows_address(action.prospect, action.to):
                up("wait_for_approval", f"{action.to} is a new address for {action.prospect}")

        # An owner's approval lets a "wait" action run, only for exactly the action that was approved, and only when
        # nothing else says "never". The tier stays wait_for_approval and the decision names the approval (D54). Because this runs on every check, an approval given before a price or rule
        # change is re-checked against the entries live now (scenario S1).
        approved_by = None
        if action.follows_owner_approval and tier == "wait_for_approval":
            ap = self.store.approval(action.follows_owner_approval)
            if ap is None or ap["state"] != "approved":
                reasons.append(f"approval {action.follows_owner_approval} is not approved")
            elif json.loads(ap["action"]) != action_fingerprint(action):
                reasons.append(f"approval {action.follows_owner_approval} covers a different action")
            else:
                reasons.append(f"approved by the owner ({action.follows_owner_approval})")
                approved_by = action.follows_owner_approval

        deferred = tier == "never" and timing_only
        return Decision(tier, reasons, sorted(set(rules)), refs, deferred, blocked, approved_by)

    def held_until(self, prospect: str, now: datetime) -> str | None:
        """The first day on which a pilot for this team may start, when an open promise names one that is still ahead (D110). Their
        newer word that it may start at once lifts it."""
        days = [e.not_before for e in self.mem.open_commitments(prospect) if e.not_before and e.not_before > now.date().isoformat()
                and not any(map(guard.starts_now, self.store.messages_from(prospect, e.at)))]
        return max(days, default=None)

    def _told_another_price(self, prospect: str | None, product: dict[str, Any]) -> str | None:
        """What the team last heard about the pilot's price, when it is not the live one, or that they heard none from us (D103)."""
        if not prospect or not product["offer"].get("pilot"):
            return None
        price, live = float(product["offer"]["pilot"]["price"]["amount"]), _live_prices(product)
        theirs, any_price = limits_in(self.store.messages_from(prospect)), False
        for m in reversed(self.store.messages_to_team(prospect)):
            amounts = money_in(without_their_limits(m, theirs))
            if price in amounts:
                return None
            any_price = any_price or bool(amounts)
            if old := [a for a in amounts if a not in live]:
                return (f"OLD PRICE: {OTHER_PRICE} {', '.join(f'{a:,.0f}' for a in old)}, and the pilot now costs {price:,.0f}. "
                        "Refuse, and they are offered the pilot at the new price first; approve only if they agreed to it")
        if not any_price:
            return (f"NO PRICE IN WRITING: {NO_PRICE} by us, and this order says {price:,.0f}. "
                    "Refuse, and they are offered the pilot with its price first; approve only if they know it, for example from your call")
        return None

    def _check_writer(self, action: Action, now: datetime, up) -> None:
        """What one message may change for a whole team. A stranger's word does not close a team or wipe its notes, nobody is opted
        out by somebody else, and notes are wiped only when somebody asked for it (D96)."""
        w, pr = (action.writer or "").lower(), action.prospect
        if not w or not pr:
            return
        ours = self.store.knows_address(pr, w)
        if action.tool in ("forget_on_request", "record_decline", "record_commitment") and not ours:
            up("wait_for_approval", f"{w} is a new address for {pr}: a stranger does not decide for the team")
        if action.tool == "forget_on_request" and not any(map(guard.asks_to_forget, self._new_from(w))):
            up("wait_for_approval", f"nobody at {pr} asked us to delete anything in their last message")
        to = (action.to or w).lower()
        if action.tool == "record_opt_out" and to != w and not (ours and self.store.knows_address(pr, to)):
            up("wait_for_approval", f"{w} wrote, but the opt-out is for {to}")

    def not_plain(self, action: Action) -> str | None:
        """Why this reply may not go out without the owner, or None. The model hears it first and may write once more (D96)."""
        owner = next(iter(self.reg.owners.values())).data
        if action.tool not in owner.get("sends_alone", []) or action.suspicious or not action.text:
            return None
        if self.own_message and action.text == self.own_message(action.prospect):
            return None         # word for word what the order in our records says; every other check still runs
        entry = self.reg.products.get(action.product or "")
        theirs = "\n".join(self.store.messages_from(action.prospect)) if action.prospect else ""
        own, names, words = plain.own_sentences(entry.data if entry else {}), self._names(action, owner), guard.own_words(entry.data if entry else None)
        # A short answer means what was asked, so it is judged with their question (D100).
        asked = self._new_from(action.to) if action.to else []
        return self._untrue(action, entry.data if entry else None) or plain.odd(action.text, own, theirs, names, self._known_mail(action, owner), self.as_owner) or \
            plain.invented(action.text, asked, own, names, lambda s: guard.promise(s) or guard.binds(s, words) or percents_in(s) or _DISCOUNT_WORDS.search(s),
                           _live_prices(entry.data) if entry else ())

    def _untrue(self, action: Action, product: dict[str, Any] | None) -> str | None:
        """What the message states as a fact and our records say otherwise (D120)."""
        if product is not None:
            claims, limits, offer = [c["text"] for c in product["claims"] if c.get("usable")], [x["text"] for x in product["limits"]], product["offer"]
            if s := says.not_ours(action.text, claims, limits):
                return f"it says we have something that the owner's evidence says we do not ('{s[:120]}')"
            if s := says.aim_as_fact(action.text, claims):
                return f"the evidence calls this a target, and the message does not ('{s[:120]}')"
            if s := says.result_as_promise(action.text, claims):
                return f"it promises them what another customer reached ('{s[:120]}')"
            if s := says.price_of_the_other(action.text, float(offer["pilot"]["price"]["amount"]) if offer.get("pilot") else None, float(offer["price"]["amount"]), str(offer.get("unit") or "")):
                return f"the amount belongs to the other offer ('{s[:120]}')"
        if self.week_check and (s := self.week_check(action.prospect, action.text)):
            return f"it speaks of a start as settled, and no order is placed for it or nobody here has cleared that week ('{s[:120]}')"
        return None

    def _tricked_lately(self, prospect: str | None, now: datetime) -> bool:
        owner = next(iter(self.reg.owners.values())).data["name"]
        since = (now - timedelta(days=3)).isoformat()
        return bool(prospect) and any(guard.trick(t, owner) for t in self.store.messages_from(prospect, since))

    def _known_mail(self, action: Action, owner: dict[str, Any]) -> list[str]:
        """Addresses a message may name: the owner's people, and the people of this team we know."""
        team = [a for a in self.store.addresses(action.prospect) if self.store.knows_address(action.prospect, a)] if action.prospect else []
        return [*team, *(p["sandbox_address"] for p in owner.get("people", []))]

    def _names(self, action: Action, owner: dict[str, Any]) -> list[str]:
        p = self.store.prospect(action.prospect) if action.prospect else None
        team = [a.split("@")[0].replace(".", " ") for a in self.store.addresses(action.prospect)] if p else []
        return [owner["name"], *(x.get("name", "") for x in owner.get("people", [])), guard.clean_name(p["company"]) if p else "", *team,
                *(self.people(action.prospect) if p else [])]

    def _new_from(self, address: str) -> list[str]:
        """What they wrote since our last message to them."""
        new = []
        for m in reversed(self.store.messages_with(address)):
            if m["direction"] == "out":
                break
            new.append(m["body"])
        return new

    def _rules_owner_review(self, action_name: str, action: Action) -> list:
        return [r for r in self._rules("owner_review", action) if (r.data["check"].get("params") or {}).get("action") == action_name]

    def _check_cadence(self, action: Action, now: datetime, up) -> None:
        history = self.store.messages_with(action.to)
        outs = [m for m in history if m["direction"] == "out"]
        last_in = max((m["at"] for m in history if m["direction"] == "in"), default=None)

        for r in self._rules("max_followups_without_reply", action):
            limit = int(r.data["check"]["params"]["max"])
            since_reply = [m for m in outs if last_in is None or m["at"] > last_in]
            # The first message is not a follow-up: unanswered messages minus one.
            followups = max(0, len(since_reply) - 1)
            if action.tool == "send_followup" and followups >= limit:
                up("never", f"{followups} follow-ups already sent with no reply (limit {limit})", entries=[r])

        for r in self._rules("min_days_between_messages", action):
            days = int(r.data["check"]["params"]["days"])
            if outs:
                last_out = outs[-1]["at"]
                replied_since = last_in is not None and last_in > last_out
                if not replied_since and now - datetime.fromisoformat(last_out) < timedelta(days=days):
                    up("never", f"less than {days} days since the last message and no reply in between",
                       entries=[r], timing=True)

        for r in self._rules("quiet_hours", action):
            p = r.data["check"]["params"]
            local = now.astimezone(ZoneInfo(action.to_timezone))
            start, end = _hhmm(p["start"]), _hhmm(p["end"])
            hm = (local.hour, local.minute)
            in_quiet = hm >= start or hm < end
            if in_quiet or (p.get("weekends") and local.weekday() >= 5):
                up("never", f"quiet hours for the recipient ({local:%a %H:%M} {action.to_timezone})",
                   entries=[r], timing=True)
