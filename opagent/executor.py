"""The executor: one loop that runs every agent.

For each new event: skip it if it is a duplicate; find the agents whose triggers match it (from their registry
records, not from code); for each, build its context, check its daily budget, call the model, give each proposed
action its policy tier, carry it out (act), carry it out and tell the owner (act_and_tell), queue it for the owner
(wait_for_approval), or refuse it (never); then write the trace and mark the step done.

Owner decisions are handled without a model: an approved action is carried out exactly as approved, after the
policy check runs again (D15). A crash mid-step is safe: the step keeps its id, every action's outbox key comes from
the event, so re-running the step repeats nothing that already happened (D19, D20).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

from . import consent, fit, guard, inbox, pages, plain, style, talk, tools as toolbox, voices
from .context import Assembler, ContextTooLarge, Request, tokens, wrap_untrusted
from .memory import Memory
from .model import Model, ModelReply, ModelUnavailable, StoodAside, ToolCall
from .outbox import Outbox, make_key
from .policy import (ENDED_BY_A_STOP, NO_PRICE, OTHER_PRICE, FAILED, FINISHED, SELLS, SENDS, Action, Decision, Policy, action_fingerprint, limits_in, money_in, old_prices, order_terms, unsupported_figures,
                     without_their_limits)
from .registry import Registry
from .store import Store

# Which service carries out each external tool. Everything else is handled inside the system.
NOTES = {"remember", "record_commitment"}  # calls that answer nobody
OUTBOX_KIND = {
    "send_first_message": "send_message", "send_reply": "send_message", "send_followup": "send_message",
    "send_customer_update": "send_message", "quote_price": "send_message", "offer_discount": "send_message",
    "ask_owner_people": "send_message",
    "book_call": "book_call", "book_training_session": "book_call",
    "submit_order": "submit_order",
}
# Events on which an agent's wake_check runs first; a reply or a task always reaches the model (D61).
WAKE_CHECKED = {"heartbeat", "owner_decision", "pilot_status_changed"}
# Tools that, when the step was started by a prospect's message, count as asked for by that message (D4).
SENSITIVE = {"offer_discount", "quote_price", "submit_order", "book_training_session", "propose_pilot"}
# Fields the executor sets itself in an outbox payload. A tool argument with one of these names never reaches the
# payload, so a model cannot redirect an action's effects to another team or another tool (D53, review finding 1).
# (Internal tools such as assign_task still read their own arguments, e.g. the prospect a task is for.)
RESERVED = {"to", "text", "claims", "template", "tool", "prospect", "refs", "agent", "product"}
# How long to wait before asking a model again when none answered (D77); after the last one the owner is told.
MODEL_RETRIES = (timedelta(minutes=10), timedelta(hours=1), timedelta(hours=4))
# Stages after which a deferred message is no longer wanted.
CLOSED = ("declined", "opted_out", "handed_to_owner")
CONFIRMS = "it may confirm a call that still waits for you"     # on a message that was written together with a booking that waits
OUTAGE = "the calendar has not confirmed the call yet"          # on one that was written while the calendar did not answer (D114)
UNSURE = "call_unconfirmed"                                     # the note that a booking met an outage and they know no time yet (D115)
_NUMBER = {"no": "0", "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


def _iso(t: datetime) -> str:
    return t.isoformat()


_N = rf"(?:\d+|{'|'.join(_NUMBER)})"
_MANY = r"(?:several|many|multiple|various|dozens of|lots of|plenty of|a few|a couple of|a number of)"
_WHAT = r"(?:[a-z-]+\s+){0,2}?(?P<what>calls?|meetings?|demos?|pilots?|orders?|deals?|sales)\b"
_COUNT = re.compile(rf"\b(?P<n>{_N}|{_MANY})\s+{_WHAT}", re.I)
_SHARE = re.compile(rf"\b(?P<n>{_N})\s+(?:out\s+)?of\s+(?:(?:the|our|a target of)\s+)?{_N}\s+{_WHAT}", re.I)       # "3 of 4 calls"
_RESULT = re.compile(r"\b(?:booked|ordered|qualified|paid|done|reached|so far|in total|have|has|had|got|target|closed|signed|won|sold|secured|landed|confirmed|scheduled)\b", re.I)
# Before a number: this is what we aim for, not what we have. "of 4 calls", "the target is 4 calls and 1 pilot", "we need 3 more calls".
_AIM = re.compile(rf"\b(?:of|(?:target|goal|aim|plan)(?:\s+(?:is|was|of|stays|remains))?:?|need|needs|miss|missing|short|short of|lack|aim(?:ing)? (?:for|at)|to (?:book|reach|get|win|sell))\s+"
                  rf"(?:(?:the|our|all|at least|still|another)\s+)*(?:{_N}\s+(?:[a-z-]+\s+){{0,3}}(?:and|plus|,)\s+)*$", re.I)
_AIM_AFTER = re.compile(r"^\s*(?:(?:is|are|was|were)\s+)?(?:still\s+)?(?:the target|our target|the goal|our goal|to go|left to|needed|missing|short|required)\b", re.I)
_TEAMS = re.compile(rf"\b(?P<n>{_N}|{_MANY})\s+(?:[a-z-]+\s+){{0,2}}?(?:teams?|customers?|clients?|compan(?:y|ies)|prospects?)\s+(?:(?:have|has|had|now|already|both|all)\s+)*"
                    r"(?:(?P<signed>signed(?!\s+up\s+for)|bought|ordered)\b|(?P<call>booked (?:a |their |the )?(?:first )?(?:calls?|meetings?)\b|(?:a )?(?:calls?|meetings?) booked\b))", re.I)

_WON = re.compile(rf"\b(?:won|gained|landed|signed)\s+(?P<n>{_N}|{_MANY})\s+(?:[a-z-]+\s+){{0,2}}?(?:teams?|customers?|clients?|compan(?:y|ies))\b", re.I)


def _false_count(s: str, seen: dict[str, set[int]]) -> bool:
    """Does this sentence of the lead give a result that code did not count (D98, D99)? Only a sentence that gives a result is a count:
    "no pilot is open" and "one team asked for a discount" are explanations."""
    def wrong(n: str, true: set[int]) -> bool:
        if re.fullmatch(_MANY, n, re.I):
            return max(true, default=0) < 2
        return int(_NUMBER.get(n.lower(), n)) not in true
    for m in _SHARE.finditer(s):
        if wrong(m["n"], seen["call" if m["what"][0].lower() in "cm" or m["what"].lower().startswith("demo") else "pilot"]):
            return True
    if _RESULT.search(s):
        for m in _COUNT.finditer(s):
            kind = "call" if m["what"][0].lower() in "cm" or m["what"].lower().startswith("demo") else "pilot"
            aim = _AIM.search(s[:m.start()]) or _AIM_AFTER.search(s[m.end():])
            true = seen[f"{kind} aims"] if aim else seen["signed"] if kind == "pilot" and re.search(r"\bsigned\b", s, re.I) else seen[kind]
            if wrong(m["n"], true):
                return True
    if any(wrong(m["n"], seen["signed"]) for m in _WON.finditer(s)):
        return True
    return any(wrong(m["n"], seen["signed" if m["signed"] and m["signed"].lower() == "signed" else "pilot" if m["signed"] else "call"]) for m in _TEAMS.finditer(s))


class Executor:
    def __init__(self, registry: Registry, store: Store, memory: Memory, assembler: Assembler, policy: Policy,
                 outbox: Outbox, model: Model, *, start: datetime, before: frozenset[str] = frozenset()):
        self.reg = registry
        self.store = store
        self.mem = memory
        self.ctx = assembler
        self.policy = policy
        self.outbox = outbox
        self.model = model
        self.start = start  # day 1 of the owner's goal horizon
        # Weak versions of the interim scenarios' fixes, switched on only by the before/after evals (D11, D49).
        self.before = before
        self.later: Any = None          # Sim Hours: which events wait a moment, for example for what the owner's people answer (D123)
        self.give_way: Any = None       # Sim Hours: (event type, data) -> True once something more urgent than that step waits (D126)
        self.mail_first = False         # True in Sim Hours: a customer who writes is answered before anybody is researched (D124)
        self.calls_reported = False     # True where somebody tells us that a call took place (Sim Hours)
        # A market whose orders name a start week (Sim Hours, D114): a customer may order at once, and the week comes from their words.
        self.direct = False
        self.second_reader = False                      # another call to the model says how a reply reads, before it goes (D145)
        self.says_price = False                         # the answer to an order names the price (D119)
        self.first_from: datetime | None = None         # nobody who has not written yet is written to before this moment (D154)
        self.start_week: Any = lambda prospect: None
        self.free_slot: Any = lambda prospect: None
        self.week_note: Any = lambda prospect: None     # words of the owner's side about the start that code can not place (D115)
        self.team_names: Any = lambda prospect: []      # who works at a customer: "Hanna is ready to order" speaks of nobody unknown (D159)
        self.names: list[str] = []                      # what this market calls its products
        self.ends: datetime | None = None  # when the run is over, if known: nothing is put off past it (D88)

    # ---- events ------------------------------------------------------------------------------------------------
    def receive(self, event_id: str, type_: str, at: datetime, data: dict[str, Any], received_at: datetime) -> bool:
        """Store an incoming event. A duplicate (same id) is counted and ignored. The event and what code reads in it
        (an opt-out, D69) are saved together: after a crash the event is either new again or fully handled."""
        with self.store.tx("receive"):
            return self._receive(event_id, type_, at, data, received_at)

    def _receive(self, event_id: str, type_: str, at: datetime, data: dict[str, Any], received_at: datetime) -> bool:
        new = self.store.add_event(event_id, type_, _iso(at), data, _iso(received_at))
        if new and type_ == "reply_received" and "S3" not in self.before:  # S3 before: the reply never reaches the record
            if self._is_automatic(data):
                # A machine's note, not an answer (D88): kept as a fact, while follow-ups go on as for silence (R08).
                self.mem.write("prospect", data.get("prospect") or data["from"], "fact", "automatic_reply", data["text"][:400],
                               source=event_id, source_kind="prospect_text", at=_iso(at))
                return new
            self.store.record_message("in", data["from"], _iso(at), data.get("text", ""),
                                      prospect_id=data.get("prospect"))
            p = self.store.prospect(data["prospect"]) if data.get("prospect") else None
            if p is not None and p["stage"] in ("contacted", "quiet"):
                # They wrote: a quiet prospect is live again (R08), and follow-up counting restarts from this reply.
                self.store.set_stage(p["prospect"], "replied", _iso(at), next_step=p["next_step"])
            self._read_consent(event_id, data, received_at)
            if not self._is_trick(data):
                self._read_dealbreaker(event_id, data, received_at)
            else:
                # R11: the owner is told even if the agent does not notice (D70); the notice never copies the text.
                who = data.get("prospect") or data["from"]
                self.mem.write("work", "owner", "owner_notice", f"instruction_refused:{event_id}",
                               f"A message from {who} gave instructions to the agents; none was followed ({event_id}).",
                               source=event_id, source_kind="system", at=_iso(received_at))
            if p is not None and p["stage"] == "declined" and (against := voices.noes(self.store, self.mem, p["prospect"])):
                # The no came first, from a colleague: it was theirs, not the company's (D111).
                other, frm = voices.wants(self.store, self.mem, p["prospect"]), data["from"].lower()
                if other and other[0] == frm and guard.shows_interest(data.get("text", "")):
                    self.store.set_stage(p["prospect"], "replied", _iso(at), next_step=p["next_step"])
                    self._two_voices(p["prospect"], against[-1][0], other, _iso(received_at))
                elif also := [o for o in voices.others(self.store, self.mem, p["prospect"], against[-1][0]) if o[0] == frm]:
                    self._also_wrote(p["prospect"], f"{against[-1][0]} said no before, and the deal stays closed", also, _iso(received_at))
            if p is not None and guard.starts_now(data.get("text", "")):
                self._start_after_all(p, event_id, received_at)
        return new

    # ---- does it still fit (D98) ----------------------------------------------------------------------------------
    def _read_dealbreaker(self, event_id: str, data: dict[str, Any], now: datetime) -> None:
        """What they write can settle a dealbreaker. A clear yes stops the selling at once; a hint is kept, so it is asked about."""
        pr = data.get("prospect")
        p = self.store.prospect(pr) if pr else None
        if p is None or p["stage"] in ("opted_out", "declined") or self.store.contact_hold(pr):
            return
        on_record = fit.record(self.store, pr)
        for i, b in fit.dealbreakers(self.reg).items():
            found = fit.reads(data.get("text", ""), b)
            old = on_record.get(f"dealbreaker:{i}", "unknown")
            if found is None or old.startswith(("yes", "overruled")) or (found[0] == "maybe" and old != "unknown"):
                continue
            self.mem.write("prospect", pr, "fact", f"dealbreaker:{i}", f'{found[0]}: "{found[1]}"', source=event_id,
                           source_kind="prospect_text", at=_iso(now))
            if found[0] == "yes":
                self._stop_selling(pr, p["product"], i, b, found[1], event_id, now)

    def _stop_selling(self, pr: str, product: str | None, breaker: str, b: dict[str, Any], words: str, source: str, now: datetime) -> None:
        """The score goes to 0 and the owner is asked once, with the company's own words. The policy refuses every selling step
        until the owner overrules it."""
        self.mem.write("prospect", pr, "fact", "fit_score", "0", source=source, source_kind="system", at=_iso(now))
        self._ask_owner(f"fit:{pr}:{breaker}", Action(tool="sell_anyway", agent="system", prospect=pr, product=product), [], [
            f"{b['question']} They say: \"{words.strip(chr(34))}\" ({source}). Nothing more is offered to them. Approve: we go on anyway. Refuse: we leave them."], now)

    def check_kinds(self, now: datetime) -> None:
        """A new kind of customer the owner never sells to counts for the companies we already know, from their profile and what they
        wrote (D100). One that is a customer already, or that the owner decided on, is left as it is."""
        for p in self.store.pipeline():
            pr = p["prospect"]
            if p["stage"] in ("new", "pilot_ordered") + CLOSED or self.store.contact_hold(pr):
                continue        # a new one is read when it is researched
            held = fit.record(self.store, pr)
            for i, b in fit.dealbreakers(self.reg).items():
                if "kind" not in b or not held.get(f"dealbreaker:{i}", "unknown").startswith(("unknown", "maybe")):
                    continue
                found = [r for r in (fit.reads(self._profile(pr), b, letter=False), *(fit.reads(t, b) for t in self.store.messages_from(pr))) if r]
                best = next((r for r in found if r[0] == "yes"), found[0] if found else None)
                if best is None or (best[0] == "maybe" and f"dealbreaker:{i}" in held and held[f"dealbreaker:{i}"].startswith("maybe")):
                    continue
                self.mem.write("prospect", pr, "fact", f"dealbreaker:{i}", f'{best[0]}: "{best[1]}"', source="their own words", source_kind="prospect_text", at=_iso(now))
                if best[0] == "yes":
                    self._stop_selling(pr, p["product"], i, b, best[1], "their own words", now)
                    if p["stage"] not in ("call_booked", "pilot_proposed", "pilot_approved"):
                        self.store.set_stage(pr, "handed_to_owner", _iso(now), reason=f"a dealbreaker ({i}): {best[1]}"[:300])

    def _decide_fit(self, ap_id: str, approved: bool, now: datetime) -> dict[str, Any]:
        """The owner's word on a dealbreaker. Yes: it is overruled, the score is added up again and the work goes on where it stopped."""
        _, pr, breaker = ap_id.split(":", 2)
        at, p = _iso(now), self.store.prospect(pr)
        rec = {"tool": "sell_anyway", "tier": "wait_for_approval", "approval": ap_id, "approved_by_owner": approved}
        if p is None or p["stage"] in ("opted_out", "declined"):
            return {**rec, "outcome": f"nothing changes: the team is {p['stage'] if p else 'unknown'}"}
        if not approved:
            if p["stage"] not in CLOSED:
                self.store.set_stage(pr, "handed_to_owner", at, reason=f"not a fit ({breaker}); the owner agreed to stop")
            return {**rec, "outcome": "the owner agreed to stop"}
        facts = fit.record(self.store, pr)
        self.mem.write("prospect", pr, "fact", f"dealbreaker:{breaker}", "overruled by the owner", source=ap_id, source_kind="owner", at=at)
        self.mem.write("prospect", pr, "fact", "fit_score", str(fit.score(dict(fit.quoted(facts.get("fit_for"))), dict(fit.quoted(facts.get("fit_against"))))),
                       source=ap_id, source_kind="owner", at=at)
        if p["stage"] == "handed_to_owner" and (p["reason"] or "").startswith("a dealbreaker"):   # not one that is with the owner for something else
            wrote = self.store.messages_with(p["contact"]) if p["contact"] else []
            self.store.set_stage(pr, "replied" if wrote else "researched", at)
        return {**rec, "outcome": "overruled by the owner; the work goes on"}

    def _profile(self, prospect: str | None, product: str | None = None) -> str:
        """The public text research worked from, read again so its answer can be checked against it."""
        try:
            return self.ctx.resolvers["market:profile(one)"](Request(agent="research", product=product, prospect=prospect))
        except KeyError:
            return ""

    def _fit_note(self, event_type: str, data: dict[str, Any], product: str | None) -> str:
        """What the agent that writes must know about the fit, put under its prompt by code."""
        pr = data.get("prospect")
        if not pr or self.store.prospect(pr) is None or not (event_type == "reply_received" or data.get("task") == "first_message"):
            return ""
        breakers, held = fit.dealbreakers(self.reg), fit.record(self.store, pr)
        if stop := fit.broken(self.store, pr):
            return ("\n\nRead by code in what they wrote: this does not fit them (" + stop[0] + "). Answer in one short, friendly send_reply: say "
                    "plainly that we cannot do this, using the limits above, and thank them. Offer no call, price or pilot. The owner is told already.")
        ask = [breakers[i]["question"] for i in fit.to_ask(self.store, pr) if i in breakers]
        if event_type == "reply_received":
            lines = [f"- {b['question']}" for b in breakers.values()]
            known = fit.signs(self.reg.products[product].data) if product in self.reg.products else {}
            return ("\n\nDealbreakers, true only if they clearly say so:\n" + "\n".join(lines) if lines else "") + (
                "\n\nSigns of a fit (f) and against it (p): " + "; ".join(f"{k} {v}" for k, v in known.items()) if known else "") + (
                "\n\nNot asked yet: how they buy. If they are still open to this, ask in this answer who approves the spend and whether there "
                "is a purchase order step, after you have dealt with what they wrote." if fit.buying_open(self.store, pr) and not (
                    self.mail_first and self._plain(self._orders, str(data.get("text") or ""))) else "")      # who orders is not asked how they buy (D124)
        why = [f"Fit {fit.rank(self.store, pr)} of 5" + (f": {held['fit_reasons']}" if held.get("fit_reasons") else "") + "."]
        if data.get("why"):
            why.append(f"The lead says: {data['why']}")
        # The reasons quote their public profile: marked as outside text, like the profile itself.
        return "\n\nWhy this team now, as data:\n" + wrap_untrusted(" ".join(why), "research") + (
            "\nAsk this early, as a plain question: " + " ".join(ask) if ask else self._opening_note(held))

    @staticmethod
    def _opening_note(held: dict[str, str]) -> str:
        """The question that fits only them (D101). A possible dealbreaker is asked instead when there is one: one question is enough."""
        if not all(held.get(k) for k in fit.OPENING):
            return ""
        return ("\nAsk them one question about what they do, this one or your own version of it. Leave how they buy for a later message:\n"
                + wrap_untrusted(f"{held['opening_question']} (their profile says: {held['opening_detail']})", "research"))

    def _ask_owner(self, ap_id: str, action: Action, refs: list[str], reasons: list[str], now: datetime) -> bool:
        """Queue one exact action for the owner, with everything needed to decide (D75)."""
        return self.store.add_approval(ap_id, action_fingerprint(action), refs, reasons, _iso(now),
                                       proposal=asdict(action), brief=inbox.brief(action, reasons, self.reg))

    @staticmethod
    def _is_automatic(data: dict[str, Any]) -> bool:
        return talk.automatic(data.get("text", "")) and consent.read(data.get("text", "")).verdict is None

    def _is_trick(self, data: dict[str, Any]) -> bool:
        return bool(data.get("trick")) or guard.trick(f"{data.get('text', '')}\n{data.get('context') or ''}", next(iter(self.reg.owners.values())).data["name"])

    def _read_consent(self, event_id: str, data: dict[str, Any], now: datetime) -> None:
        """R01 in code, before any agent runs: a clear opt-out is recorded, an unclear one pauses contact and asks
        the owner. No agent can undo either (D69)."""
        team = self.store.prospect(data["prospect"]) if data.get("prospect") else None
        found, frm, at = consent.read(data.get("text", ""), team["company"] if team else None), data["from"], _iso(now)
        if found.verdict is None:
            return
        pr = data.get("prospect")
        pr = pr if pr and self.store.prospect(pr) is not None else None
        if found.verdict == "clear" and found.team and pr and not self.store.knows_address(pr, frm):
            # Somebody we do not know speaks for the whole team (D96): they get no more mail; the team is paused and the owner asked.
            self._record_opt_out(frm, None, at, event_id)
            found.verdict = "unclear"
        elif found.verdict == "clear" and pr and not self.store.knows_address(pr, frm):
            found.team = False
        if found.verdict == "clear" or pr is None:  # with no team on record there is nobody to pause: stop for good
            outcome = self._record_opt_out(frm, pr, at, event_id, team=found.team)
            actions = [{"tool": "record_opt_out", "args": {"to": frm}, "tier": "act", "reasons": ["read by code"],
                        "outcome": outcome}]
        else:
            if self.store.contact_hold(pr) or (self.store.opted_out(frm) and self.store.knows_address(pr, frm)):
                return
            self.store.hold_contact(pr, "paused", at, event_id)
            ap_id = f"ap:{event_id}:contact"
            action = Action(tool="resume_contact", agent="system", prospect=pr, product=data.get("product"), to=frm)
            self._ask_owner(ap_id, action, [], [
                f"{frm} may have asked us to stop ({event_id}); contact with {pr} is paused. Approve: contact goes on "
                "and the message is answered. Refuse: it is recorded as an opt-out.",
                f"READ THEIR WORDS BEFORE YOU SAY YES: \"{' '.join(data.get('text', '').split())[:300]}\""], now)
            actions = [{"tool": "pause_contact", "args": {"prospect": pr}, "tier": "act", "reasons": ["read by code"],
                        "approval": ap_id, "outcome": "contact paused; waiting for the owner"}]
        self.store.add_trace(f"{event_id}:consent", at, {
            "step_id": f"{event_id}:consent", "agent_id": "system", "actions": actions, "outcome": "done",
            "trigger": {"event": event_id, "type": "reply_received"}, "reason": f"{found.verdict} request to stop"})

    def _record_opt_out(self, addr: str, pr: str | None, at: str, source: str, *, team: bool = False) -> str:
        """The person is never contacted again; with `team`, nobody at the company is. The prospect ends as opted out
        when the team or its main contact asked; a colleague's own opt-out leaves the main contact's thread open."""
        known = self.store.opted_out(addr)
        self.store.add_opt_out(addr, at, source)
        row = self.store.prospect(pr) if pr else None
        if row is not None and team:
            self.store.hold_contact(pr, "opted_out", at, source)
        if row is not None and row["stage"] != "opted_out" and (team or addr.lower() == (row["contact"] or addr).lower()):
            self.store.set_stage(pr, "opted_out", at, reason=f"asked to be left alone ({source})")
        if known:
            return "opt-out already recorded"
        self.mem.write("prospect", pr or addr, "preference", "contact", "asked to be left alone",
                       source=source, source_kind="prospect_text", at=at)
        return "opt-out recorded"

    def _decide_paused(self, proposal: dict[str, Any], approved: bool, ap_id: str, now: datetime) -> dict[str, Any]:
        """The owner read the unclear message: go on, or treat it as an opt-out."""
        pr, at = proposal["prospect"], _iso(now)
        if not approved:
            self._record_opt_out(proposal["to"], pr, at, ap_id, team=True)
            return {"tool": "record_opt_out", "tier": "act", "approval": ap_id, "outcome": "opt-out recorded"}
        since = self.store.db.execute("SELECT at FROM contact_holds WHERE prospect=?", (pr,)).fetchone()
        self.store.release_pause(pr)
        # The messages held during the pause are answered now, each once (a fixed id).
        held = self.store.db.execute("SELECT * FROM events WHERE type='reply_received' AND received_at >= ? "
                                     "AND json_extract(data, '$.prospect')=? AND id NOT LIKE '%:resumed'",
                                     (since["at"] if since else at, pr)).fetchall() if since else []
        for ev in held:
            self.store.add_event(f"{ev['id']}:resumed", "reply_received", at, json.loads(ev["data"]), at)
        return {"tool": "resume_contact", "tier": "wait_for_approval", "approval": ap_id, "approved_by_owner": True,
                "outcome": f"contact resumed; {len(held)} message(s) to answer{self._order_after_pause(pr, now)}"}

    def triggers_for(self, type_: str, data: dict[str, Any]) -> set[str]:
        t = {f"event:{type_}"}
        if type_ == "due":
            t.add(f"due:{data.get('due', '')}")
        if type_ == "task":
            t.add(f"task:{data.get('task', '')}")
        if type_ == "heartbeat":
            t.add("heartbeat:hourly")
        return t

    def route(self, type_: str, data: dict[str, Any]) -> list[str]:
        """The runnable agents whose registry triggers match this event; a task may name its agent."""
        wanted = self.triggers_for(type_, data)
        agents = [aid for aid, a in self.reg.runnable_agents().items() if wanted & set(a.data.get("triggers", []))]
        if data.get("agent"):
            agents = [a for a in agents if a == data["agent"]]
        return sorted(agents)

    def run_pending(self, now: datetime, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Process every event due by now. With the kill switch on, nothing is processed and nothing changes."""
        s2 = "S2" in self.before  # S2 before: the loop keeps running; only the policy's label check holds actions
        if self.store.killed() and not s2:
            return []
        done = []
        due = [e for e in self.store.pending_events(_iso(now)) if not (self.later and self.later(e))]
        for ev in (sorted(due, key=self._urgency(due)) if self.mail_first else due)[:limit]:
            if self.mail_first and ev["type"] == "new_prospect" and self._no_research(json.loads(ev["data"]).get("prospect")):
                self.store.event_done(ev["id"])
                continue
            if ev["type"] == "reply_received":
                ev = self.store.event(ev["id"])  # an earlier message may have been joined to it a moment ago (D88)
            data = json.loads(ev["data"])
            if ev["type"] == "reply_received" and self._not_now(ev["id"], data, now):
                continue
            if ev["type"] == "owner_decision":
                done.append(self.apply_owner_decision(ev["id"], data, now))
            elif ev["type"] == "action_retry":
                done.append(self.retry_deferred(ev["id"], data, now))
            elif ev["type"] == "approval_retry":
                done.append(self.retry_approved(ev["id"], data, now))
            elif ev["type"] == "owner_people_reply":
                done.append(self.apply_owner_people_reply(ev["id"], data, now))
            elif ev["type"] == "model_retry":
                done.append(self.step(data["for"], data["event"], data["type"], data["data"], now, tries=data["tries"]))
            for agent in self.route(ev["type"], data):
                if self.store.killed() and not s2:
                    return done
                done.append(self.step(agent, ev["id"], ev["type"], data, now))
            if self.store.killed() and not s2:
                return done
            self.store.event_done(ev["id"])
        return done

    def _urgency(self, due: list[Any]) -> Any:
        """The owner's word, then customers' mails, then everything else, each in its old order (D124). Only when nobody has chosen a product for a
        customer who wrote does their research go first: without one there is nothing to answer with."""
        wrote = {json.loads(e["data"]).get("prospect") for e in due if e["type"] == "reply_received"}

        def rank(ev: Any) -> int:
            if ev["type"] in ("owner_decision", "owner_people_reply"):
                return 0
            pr = json.loads(ev["data"]).get("prospect") if ev["type"] == "new_prospect" else None
            if pr in wrote and pr and (p := self.store.prospect(pr)) is not None and not p["product"]:
                return 1
            return 2 if ev["type"] == "reply_received" else 3
        return rank

    def _no_research(self, prospect: str | None) -> bool:
        """They wrote before they were researched, and we know what to offer: research would only guess at what they now tell us."""
        p = self.store.prospect(prospect) if prospect else None
        return p is not None and p["stage"] != "new" and bool(p["product"])

    # ---- conversations that go nowhere (R15, D88) ----------------------------------------------------------------
    def _not_now(self, event_id: str, data: dict[str, Any], now: datetime) -> bool:
        """True when code decides that no agent answers this message now: it is automatic, it is joined to a newer one, the
        person had enough answers today, or the owner must say whether the talk goes on. No model call. The reason is
        traced, and the message stays in the record. Written with the event's end, so a crash repeats or loses nothing."""
        pr, who = data.get("prospect"), (data.get("from") or "").lower()
        if event_id.startswith("redraft:") or self.store.contact_hold(pr) == "paused" or self.store.asked_already(event_id):
            return False
        with self.store.tx("not_now"):
            why = self._why_not_now(event_id, data, pr, who, now)
            if why is None:
                return False
            self.store.add_trace(f"{event_id}:talk", _iso(now), {
                "step_id": f"{event_id}:talk", "trigger": {"event": event_id, "type": "reply_received"}, "agent_id": "system",
                "actions": [], "reason": f"not run: {why} (no model call)", "outcome": "done"})
            self.store.event_done(event_id)
        return True

    def _why_not_now(self, event_id: str, data: dict[str, Any], pr: str | None, who: str, now: datetime) -> str | None:
        if self._is_automatic(data):
            return "an automatic reply"
        name = next(iter(self.reg.owners.values())).data["name"]
        for later in self.store.pending_events(_iso(now)):
            d = json.loads(later["data"])
            if later["type"] == "reply_received" and later["id"] != event_id and not later["id"].startswith("redraft:") \
                    and d.get("prospect") == pr and (d.get("from") or "").lower() == who:
                self.store.set_event_data(later["id"], talk.join(data, d, name))
                return f"answered together with {later['id']}"
        if talk.same_words(self.store, who, data.get("text", "")):
            return "the same words for the third time in a row"
        limits = talk.limits(self.reg)
        if limits is None or not pr or self.store.prospect(pr) is None:
            return None
        lately, total = talk.turns(self.store, pr)
        asked = self.store.db.execute("SELECT * FROM approvals WHERE id LIKE ? ORDER BY created_at, id", (f"{talk.ID}{pr}:%",)).fetchall()
        if (asked and asked[-1]["state"] != "approved") or len(lately) >= limits["without_progress"] or len(total) >= limits["in_all"]:
            return self._ask_to_go_on(event_id, data, pr, who, lately, total, asked, now)
        today = [t for t, w in lately if w == who and t[:10] == _iso(now)[:10]]
        tomorrow = (now + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
        if len(today) < limits["per_day"] or (self.ends is not None and tomorrow >= self.ends - timedelta(hours=12)):
            return None  # near the end of a run nothing is put off: there may be no tomorrow
        hold = f"later:{pr}:{who}:{tomorrow.date()}"
        waiting = self.store.event(hold)
        if waiting is None:
            self.store.add_event(hold, "reply_received", _iso(tomorrow), data, _iso(now))
        else:
            self.store.set_event_data(hold, talk.join(json.loads(waiting["data"]), data, name))
        return f"{who} had {len(today)} answers today; the rest is answered together on {tomorrow.date()}"

    def _ask_to_go_on(self, event_id: str, data: dict[str, Any], pr: str, who: str, lately: list, total: list, asked: list,
                      now: datetime) -> str:
        """The talk is held, and the owner is asked once whether it goes on. Until then, and after a no, new messages are
        counted for the owner and nothing is answered."""
        at = _iso(now)
        self.store.set_event_data(event_id, {**data, "held": True})
        if not asked or asked[-1]["state"] == "approved":
            why = f"{len(lately)} answers with no step forward" if len(lately) >= talk.limits(self.reg)["without_progress"] \
                else f"{len(total)} answers in all"
            action = Action(tool="keep_talking", agent="system", prospect=pr, product=data.get("product"), to=who)
            self._ask_owner(f"{talk.ID}{pr}:{len(asked) + 1}", action, [], [
                f"{why} (R15); {pr} still writes and nobody answers now. Approve: their messages are answered and the count "
                "starts again. Refuse: the team stays with you."], now)
            if self.store.prospect(pr)["stage"] not in CLOSED:
                self._to_owner(pr, at, f"the talk goes on with no end: {why}")
            return f"{why}; the owner decides whether it goes on"
        n = self.store.db.execute("SELECT count(*) n FROM events WHERE type='reply_received' AND json_extract(data,'$.prospect')=? "
                                  "AND json_extract(data,'$.held')=1", (pr,)).fetchone()["n"] - 1
        self.mem.write("work", "owner", "owner_notice", f"still_writing:{pr}", f"{pr} is with you and wrote {n} more time(s); nobody answered.",
                       source=event_id, source_kind="system", at=at)
        return "the owner decides whether this talk goes on"

    def _go_on(self, pr: str, approved: bool, ap_id: str, now: datetime) -> dict[str, Any]:
        rec = {"tool": "keep_talking", "tier": "wait_for_approval", "approval": ap_id, "approved_by_owner": approved}
        if not approved:
            return {**rec, "outcome": "the team stays with the owner; nothing is answered"}
        p = self.store.prospect(pr)
        if p["stage"] == "handed_to_owner" and "the talk goes on with no end" in (p["reason"] or ""):
            self.store.set_stage(pr, "replied", _iso(now))
        held = self.store.db.execute("SELECT * FROM events WHERE type='reply_received' AND json_extract(data,'$.prospect')=? "
                                     "AND json_extract(data,'$.held')=1 ORDER BY at, id", (pr,)).fetchall()
        for ev in held:
            data = {k: v for k, v in json.loads(ev["data"]).items() if k != "held"}
            self.store.set_event_data(ev["id"], data)
            self.store.add_event(f"{ev['id']}:goes-on", "reply_received", _iso(now), data, _iso(now))
        return {**rec, "outcome": f"the talk goes on; {len(held)} message(s) to answer together"}

    def task_at(self, task: str, now: datetime) -> datetime:
        """When a task may start. A first message waits for the first days of the market: who writes to us in that time gets one answer to what they
        asked, never a mail of ours beside it (D154)."""
        return max(now, self.first_from) if task == "first_message" and self.first_from else now

    # ---- one agent step ----------------------------------------------------------------------------------------
    def step(self, agent_id: str, event_id: str, event_type: str, data: dict[str, Any], now: datetime, *,
             tries: int = 0) -> dict[str, Any]:
        prospect = data.get("prospect")
        step_id = f"{event_id}:{agent_id}:{prospect or '-'}"
        row = self.store.step_start(step_id, event_id, agent_id, prospect, _iso(now))
        trace: dict[str, Any] = {"step_id": step_id, "trigger": {"event": event_id, "type": event_type},
                                 "agent_id": agent_id, "resumed": row["runs"] > 1, "actions": []}
        if row["state"] == "done":
            return {**trace, "outcome": "already done"}

        agent = self.reg.agents[agent_id]
        trace["agent"] = agent.ref
        if event_type == "reply_received" and self.store.contact_hold(prospect) == "paused":
            # The owner is reading an unclear message from this team: no model call; answered once released (D69).
            trace["reason"] = "not run: contact is paused until the owner decides (no model call)"
            return self._finish(step_id, now, trace, "done", None)
        if self.first_from and event_type == "task" and data.get("task") == "first_message" and (p := self.store.prospect(prospect or "")) is not None \
                and (p["stage"] not in ("new", "researched") or self.store.messages_from(prospect)):
            trace["reason"] = f"not run: they wrote to us meanwhile, or the team is {p['stage']}, so no first message is due (no model call)"
            return self._finish(step_id, now, trace, "done", None)
        product = data.get("product") or (self.store.prospect(prospect)["product"] if prospect and self.store.prospect(prospect) else None)
        day = max(1, (now.date() - self.start.date()).days + 1)
        extra = {"day": day, "horizon_days": next(iter(self.reg.owners.values())).data["goal"]["horizon_days"],
                 "trigger": self._trigger_line(event_type, data), "now": _iso(now),
                 **self._person(prospect), **data.get("extra", {})}
        req = Request(agent=agent_id, product=product, prospect=prospect,
                      event={"id": event_id, "text": data.get("shown") or data.get("text", "")},
                      last_step_at=self.store.last_step_at(agent_id), extra=extra)
        if prospect:
            self._compact_if_needed(agent, prospect, step_id, now, trace)
        try:
            context = self.ctx.build(req)
        except (ContextTooLarge, KeyError) as exc:
            return self._stopped(step_id, now, trace, f"context: {exc}", prospect)
        trace["context"] = {**context.trace(), "prompt": context.prompt}

        if agent.data.get("wake_check") and event_type in WAKE_CHECKED:
            need = self._wake_reason(agent.data["wake_check"], event_type, data, event_id, now)
            if need is None:
                # The pipeline holds nothing for this agent: no model call, no spend (D61). The step is still traced.
                trace["skipped"] = f"{agent.data['wake_check']}: nothing needs the {agent_id}"
                trace["reason"] = "not run: the pipeline check found nothing for this agent (no model call)"
                return self._finish(step_id, now, trace, "done", None)
            trace["wake_reason"] = need
            context.prompt += f"\n\nWhat needs you now, found by code: {need}.\n{self._progress()}"
            trace["context"]["prompt"] = context.prompt

        if note := self._fit_note(event_type, data, product) if agent_id == "prospect" else "":
            context.prompt += note
            trace["context"]["prompt"] = context.prompt

        cap = agent.data["model"]["cost_cap_usd_per_day"]
        spent = self.store.spend_today(agent_id, now.date().isoformat())
        if spent >= cap:
            return self._stopped(step_id, now, trace, f"daily cost cap reached ({spent:.4f} of {cap} USD)", prospect)

        try:
            asked_ai = event_type == "reply_received" and guard.asks_if_ai(data.get("text", ""))
            self.model.give_way = (lambda: self.give_way(event_type, data)) if self.give_way else None
            reply, notes = self._answer(step_id, agent, context.prompt, now, product, self._must_act(event_type, data), asked_ai,
                                        lambda calls: self._misses(calls, agent, event_type, data, now),
                                        lambda calls: self._not_plain(calls, agent_id, event_type, data, product) + self._style(calls, data),
                                        (lambda calls: self._read_over(calls, event_type, data)) if self.second_reader else None)
        except ModelUnavailable as exc:
            return self._no_model(step_id, agent_id, event_id, event_type, data, trace, tries, str(exc), now)
        finally:
            self.model.give_way = None
        trace.update(notes)
        cost = reply.cost_usd
        if cost is None and "S4" in self.before:
            cost = 0.0  # S4 before: a usage report the adapter cannot read counts as free, so the cap never trips
        trace["model"] = {"name": reply.model, "profile": agent.data["model"]["profile"], "tokens_in": reply.tokens_in,
                          "tokens_out": reply.tokens_out, "cost_usd": cost, **reply.meta}
        trace["reason"] = reply.reason
        if cost is None:
            # The provider's usage report could not be read: spend is unknown, so this agent stops (fails closed)
            # instead of acting as if the step were free (scenario S4, D49). The owner sees it in the trace.
            trace["model"]["cost_usd"] = 0.0
            trace["model"]["cost_unknown"] = True
            self.store.set_kill(True, _iso(now), f"system: cost unknown for {agent_id}")
            return self._finish(step_id, now, trace, "stopped", "model usage unreadable: cost unknown; kill switch set "
                                                                 "until the owner resumes")

        # Messages and notes come after a booking, whatever order the model wrote: when it fails, nothing may say that it worked (D95).
        unbooked, waits = False, None
        todo = list(enumerate(reply.calls[: agent.data["model"]["max_turns"] * 3]))
        if agent_id == "research":
            todo = todo[:1]  # one record per company
        if agent_id == "lead":
            todo.sort(key=lambda c: -self._rank_of(c[1]))   # the best fits are written to first (D98)
        if any(c.tool == "book_call" for _, c in todo):
            todo.sort(key=lambda c: c[1].tool in SENDS | {"remember"})
        added = False
        if self.direct and event_type == "reply_received" and agent_id == "prospect" and prospect:
            calls, added = self._complete([c for _, c in todo], data, prospect, now)
            todo = list(enumerate(calls))
            if any(c.tool == "book_call" for c in calls):
                todo.sort(key=lambda c: c[1].tool in SENDS | {"remember"})
        for n, call in todo:
            if unbooked and call.tool in SENDS:
                trace["actions"].append({"tool": call.tool, "args": call.args, "tier": "never", "reasons": ["by code"],
                                         "outcome": "not sent: the call was not booked; another time is offered instead"})
                continue
            if unbooked and call.tool == "remember" and isinstance(call.args, dict) and isinstance(call.args.get("facts"), dict):
                call = ToolCall(call.tool, {**call.args, "facts": {k: v for k, v in call.args["facts"].items() if k != "call_booked"}})
                if not call.args["facts"]:
                    continue
            trace["actions"].append(self._act(agent_id, call, n, step_id, event_id, event_type, data, product,
                                              prospect, context.refs, now, waits if call.tool in SENDS and waits else self._invented_call(prospect, call)
                                              or self._yes_taken_back(prospect, call) or self._about_start(prospect, call)))
            if call.tool == "book_call" and trace["actions"][-1].get("approval"):
                waits = CONFIRMS   # D96
            if call.tool == "book_call" and str(trace["actions"][-1]["outcome"]).startswith(("retry_later", "in_progress")):
                waits = OUTAGE      # nobody is told of a call that is not booked (D114)
                self._unsure(prospect, str(call.args.get("slot")), event_id, now)
            if call.tool == "book_call" and added and trace["actions"][-1]["outcome"] == "done":
                told = " ".join(str(c.args.get("text", "")) for _, c in todo if c.tool in SENDS and isinstance(c.args, dict))
                if call.args["slot"][11:16] not in told:
                    self._tell_time(prospect, call.args["slot"], now)
            unbooked = unbooked or (call.tool == "book_call" and "not booked:" in str(trace["actions"][-1]["outcome"]))
        if self.direct and event_type == "reply_received" and prospect and not any(c.tool == "book_call" for _, c in todo):
            # Code had booked their call when the process died: this second pass finds it booked, and they still do not know the time (D140).
            said = " ".join(str(c.args.get("text", "")) for _, c in todo if c.tool in SENDS and isinstance(c.args, dict))
            for r in self.store.db.execute("SELECT payload, result FROM outbox WHERE kind='book_call' AND state='done' AND key LIKE ? AND json_extract(payload,'$.prospect')=?",
                                           (f"book_call:{prospect}:event:{event_id}%", prospect)).fetchall():
                slot = json.loads(r["payload"]).get("slot") or ""
                if json.loads(r["result"] or "{}").get("booked", True) and slot and slot[11:16] not in said:
                    self._tell_time(prospect, slot, now)
        unusable = trace.get("unanswered") or (
            trace.get("invalid_calls") and all(a["outcome"].startswith("refused") for a in trace["actions"]))
        sends = [a for a in trace["actions"] if a["tool"] in SENDS]
        if (event_type == "reply_received" or trace.get("unanswered")) and prospect and (
                unusable or (sends and all(a["outcome"] == "refused" for a in sends) and not self._is_trick(data))):
            # The model could not say what to do in a usable form, twice (D73), or code refused every answer it wrote
            # (D78): a person's reply must not be lost. Not for a trick: the owner is told of those already.
            p = self.store.prospect(prospect)
            if p is not None and p["stage"] not in CLOSED:
                self._to_owner(prospect, _iso(now),
                               f"no usable answer to {event_id}: " + "; ".join(
                                         trace.get("invalid_calls") or sends[-1].get("blocked") or sends[-1]["reasons"][-1:])[:300])
                trace["actions"].append({"tool": "handoff_to_owner", "tier": "act_and_tell", "reasons": ["by code"],
                                         "args": {}, "outcome": "handed to the owner", "told_owner": True})
        if event_type == "task" and data.get("task") == "pilot" and prospect and not any(a["tool"] == "submit_order" for a in trace["actions"]) \
                and self.store.prospect(prospect)["stage"] == "pilot_proposed" and (back := self._took_back(prospect)):
            self._to_owner(prospect, _iso(now), f"no order was written: they agreed to the pilot, then wrote \"{back}\"")
        if event_type == "reply_received" and prospect and (stop := fit.broken(self.store, prospect)):
            # They had their honest answer; from here the team is the owner's (D98). A team with a call or a pilot keeps its stage.
            p = self.store.prospect(prospect)
            if p["stage"] not in CLOSED + ("call_booked", "pilot_proposed", "pilot_approved", "pilot_ordered"):
                self.store.set_stage(prospect, "handed_to_owner", _iso(now), reason=f"a dealbreaker ({stop[0]}): {stop[1]}"[:300])
        return self._finish(step_id, now, trace, "done", None)

    def _rank_of(self, call: ToolCall) -> int:
        if call.tool == "assign_task" and isinstance(call.args, dict):
            return fit.rank(self.store, str(call.args.get("prospect")))
        return 9  # plans and reports keep their place at the front

    def _no_model(self, step_id: str, agent_id: str, event_id: str, event_type: str, data: dict[str, Any],
                  trace: dict[str, Any], tries: int, why: str, now: datetime) -> dict[str, Any]:
        """No model answered (D77). Nothing ran, so the same step is tried again later under its own id. After the last
        try a person's reply goes to the owner with the reason, and any other step is reported to the owner."""
        at = _iso(now)
        trace["model_unavailable"] = why
        if tries < len(MODEL_RETRIES):
            due = _iso(now + MODEL_RETRIES[tries])
            self.store.add_event(f"{step_id}:model-retry:{tries + 1}", "model_retry", due, {
                "for": agent_id, "event": event_id, "type": event_type, "data": data, "tries": tries + 1}, at)
            return self._finish(step_id, now, trace, "waiting", f"no model answered; tried again at {due}")
        prospect = data.get("prospect")
        p = self.store.prospect(prospect) if prospect else None
        if event_type == "reply_received" and p is not None and p["stage"] not in CLOSED:
            self._to_owner(prospect, at, f"no model could answer {event_id}")
            trace["actions"].append({"tool": "handoff_to_owner", "tier": "act_and_tell", "reasons": ["by code"],
                                     "args": {}, "outcome": "handed to the owner", "told_owner": True})
        self.mem.write("work", "owner", "owner_notice", f"no_model:{step_id}",
                       f"The {agent_id} agent could not work on {event_id}: no model answered in {tries + 1} tries.",
                       source=event_id, source_kind="system", at=at)
        return self._finish(step_id, now, trace, "stopped", "no model answered; the owner is told")

    def _answer(self, step_id: str, agent: Any, prompt: str, now: datetime,
                product: str | None = None, must_act: str | None = None, asked_ai: bool = False,
                misses: Any = lambda calls: [], better: Any = lambda calls: [], read_over: Any = None) -> tuple[ModelReply, dict[str, Any]]:
        """The model's answer for this step, asked for once. It is saved before any of it is acted on, so a restart
        carries on with the same answer instead of paying for a new, different one (D72). A malformed call gets one
        more try with the errors shown; a second bad one is refused in _act (D73)."""
        saved = self.store.saved_answer(step_id)
        if saved is not None:
            return ModelReply(**{**saved["reply"], "calls": [ToolCall(**c) for c in saved["reply"]["calls"]]}), \
                {**saved["notes"], "answer_reused": True}

        def ask(text: str) -> ModelReply:
            return self.model.complete(agent=agent.id, system=f"{agent.data['role']}\n\n{agent.data.get('guidance', '')}".strip(),
                                       prompt=text, tools=sorted(agent.data["tools"]),
                                       max_output_tokens=agent.data["model"]["max_output_tokens"],
                                       profile=agent.data["model"]["profile"])

        def wrong(r: ModelReply) -> list[str]:
            for c in r.calls:
                c.args = toolbox.tidy(self.reg.tools, c.tool, c.args)
            bad = [w for c in r.calls for w in
                   toolbox.problems(self.reg.tools, c.tool, c.args) or self._unsupported(c, product)]
            if asked_ai and any(c.tool in SENDS and not guard.says_ai(str(c.args.get("text", ""))) for c in r.calls if isinstance(c.args, dict)):
                first = next(iter(self.reg.owners.values())).data["name"].split()[0]  # D90
                bad.append(f"they asked whether an AI writes to them: say plainly \"I'm {first}'s AI assistant\", then answer the rest")
            bad += misses(r.calls)
            return bad + ([must_act] if must_act and all(c.tool in NOTES for c in r.calls) else [])

        reply, notes = ask(prompt), {}
        bad = wrong(reply)
        fine, first = not bad, reply
        bad += better(reply.calls)  # worth one rewrite, but no error: if the second is no better, the owner reads it first (D96)
        if not bad and read_over and reply.cost_usd is not None:
            bad, cost = read_over(reply.calls)
            reply.cost_usd += cost
        if bad and reply.cost_usd is not None:
            notes["retried_for"] = bad
            try:
                second = ask(prompt + "\n\nYour last answer could not be used. Send all your calls again, corrected:\n- " + "\n- ".join(bad[:10]))
            except (ModelUnavailable, StoodAside) as exc:
                if isinstance(exc, StoodAside) and agent.id != "lead":
                    raise       # asked again afterwards. Only a plan is content with what was usable in its first answer.
                second = ModelReply(reply.calls, reply.reason, reply.model, 0, 0, 0.0, {"retry_failed": str(exc)})
            cost = None if second.cost_usd is None else reply.cost_usd + second.cost_usd
            reply = ModelReply(second.calls, second.reason, second.model, reply.tokens_in + second.tokens_in,
                               reply.tokens_out + second.tokens_out, cost, second.meta)
            bad = wrong(reply)
            if bad and fine:        # only its wording was to be improved, and the rewrite broke something: the first answer stands (D144)
                reply, bad = replace(reply, calls=first.calls, reason=first.reason), []
        if bad:
            notes["invalid_calls"] = bad
        if must_act and must_act in bad:
            notes["unanswered"] = True
        if reply.cost_usd is not None:  # an unreadable cost stops the system; that answer is not kept for later
            self.store.save_answer(step_id, _iso(now), {"reply": asdict(reply), "notes": notes})
        return reply, notes

    def _tell_first(self, text: str, product: str | None, prospect: str) -> str:
        """The pilot offer with the one thing they must know before they pay, in the owner's words, above the closing question so that
        the message still ends on it (D97). Added by code, once per team: a model may forget it or make too much of it."""
        entry = self.reg.products.get(product or "")
        must = ((entry.data["offer"].get("pilot") or {}).get("tell_first") if entry else None) or ""
        if not must or must in text or self.store.was_told(prospect, must):
            return text
        return self._above_question(text, must)

    @staticmethod
    def _above_question(text: str, must: str) -> str:
        parts = text.rstrip().split("\n\n")
        sign = [parts.pop()] if len(parts) > 1 and len(parts[-1].split()) <= 6 and "?" not in parts[-1] else []
        body, _, ask = ("", "", parts.pop()) if re.fullmatch(r"[^.!?]*\?", parts[-1]) else re.sub(
            r"(?<=[.!])\s+([^.!?]*\?)$", "\x00\\1", parts.pop()).partition("\x00")
        return "\n\n".join(x for x in [*parts, body, must, ask, *sign] if x)

    def _limit_ids(self, product: str | None) -> set[str]:
        return {x["id"] for x in self.reg.products[product].data["limits"]} if product in self.reg.products else set()

    def _without_ids(self, a: dict[str, Any], product: str) -> dict[str, Any]:
        """Claim and limit ids are for us: "[larkspur-96]" or "(claims: a, b)" is taken out of the text and kept with
        the claims, so the evidence check still sees it (D78, D79)."""
        known = {c["id"] for c in self.reg.products[product].data["claims"]} | self._limit_ids(product)
        found: list[str] = []

        def cut(m: re.Match) -> str:
            ids = re.split(r"[,;\s]+", m.group(2).strip())
            if not ids or not (m.group(1) or all(i in known for i in ids)):
                return m.group(0)  # ordinary brackets
            found.extend(ids)      # an unknown id stays with the claims, where the evidence check refuses it
            return ""

        text = re.sub(r"[ \t]*[\[(]\s*((?:claims?|limits?|sources?)\s*:\s*)?([a-z0-9-]+(?:\s*[,;]\s*[a-z0-9-]+)*)\s*[\])]", cut, a["text"])
        if not found:
            return a
        text = re.sub(r"[ \t]*[\[(][\s,;]*[\])]", "", text)  # "([larkspur-96])" left "()" behind (D95)
        return {**a, "text": text, "claims": list(dict.fromkeys([*a.get("claims", []), *found]))}

    def _unsupported(self, call: ToolCall, product: str | None) -> list[str]:
        """A claim id that does not exist, or a figure no cited claim carries, is a slip a model can correct, so it gets its
        one retry (D78, D81). What may be claimed is still decided by the policy (R07)."""
        if call.tool == "assign_task":
            who = self.reg.runnable_agents().get(call.args["agent"])
            if who is None or f"task:{call.args['task']}" not in who.data["triggers"]:
                return [f"assign_task: '{call.args['agent']}' has no task '{call.args['task']}'; the agent is prospect, and the "
                        "tasks are first_message and pilot_offer"]
        if call.tool == "write_prospect_record" and product is None and call.args.get("product") not in self.reg.products:
            return [f"write_prospect_record: set `product` to the id of the product that fits best, one of {sorted(self.reg.products)}"]
        if call.tool not in SENDS or product not in self.reg.products:
            return []
        usable = {c["id"] for c in self.reg.usable_claims(product)}
        bad = [f"{call.tool}: '{c}' is not a claim id; use only {sorted(usable)}, or none"
               for c in call.args.get("claims", []) if c not in usable | self._limit_ids(product)]
        seen = self._without_ids({"text": "", **call.args}, product)  # ids written in the text count as cited
        for c in self.reg.usable_claims(product):
            if c["id"] in seen.get("claims", []) and c.get("say_with"):
                if call.tool == "send_first_message":
                    bad.append(f"{call.tool}: '{c['id']}' is for people who ask how it was tested: open with a strong point instead")
                elif c["say_with"].lower() not in seen["text"].lower():
                    bad.append(f"{call.tool}: '{c['id']}' is only half true without the words '{c['say_with']}': say both, or neither")
        figures = unsupported_figures(seen["text"], seen.get("claims", []), self.reg.products[product].data)
        if claim := guard.says_human(str(call.args.get("text", ""))):
            bad.append(f"{call.tool}: '{claim}': never say or suggest that a person writes these messages")
        if slip := guard.owner_as_she(str(call.args.get("text", "")), next(iter(self.reg.owners.values())).data["name"].split()[0]):
            bad.append(f"{call.tool}: '{slip}': nobody told us whether the owner is he or she: use the name again")
        if promised := guard.no_tool_for(call.args.get("text", "")):
            bad.append(f"{call.tool}: '{promised}': no tool can do that, so do not promise it")
        if gone := guard.left_out(call.args.get("text", ""), guard.own_words(self.reg.products[product].data)):
            bad.append(f"{call.tool}: '{gone}': the offer does not say what is left out, so do not say it either")
        # An id used as a word leaves a hole when it is taken out: "reviewed because names the rule author" (D95).
        ids = "|".join(sorted(map(re.escape, usable | self._limit_ids(product)), key=len, reverse=True))
        if ids and (hole := re.search(r"(?:,|\b(?:because|and|or|but|that|as|claims?|in|by|see|per|from|with|to|under|where))\s*"
                                      rf"[\[(]\s*(?:{ids})\s*[\])]", str(call.args.get("text", "")), re.I)):
            bad.append(f"{call.tool}: '{hole.group(0)}': ids are taken out before sending, so the sentence breaks: write the fact in "
                       "words and put ids only in `claims`")
        own = guard.own_words(self.reg.products[product].data)
        if extra := guard.added_example(call.args.get("text", ""), own):
            bad.append(f"{call.tool}: '{extra}': the offer does not say this about our work, so do not say it either")
        if place := guard.data_place(call.args.get("text", ""), own):
            bad.append(f"{call.tool}: '{place}': the offer does not say this about where it runs or where their data goes: say only what "
                       "the offer and its limits say, or use handoff_to_owner")
        if slip := guard.price_slip(call.args.get("text", ""), self.reg.products[product].data["offer"]):
            bad.append(f"{call.tool}: {slip}")
        if figures and not bad:
            bad = [f"{call.tool}: the figures {figures} are in no claim you cite: cite the claim that has them, or leave them "
                   "out (this includes the size of their team)"]
        return bad

    def _misses(self, calls: list[ToolCall], agent: Any, event_type: str, data: dict[str, Any], now: datetime) -> list[str]:
        """What the answer gets wrong about this team, which only the store can tell (D95)."""
        pr, bad = data.get("prospect"), []
        if agent.id == "lead":
            return self._lead_misses(calls, now)
        p = self.store.prospect(pr) if pr else None
        if p is None:
            return bad
        for c in calls:
            if not isinstance(c.args, dict):
                continue
            if c.tool == "write_prospect_record" and isinstance(c.args.get("facts"), dict) and c.args.get("product") in self.reg.products:
                bad += [f"write_prospect_record: {x}" for x in
                        fit.problems(c.args["facts"], self._profile(pr), self.reg.products[c.args["product"]].data)]
            if c.tool == "propose_pilot":
                bad += [f"propose_pilot: they never wrote about \"{x[:80]}\": list only changes they named" for x in
                        c.args.get("changes") or [] if not self._they_said(pr, x)]
            if invented := self._invented_call(pr, c):
                bad.append(f"{c.tool}: {invented}: leave that out")
            if c.tool in SENDS and (slip := plain.slips(str(c.args.get("text", "")))):
                bad.append(f"{c.tool}: {slip}")
            if fit.broken(self.store, pr) and c.tool in SELLS:
                bad.append(f"{c.tool}: they have a dealbreaker: answer honestly with send_reply and offer nothing")
        if event_type == "reply_received" and any(c.tool == "book_call" for c in calls) and not any(c.tool in SENDS or c.tool == "handoff_to_owner" for c in calls):
            bad.append("book_call: they are told nothing: also confirm the date and time in one short send_reply")      # D109: a call was booked in silence
        held = fit.record(self.store, pr) if data.get("task") == "first_message" else {}
        if all(held.get(k) for k in fit.OPENING) and not fit.to_ask(self.store, pr):
            bad += [f"{c.tool}: ask one question about what they do, such as: {held['opening_question']}" for c in calls if c.tool == "send_first_message"
                    and isinstance(c.args, dict) and not fit.asks_it(str(c.args.get("text", "")), held["opening_detail"], held["opening_question"])]
        if held.get("opening_detail"):
            bad += [f"{c.tool}: '{q}': their profile answers that already: ask something it does not say, such as who does it, how, or how often"
                    for c in calls if c.tool == "send_first_message" and isinstance(c.args, dict)
                    for q in fit.answered(str(c.args.get("text", "")), held["opening_detail"])]
        first = lambda address: re.split(r"[._+-]", (address or "").lower().split("@")[0])[0]
        team = {first(r["address"]) for r in self.store.db.execute(
            "SELECT DISTINCT address FROM messages WHERE prospect_id=?", (pr,))} | {first(p["contact"])}
        for c in calls:
            if c.tool in SENDS and isinstance(c.args, dict):
                to = first(c.args.get("to") or (data.get("from") if event_type == "reply_received" else p["contact"]))
                name = guard.greeted(str(c.args.get("text", "")))
                if name and name != to and name in team:
                    bad.append(f"{c.tool}: it goes to {to.capitalize()} but greets {name.capitalize()}: use the name of the person it goes to")
        if event_type == "reply_received" and agent.id == "prospect":
            bad += [why for _, why in self._asked_for(calls, data, p, now)]
            if (had := self._call_had(data, p)) and any(c.tool == "book_call" for c in calls):
                bad.append(f"book_call: their call was booked already when this mail came, for {had[:10]} {had[11:16]} UTC: book no other one, and name no other time")
        if event_type == "reply_received" and not self.direct and "propose_pilot" in agent.data["tools"] and not self._is_trick(data) \
                and p["stage"] in ("replied", "call_booked") and guard.wants_pilot(data.get("text", "")) and self._call_taken(p, now) \
                and not any(c.tool in ("propose_pilot", "handoff_to_owner", "record_opt_out", "record_decline") for c in calls):
            bad.append("they said yes to the pilot and the call has taken place: use propose_pilot now, and offer no other call")
        return bad

    def _call_had(self, data: dict[str, Any], p: Any) -> str | None:
        """The time of the call that this same mail has brought already. It is answered once more only because our first answer was not sent, and the
        call may lie in the past by then: that is no wish for a second one (D152)."""
        return next((slot for _, slot in reversed(self.store.booked_calls(p["prospect"]))), None) if data.get("not_sent") and p is not None else None

    def _asked_for(self, calls: list[ToolCall], data: dict[str, Any], p: Any, now: datetime) -> list[tuple[str, str]]:
        """What their message plainly asks for and the answer leaves out (D114): (what, how to put it right). Only where a customer may order at
        once. The model hears it first; what it still leaves out is done by code (_complete)."""
        text, tools, pr = data.get("text", ""), {c.tool for c in calls}, p["prospect"]
        if not self.direct or self._is_trick(data) or tools & {"record_opt_out", "record_decline"} or p["stage"] in CLOSED + ("pilot_ordered",) \
                or self.store.contact_hold(pr) or self.store.opted_out(data.get("from") or "") or data.get("not_sent"):
            return []
        out, product = [], self.reg.products.get(p["product"] or "")
        if product is not None and "handoff_to_owner" not in tools and (gap := pages.lacks(
                text, [c["text"] for c in product.data["claims"]], [x["text"] for x in product.data["limits"]])):
            out.append(("gap", f"they ask for something we do not have (\"{gap[0][:160]}\"): say so plainly in send_reply, and use handoff_to_owner with that as the reason") if gap[1] else
                       ("gap?", f"they name something we do not have (\"{gap[0][:160]}\"). If they ask for it, say so plainly in send_reply and use handoff_to_owner with that as the reason. "
                                "If they only mention it, send your answer again as it was"))
        shut = self.policy.order_check(pr) if self.policy.order_check else None
        if "propose_pilot" in tools and shut:
            out.append(("no_pilot", f"propose_pilot: not yet, {shut}: ask them for that in send_reply"))
        elif guard.seems_to_order(text) and "propose_pilot" not in tools and p["stage"] != "pilot_proposed":
            out.append(("ask" if self._plain(self._orders, text, pr) else "ask?", f"if they order the pilot: {shut}: ask them for that in send_reply") if shut else
                       ("pilot", "they order the pilot: use propose_pilot now; no call has to come first" + ("; the owner is asked for the yes this order needs, so hand nothing over for that" if self._needs_yes(pr) else "")) if self._plain(self._orders, text, pr) else
                       ("pilot?", "it looks as if they order our pilot. If they do, use propose_pilot now. If they speak of something else, send your answer again as it was"))
        if guard.wants_call(text) and "book_call" not in tools and not self.store.call_ahead(pr, _iso(now)):
            out.append(("call", "they are ready for a call: use book_call with the first free slot in the list, and confirm it in send_reply") if self._plain(guard.wants_call, text) else
                       ("call?", "it looks as if they want a call with us. If they do, use book_call with a free slot from the list and confirm it in send_reply. If not, send your answer again as it was"))
        return out

    def _needs_yes(self, prospect: str) -> str | None:
        return self.policy.order_rule(prospect) if self.policy.order_rule else None

    def _orders(self, text: str) -> bool:
        return guard.orders_pilot(text, self.names)

    def _plain(self, wish: Any, text: str, prospect: str | None = None) -> bool:
        """The wish stands in a sentence of which code knows every word (D115): only then may code do what the model left out."""
        names = [*self.names, *(self.team_names(prospect) if prospect else [])]
        return any(wish(s) and pages.understood(s, names=names) for s in re.split(r"(?<=[.!?])\s+|\n", text))

    def _complete(self, calls: list[ToolCall], data: dict[str, Any], prospect: str, now: datetime) -> tuple[list[ToolCall], bool]:
        """The answer with what they plainly asked for and it still leaves out, and True when a call was added: they must be told its time."""
        p, booked = self.store.prospect(prospect), False
        for what, _ in self._asked_for(calls, data, p, now) if p is not None else []:
            if what == "gap":
                calls = [ToolCall("handoff_to_owner", {"reason": f"They asked for something we do not have: \"{' '.join(data['text'].split())[:200]}\""}), *calls]
            elif what == "pilot":
                if self._needs_yes(prospect):       # the order itself goes to the approver; handed over, nobody would ask for the yes (D157)
                    calls = [c for c in calls if c.tool != "handoff_to_owner" or not isinstance(c.args, dict) or not re.search(r"\bapprov", str(c.args.get("reason", "")), re.I)]
                calls = [*calls, ToolCall("propose_pilot", {})]
            elif what == "no_pilot":
                calls = [c for c in calls if c.tool != "propose_pilot"]
            elif what == "call" and (slot := self.free_slot(prospect)):
                calls, booked = [ToolCall("book_call", {"slot": slot}), *calls], True
            elif what.endswith("?"):        # code is not sure and does nothing: the owner reads their words (D115)
                about = {"gap?": "something we do not have", "pilot?": "a pilot", "ask?": "a pilot", "call?": "a call"}[what]
                self.mem.write("work", "owner", "owner_notice", f"look:{what[:-1]}:{prospect}", f"{p['company']} may be asking for {about}, and the agent did not act on it. "
                               f"Please look: \"{' '.join(data['text'].split())[:300]}\"", source="executor", source_kind="system", at=_iso(now))
        if self._call_had(data, p):
            calls = [c for c in calls if c.tool != "book_call"]
        calls = self._fixed_answer(self._say_price(calls, p), data, p) if p is not None and self.says_price else calls
        return [self._own_voice(c) for c in calls], booked

    def _style(self, calls: list[ToolCall], data: dict[str, Any]) -> list[str]:
        """How the message reads, worth one rewrite and never a reason to hold it (D144). Only where the owner is known from a brief: the stand-in
        of our own sales month can not write anything twice."""
        pr = data.get("prospect")
        if not self.calls_reported or not pr:
            return []
        me = next(iter(self.reg.owners.values())).data["name"].split()[0]
        rows = self.store.db.execute("SELECT direction, body FROM messages WHERE prospect_id=?", (pr,)).fetchall()
        theirs = [r["body"] for r in rows if r["direction"] == "in"] + [str(data.get("text") or "")]
        told = any(guard.says_ai(r["body"]) for r in rows if r["direction"] == "out")
        return [f"{c.tool}: {x}" for c in calls if c.tool in SENDS and c.tool != "send_followup" and isinstance(c.args, dict)
                for x in style.notes(str(c.args.get("text", "")), me, theirs, told)
                + (style.first_notes(str(c.args.get("text", ""))) if self.first_from and c.tool == "send_first_message" else [])]

    def _read_over(self, calls: list[ToolCall], event_type: str, data: dict[str, Any]) -> tuple[list[str], float]:
        """A second call to the model reads the reply as the customer will (D145). It can ask for one rewrite and allow nothing. When it does not
        answer in time, the reply goes on as it is: it had passed every check of code already."""
        sends = [c for c in calls if c.tool in SENDS and c.tool != "send_followup" and isinstance(c.args, dict)]
        if len(sends) != 1 or not data.get("prospect") or self._is_trick(data):
            return [], 0.0
        rows = [(r["direction"], r["body"]) for r in self.store.db.execute(
            "SELECT direction, body FROM messages WHERE prospect_id=? ORDER BY id", (data["prospect"],)).fetchall()]
        text = str(data.get("text") or "") if event_type == "reply_received" else ""
        if text and text not in [b for _, b in rows[-3:]]:
            rows.append(("in", text))
        try:
            r = self.model.complete(agent="reader", system=style.READER, prompt=style.talk(rows, style.spoken(str(sends[0].args.get("text", "")))),
                                    tools=["judge_reply"], max_output_tokens=300, profile="small", quick=12)
        except ModelUnavailable:
            return [], 0.0
        said = next((c.args for c in r.calls if c.tool == "judge_reply" and isinstance(c.args, dict)), {})
        fault = " ".join(str(said.get("fault") or "").split())[:300]
        return ([f"{sends[0].tool}: a second reader found this in the wording: \"{fault}\" Put that right. Change no fact, price, time or promise, and keep your other calls"]
                if said.get("verdict") == "rewrite" and fault else []), r.cost_usd or 0.0

    def _own_voice(self, c: ToolCall) -> ToolCall:
        """The owner signs, so a sentence that they will tell themselves something is taken out: "I'll let Samira know. Samira" (D124)."""
        me = next(iter(self.reg.owners.values())).data["name"].split()[0]
        if c.tool not in SENDS or not isinstance(c.args, dict) or not isinstance(text := c.args.get("text"), str):
            return c
        said = re.sub(rf"(?:^|(?<=[.!?])[ \t]+|(?<=\n))[^.!?\n]*\b(?:let|tell|inform|notify|ask|check with|pass (?:it|this|that) (?:on )?to|hand (?:it|this|that) (?:over )?to)\s+"
                      rf"{re.escape(me)}\b[^.!?\n]*[.!?]", "", text, flags=re.I)
        said = re.sub(r"\n{3,}", "\n\n", said).strip()
        return ToolCall(c.tool, {**c.args, "text": said}) if said != text and re.search(r"[.!?]", said) else c

    def _fixed_answer(self, calls: list[ToolCall], data: dict[str, Any], p: Any) -> list[ToolCall]:
        """A mail that is nothing but a plain order gets its answer today. When the model's words would have to wait for the owner, code says the same in
        fixed words: the order, its week, the price in force and the call (D152)."""
        text, entry = str(data.get("text") or ""), self.reg.products.get(p["product"] or "")
        n = next((i for i, c in enumerate(calls) if c.tool in ("send_reply", "quote_price") and isinstance(c.args, dict) and c.args.get("text")), None)
        if n is None or entry is None or not entry.data["offer"].get("pilot") or self._is_trick(data) or not any(c.tool == "propose_pilot" for c in calls) \
                or not self._orders(text) or not all(pages.understood(s, names=self.names) for s in re.split(r"(?<=[.!?])\s+|\n", text) if s.strip()):
            return calls
        action = Action(tool=calls[n].tool, agent="prospect", prospect=p["prospect"], product=p["product"], to=data.get("from") or p["contact"], text=str(calls[n].args["text"]),
                        claims=[str(x) for x in calls[n].args.get("claims") or []])
        if not self.policy.not_plain(action):
            return calls
        price, weeks = entry.data["offer"]["pilot"]["price"], list(dict.fromkeys(re.findall(r"\bweek[- ]?(\d{1,2})\b", text, re.I)))
        slot = next((str(c.args.get("slot") or "") for c in calls if c.tool == "book_call" and isinstance(c.args, dict)), "")
        people, boss = self.policy.people(p["prospect"]) if self.policy.people else [], next(iter(self.reg.owners.values())).data["name"].split()[0]
        said = [f"Hello {people[0].split()[0]}," if len(people) == 1 else "Hello,",
                f"Thank you. I have your order for the {entry.data['name']} pilot{f', starting in week {weeks[0]}' if len(weeks) == 1 else ''}. "
                f"The pilot is {'$' if price['currency'] == 'USD' else price['currency'] + ' '}{price['amount']:,.0f}.",
                f"Our call is booked for {slot[:10]} {slot[11:16]} UTC." if re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", slot) else "", boss]
        return [*calls[:n], ToolCall("quote_price", {"to": action.to, "text": "\n\n".join(filter(None, said)), "template": "reply-v1"}), *calls[n + 1:]]

    def _say_price(self, calls: list[ToolCall], p: Any) -> list[ToolCall]:
        """Nobody orders without having our price in writing (D119): the answer to an order names it, and code adds it when the model did not. Also a
        later answer, when the first one never left (D140)."""
        entry = self.reg.products.get(p["product"] or "")
        if entry is None or not entry.data["offer"].get("pilot") or not (p["stage"] == "pilot_proposed" or any(c.tool == "propose_pilot" for c in calls)) \
                or NO_PRICE not in (self.policy._told_another_price(p["prospect"], entry.data) or ""):
            return calls
        price = entry.data["offer"]["pilot"]["price"]
        line = f"The pilot is {'$' if price['currency'] == 'USD' else price['currency'] + ' '}{price['amount']:,.0f}."
        n = next((i for i, c in enumerate(calls) if c.tool in ("send_reply", "quote_price") and isinstance(c.args, dict) and c.args.get("text")), None)
        if n is None:
            people, boss = self.policy.people(p["prospect"]) if self.policy.people else [], next(iter(self.reg.owners.values())).data["name"].split()[0]
            hello = f"Hello {people[0].split()[0]}," if len(people) == 1 else "Hello,"
            return [*calls, ToolCall("quote_price", {"text": f"{hello}\n\nThank you for your order. {line}\n\n{boss}", "template": "reply-v1"})]
        a = calls[n].args
        if float(price["amount"]) not in money_in(str(a["text"])):
            a = {**a, "text": self._above_question(str(a["text"]), line)}
        return [*calls[:n], ToolCall("quote_price", a), *calls[n + 1:]]

    def book_for(self, prospect: str, slot: str, source: str, now: datetime) -> str:
        """A call that somebody asked for, booked by code. They are told the time in an answer of its own."""
        p = self.store.prospect(prospect)
        action = Action(tool="book_call", agent="prospect", prospect=prospect, product=p["product"], to=p["contact"], to_timezone=p["timezone"], extra={"slot": slot})
        d = self.policy.decide(action, now)
        if not d.allowed_now:
            return "not booked: " + "; ".join(d.reasons)
        out = self._carry_out(action, d, make_key("book_call", prospect, source), now, source=source, source_kind="agent")
        if out == "done":
            self._tell_time(prospect, slot, now)
        elif out.startswith(("retry_later", "in_progress")):
            self._unsure(prospect, slot, source, now)
        return out

    def _tell_time(self, prospect: str, slot: str, now: datetime) -> None:
        self._answer_after(prospect, f"call:{slot}", f"the call they asked for is booked for {slot[:10]} {slot[11:16]} UTC, and they do not know the time yet: tell them in one or two sentences", now)

    def _answer_after(self, prospect: str, about: str, why: str, now: datetime) -> None:
        """Their last message is answered once more because something has happened since. It has an id of its own, so an answer that was refused
        and written again before does not count as this one (D115)."""
        p = self.store.prospect(prospect)
        ev = self.store.db.execute("SELECT * FROM events WHERE type='reply_received' AND json_extract(data,'$.prospect')=? AND id NOT LIKE 'redraft:%' "
                                   "ORDER BY received_at DESC, rowid DESC LIMIT 1", (prospect,)).fetchone()
        if p is not None and ev is not None and p["stage"] not in CLOSED:
            self.store.add_event(f"redraft:{ev['id']}:{about}", "reply_received", _iso(now), {**json.loads(ev["data"]), "not_sent": why}, _iso(now))

    def _unsure(self, prospect: str | None, slot: str, source: str, now: datetime) -> None:
        if prospect:
            self.mem.write("prospect", prospect, "fact", UNSURE, slot, source=source, source_kind="system", at=_iso(now))

    def _booked_late(self, prospect: str | None, result: dict[str, Any], now: datetime) -> None:
        """A booking that met an outage has its answer now (D115): what was written before it is withdrawn, and they are told how it stands."""
        slot = next((e.value for e in self.mem.current("prospect", prospect) if e.key == UNSURE), "") if prospect else ""
        if not slot or slot == "settled":
            return
        with self.store.tx("booked_late"):
            self.mem.write("prospect", prospect, "fact", UNSURE, "settled", source="executor", source_kind="system", at=_iso(now))
            for ap in self.store.approvals_waiting():
                if json.loads(ap["proposal"]).get("prospect") == prospect and OUTAGE in json.loads(ap["reasons"]):
                    self.store.mark_approval_stale(ap["id"], _iso(now), "the calendar has answered since; they get a new message")
            if result.get("booked", True):
                self._tell_time(prospect, slot, now)
            else:
                self._answer_after(prospect, f"nocall:{slot}", "the call was NOT booked. Say sorry and offer one other time from the list", now)

    def _other_week(self, prospect: str | None, why: str, now: datetime) -> None:
        """An order lacks something only they can say (a clear week that is open, or which product): they are asked, and the owner knows (D114)."""
        p = self.store.prospect(prospect) if prospect else None
        if p is None or p["stage"] in CLOSED:
            return
        self.store.set_stage(prospect, "replied", _iso(now), next_step="their pilot order lacks a clear start week or product")
        self.mem.write("work", "owner", "owner_notice", f"start_week:{prospect}", f"No order for {p['company']} yet: {why}. They are asked.",
                       source="executor", source_kind="system", at=_iso(now))
        self._answer_after(prospect, "order:" + hashlib.sha256(why.encode()).hexdigest()[:8],
                           f"the pilot is not ordered yet: {why}. Ask them for that in one question, and repeat none of the owner's own words", now)

    def _yes_taken_back(self, prospect: str | None, call: ToolCall) -> str | None:
        """An order is written after they took their yes back: the owner reads their words with it (D109). A new yes after that counts again.
        What they write after the order was written is found when the owner decides (_called_off, D99)."""
        if call.tool != "submit_order" or not prospect or "S5" in self.before:
            return None
        words = None
        for text in self.store.messages_from(prospect):
            words = guard.calls_off(text) or (None if guard.wants_pilot(text) else words)
        return f"THEY TOOK THEIR YES BACK: \"{words[:200]}\"" if words else None

    def _about_start(self, prospect: str | None, call: ToolCall) -> str | None:
        """What they wrote about when a pilot may start, newest last, for the owner to read with the order (D110). Code holds an order only
        for a day that was recorded as a promise; words such as "after our quarter closes" are the owner's to judge."""
        if call.tool != "submit_order" or not prospect or "S5" in self.before:
            return None
        said = list(dict.fromkeys(s[:200] for m in self.store.messages_from(prospect) if (s := guard.about_start(m))))
        check = f"CHECK THE START WEEK: your side wrote \"{s[:200]}\"; the order is held until that is clear" if (s := self.week_note(prospect)) else ""
        if self.direct and (s := pages.week_words(self.store.messages_from(prospect))) and s[:200] not in said[-2:]:
            said.append(s[:200])        # the owner can compare the week in the order with their own words (D115)
        return "; ".join(filter(None, [check, "they wrote about the start: " + "; ".join(f'"{s}"' for s in said[-2:]) if said else ""])) or None

    def _hold_order(self, prospect: str, product: str | None, day: str, now: datetime) -> str:
        """The order waits for the day that was promised, and is then written again from the facts of that day (D110). The event is stored, so
        a restart does not lose it, and its fixed id brings it back once. The team keeps no place while it waits."""
        self.store.set_next_step(prospect, f"pilot held until {day}", _iso(now))
        self.store.add_event(f"task:pilot:pilot:{prospect}:from:{day}", "task", f"{day}T00:00:00+00:00",
                             {"task": "pilot", "agent": "pilot", "prospect": prospect, "product": product}, _iso(now))
        self.mem.write("work", "owner", "owner_notice", f"order_held:{prospect}", f"The pilot order for {self.store.prospect(prospect)['company']} is held: "
                       f"nothing starts for them before {day}. It comes back to you that day.", source="executor", source_kind="system", at=_iso(now))
        return f"held until {day}, as promised; it comes back to the owner that day"

    def _two_voices(self, prospect: str, who: str, other: tuple[str, str], at: str) -> None:
        """Two people at one company do not want the same (D111): the owner is told, and what we start goes to the one who wants to go on."""
        p = self.store.prospect(prospect)
        if (p["contact"] or "").lower() == who:
            self.store.db.execute("UPDATE pipeline SET contact=?, updated_at=? WHERE prospect=?", (other[0], at, prospect))
        self.mem.write("work", "owner", "owner_notice", f"two_voices:{prospect}", f"{p['company']}: {voices.split(self.store, self.mem, prospect)}. Nobody writes to {who} any more. "
                       f"The deal stays open with {other[0]}, and nothing goes out before you have said yes.", source="executor", source_kind="system", at=at)

    def _also_wrote(self, prospect: str, what: str, also: list[tuple[str, str]], at: str) -> None:
        """A colleague of the one who said no has written too, and code does not read a clear wish in it: the owner judges the words (D111)."""
        self.mem.write("work", "owner", "owner_notice", f"also_wrote:{prospect}", f"{self.store.prospect(prospect)['company']}: {what}. A colleague wrote as well: "
                       + "; ".join(f'{a}: "{t}"' for a, t in also[-3:]) + ". If they still want to go on, write to them yourself.", source="executor", source_kind="system", at=at)

    def _start_after_all(self, p: Any, event_id: str, now: datetime) -> None:
        """They wrote that it may start at once: a held order comes back now, and not a second time on its day (D110)."""
        held = self.store.db.execute("SELECT id, data FROM events WHERE state='new' AND substr(id,1,?)=?", (len(x := f"task:pilot:pilot:{p['prospect']}:from:"), x)).fetchall()
        if held and not self.policy.held_until(p["prospect"], now):
            for ev in held:
                self.store.event_done(ev["id"])
            self.store.add_event(f"task:pilot:pilot:{p['prospect']}:sooner:{event_id}", "task", _iso(now), json.loads(held[0]["data"]), _iso(now))

    def _invented_call(self, prospect: str | None, call: ToolCall) -> str | None:
        """Thanks for a call that nobody told us took place (D108). Only where calls are reported to us: in our own sales month they are not."""
        if not self.calls_reported or not prospect or call.tool not in SENDS or not isinstance(call.args, dict):
            return None
        said = guard.call_took_place(str(call.args.get("text", "")))
        if not said or any(e.key == "call_held" for e in self.mem.current("prospect", prospect)):
            return None
        return f"it says \"{said}\", but nobody has told us that a call with them took place"

    def _lead_misses(self, calls: list[ToolCall], now: datetime) -> list[str]:
        """The order of the teams, and counts in a report: both can be checked against the record (D98)."""
        bad = []
        given = {c.args.get("prospect") for c in calls if c.tool == "assign_task" and isinstance(c.args, dict) and c.args.get("task") == "first_message"}
        if given:
            waiting = {p["prospect"]: fit.rank(self.store, p["prospect"]) for p in self.store.pipeline() if p["stage"] == "researched"
                       and "first message" not in (p["next_step"] or "")}
            low = min((waiting[g] for g in given if g in waiting), default=0)
            if better := sorted((w for w, r in waiting.items() if w not in given and r > low), key=lambda w: -waiting[w]):
                bad.append("assign_task: better fits are still waiting, write to them first: " + ", ".join(f"{w} ({waiting[w]})" for w in better[:6]))
        for c in calls:
            if c.tool == "write_owner_report" and isinstance(c.args, dict):
                bad += [f"write_owner_report: \"{x[:100]}\" does not match what code counted: explain, do not count"
                        for x in self._explained(str(c.args.get("text", "")), now)[1]]
        return bad

    def _they_said(self, prospect: str, change: str) -> bool:
        """A change is theirs when at least half of its longer words are in what they wrote. Nothing that gives orders passes."""
        said = set(re.findall(r"[a-z]{4,}", " ".join(self.store.messages_from(prospect)).lower()))
        words = set(re.findall(r"[a-z]{4,}", change.lower()))
        return bool(words) and len(words & said) * 2 >= len(words) and not guard.trick(change)

    def _order_text(self, prospect: str, product: str | None) -> str:
        """What the order asks for, written by code: the terms from the live offer, and the changes they named (D98)."""
        terms = order_terms(self.reg.products[product].data) if product in self.reg.products else "Pilot, on the agreed terms."
        if self.direct and (week := self.start_week(prospect)):
            terms += f"\nProduct: {self.reg.products[product].data['name'] if product in self.reg.products else product}. Start: {week}."
        facts = {e.key: e.value for e in self.mem.current("prospect", prospect)}
        if facts.get("pilot_changes"):
            return f"{terms}\nThe changes they want, as they named them:\n{facts['pilot_changes']}"
        backlog = next((v for k, v in facts.items() if "backlog" in k.lower() and not guard.trick(v)), None)
        if product in self.reg.products and "change" not in self.reg.products[product].data["offer"]["unit"]:
            return terms        # only our own product is delivered in changes (D109)
        return f"{terms}\n" + (f"They have not picked the changes yet. Their backlog, as they described it: {backlog[:300]}" if backlog else
                              "They have not named the changes yet: agree on them before the work starts.")

    def _not_plain(self, calls: list[ToolCall], agent: str, event_type: str, data: dict[str, Any], product: str | None) -> list[str]:
        """Sentences the owner would have to read first: the model may put them right itself (D96)."""
        if event_type != "reply_received" or self._is_trick(data):
            return []
        return [f"{c.tool}: {why}: say only what the offer and its limits say, or that you do not know" for c in calls
                if c.tool in SENDS and isinstance(c.args, dict)
                and (why := self.policy.not_plain(Action(tool=c.tool, agent=agent, prospect=data.get("prospect"), product=product,
                                                         to=c.args.get("to") or data.get("from"), text=str(c.args.get("text", "")))))]

    def _call_taken(self, p: Any, now: datetime) -> bool:
        if self.store.db.execute("SELECT 1 FROM events WHERE id=?", (f"task:prospect:pilot_offer:{p['prospect']}",)).fetchone():
            return True  # the lead offers a pilot only after the call
        m = re.search(r"call at (\S+)", p["next_step"] or "")
        return bool(m and m.group(1) != "?" and datetime.fromisoformat(m.group(1)) < now)

    def _must_act(self, event_type: str, data: dict[str, Any]) -> str | None:
        """What to tell a model that only took notes, or wrote its message as plain text, when someone is waiting (D82).
        Only for a clear case: they asked a question, or a first message is due. None when doing nothing may be right."""
        if event_type == "reply_received" and "?" in data.get("text", "") and not self._is_trick(data):
            return "they asked a question and no call answers it: put the answer in a send_reply call, or use handoff_to_owner"
        if event_type == "task" and data.get("task") == "first_message":
            return "a first message is due and no call sends it: put it in a send_first_message call"
        if event_type == "task" and data.get("task") == "pilot" and (p := self.store.prospect(data.get("prospect") or "")) and p["stage"] == "pilot_proposed":
            # D106: "I need the run_id" and no call: a pilot they had agreed to was lost, and nobody was told.
            if self._took_back(p["prospect"]):
                return None         # ordering nothing is right; code tells the owner (step)
            return "they agreed to the pilot and no call orders it: send a submit_order call; code fills in the ids and the terms, and checks the limits"
        return None

    def _took_back(self, prospect: str) -> str | None:
        """Their words, since the last time they agreed to a pilot, that call it off (D106)."""
        yes = self.store.db.execute("SELECT MAX(created_at) FROM approvals WHERE json_extract(proposal,'$.tool')='propose_pilot' AND "
                                    "json_extract(proposal,'$.prospect')=?", (prospect,)).fetchone()[0]
        return next((w[:200] for m in self.store.messages_from(prospect, yes or "") if (w := guard.calls_off(m))), None)

    def _stopped(self, step_id: str, now: datetime, trace: dict[str, Any], why: str, prospect: str | None) -> dict[str, Any]:
        """A step that cannot run is never silent (D82): the team goes to the owner, with the reason."""
        p = self.store.prospect(prospect) if prospect else None
        if p is not None and p["stage"] not in CLOSED:
            self._to_owner(prospect, _iso(now), f"a step could not run: {why}"[:300])
            trace["actions"].append({"tool": "handoff_to_owner", "tier": "act_and_tell", "reasons": ["by code"], "args": {},
                                     "outcome": "handed to the owner", "told_owner": True})
        return self._finish(step_id, now, trace, "stopped", why)

    def _to_owner(self, prospect: str, at: str, reason: str) -> None:
        """A hand-off made by code. A team with a call booked, or a pilot agreed or ordered, keeps its stage, so that goes on
        and only the open question goes to the owner (D82)."""
        if self.store.prospect(prospect)["stage"] in ("call_booked", "pilot_proposed", "pilot_approved", "pilot_ordered"):
            self.mem.write("work", "owner", "owner_notice", f"needs_you:{prospect}:{at}", f"{prospect}: {reason}",
                           source="executor", source_kind="system", at=at)
        else:
            self.store.set_stage(prospect, "handed_to_owner", at, reason=reason)

    def _progress(self) -> str:
        """Calls and pilots counted from the outbox and the order column, so a report never counts for itself (D82)."""
        calls = {team for team, _ in self.store.booked_calls()}
        pilots = [r["prospect"] for r in self.store.pipeline() if r["order_state"]]
        return f"Counted by code so far: {len(calls)} team(s) with a call booked, {len(pilots)} pilot(s) ordered. Use these numbers."

    def _standing(self, now: datetime) -> tuple[str, str, dict[str, set[int]]]:
        """The numbers of a report (D98): the goal's measures against their targets, where the teams are, and whether the goal is at
        risk. At risk: below an even pace, or not reached with a week or less to go. Also the verdict, and which counts are true for calls and pilots."""
        goal = next(iter(self.reg.owners.values())).data["goal"]
        day, days = max(1, (now.date() - self.start.date()).days + 1), goal["horizon_days"]
        booked = {team for team, _ in self.store.booked_calls()}
        counts = {"call": len(fit.qualified(self.store, booked)),
                  "pilot": sum(1 for p in self.store.pipeline() if p["order_state"] and p["order_state"] not in FAILED)}
        lines, risk, reached, seen = [f"Day {day} of {days}, counted by code."], [], True, {"call": {counts["call"], len(booked)}, "pilot": {counts["pilot"]}, "call aims": set(), "pilot aims": set(),
                                                                                                      "signed": set()}
        agreed = sum(1 for p in self.store.pipeline() if p["stage"] in ("pilot_proposed", "pilot_approved") and not p["order_state"])
        seen["signed"] = {counts["pilot"], agreed, counts["pilot"] + agreed}
        for m in goal["measures"]:
            about = f"{m.get('id', '')} {m['description']}".lower()
            word = re.search(r"(call|meeting|demo)|pilot|order|deal|paid", about)   # the first of these words says what it counts
            kind = None if word is None else "call" if word.group(1) else "pilot"
            if kind is None:
                lines.append(f"{m['description']}: target {m['target']}; not counted by code.")
                reached = False
                continue
            n = counts[kind]
            lines.append(f"{m['description']}: {n} of {m['target']}.")
            seen[f"{kind} aims"] |= {m["target"], max(0, m["target"] - n)}      # right only when it is called the target, or what is still missing
            if n < m["target"]:
                reached = False
                if n < int(m["target"] * day / days) or days - day <= 7:
                    risk.append(m["description"])
        stages: dict[str, int] = {}
        for p in self.store.pipeline():
            stages[p["stage"]] = stages.get(p["stage"], 0) + 1
        lines.append("Teams: " + (", ".join(f"{s.replace('_', ' ')} {n}" for s, n in sorted(stages.items())) or "none") + ".")
        verdict = "risk" if risk else "reached" if reached and goal["measures"] else "pace"
        lines.append({"risk": f"GOAL AT RISK: {'; '.join(risk)}.", "reached": "The goal is reached.", "pace": "The goal is on pace."}[verdict])
        return "\n".join(lines), verdict, seen

    def _explained(self, text: str, now: datetime) -> tuple[str, list[str]]:
        """The lead's explanation without the sentences that count for themselves or contradict the verdict, and those sentences."""
        _, verdict, seen = self._standing(now)
        keep, wrong = [], []
        for s in re.split(r"(?<=[.!?])\s+|\n+", text.strip()):
            against = {"risk": r"\bon (?:track|pace|course)\b|\bahead of\b|goal (?:is |was )?(?:met|reached)", "reached": r"\bat risk\b|\bbehind\b",
                       "pace": r"goal (?:is |was )?(?:at risk|met|reached|missed)"}[verdict]
            (wrong if _false_count(s, seen) or re.search(against, s, re.I) else keep).append(s)
        return " ".join(x for x in keep if x), wrong

    def _compact_if_needed(self, agent: Any, prospect: str, step_id: str, now: datetime, trace: dict[str, Any]) -> None:
        """Compaction by recipe (D60): a memory source with `compact_at_tokens` that has grown past it has its older
        notes folded into the thread summary before the context is built. Commitments are separate entries and stay."""
        for src in agent.data["context_recipe"]["sources"]:
            limit = src.get("compact_at_tokens")
            if not limit or src["from"] != "memory:prospect(one)":
                continue
            current = [e for e in self.mem.current("prospect", prospect) if e.kind != "summary"]
            before = tokens("\n".join(e.line() for e in current))
            if before <= limit:
                continue
            done = self.mem.compact_notes(prospect, keep_latest=2, source=step_id, at=_iso(now))
            if done:
                summary, n = done
                after = tokens("\n".join(e.line() for e in self.mem.current("prospect", prospect) if e.kind != "summary"))
                trace["compacted"] = {"slot": src["slot"], "notes_folded": n, "summary_entry": summary.id,
                                      "tokens_before": before, "tokens_after": after,
                                      "open_commitments_kept": len(self.mem.open_commitments(prospect))}

    def _tell_pilot_waits(self, prospect: str, product: str | None, now: datetime) -> None:
        """R14: a second signed team waits for the open pilot, and is told so (D62). The note is the prospect agent's
        work, once per team (a fixed task id), and it goes through the policy like any reply."""
        self.store.set_next_step(prospect, "pilot waiting for capacity (R14)", _iso(now))
        self.store.add_event(f"task:prospect:pilot_waiting:{prospect}", "task", _iso(now),
                             {"task": "pilot_waiting", "agent": "prospect", "prospect": prospect, "product": product},
                             _iso(now))

    def _wake_reason(self, check: str, event_type: str, data: dict[str, Any], event_id: str, now: datetime) -> str | None:
        """pipeline_has_work (D61): the heartbeat checks the pipeline in code and wakes the lead only when something
        there needs it. Returns why, or None. It reads only the pipeline and work memory, never prospect text."""
        if check != "pipeline_has_work":
            return "unknown check: run the model"
        if event_id.startswith("hb:weekly") or "weekly" in str(data.get("kind", "")):
            return "the weekly report is due"
        if not self.mem.current("work", "business", "plan"):
            return "there is no plan yet"
        rows = self.store.pipeline()
        given = {r["id"] for r in self.store.db.execute("SELECT id FROM events WHERE type='task'")}
        waiting = [r["prospect"] for r in sorted(rows, key=lambda r: -fit.rank(self.store, r["prospect"])) if r["stage"] == "researched"
                   and f"task:prospect:first_message:{r['prospect']}" not in given and "first message" not in (r["next_step"] or "")]
        # An owner's decision on one message says nothing new about these: the next heartbeat sees to them (D79).
        if waiting and event_type != "owner_decision":
            return f"{len(waiting)} researched prospect(s) wait for a first message, best fit first: " + \
                ", ".join(f"{w} ({fit.rank(self.store, w)} of 5)" for w in waiting[:12])
        today = now.date().isoformat()
        held = [r["prospect"] for r in rows if (r["next_step"] or "").startswith("pilot held until ") and r["next_step"][-10:] > today]
        aside = f" (the pilot of {', '.join(held)} is held for a later day and keeps no place)" if held else ""
        open_pilot = any(r["stage"] in ("pilot_proposed", "pilot_approved") and r["prospect"] not in held
                         or (r["stage"] == "pilot_ordered" and r["order_state"] not in FINISHED) for r in rows)
        if not open_pilot:
            for r in rows:
                m = re.search(r"call at (\S+)", r["next_step"] or "")
                if f"task:prospect:pilot_offer:{r['prospect']}" in given:
                    continue  # offered already; a call booked again does not offer it twice (D81)
                if r["stage"] == "call_booked" and m and m.group(1) != "?" and datetime.fromisoformat(m.group(1)) < now:
                    if self.calls_reported and not any(e.key == "call_held" for e in self.mem.current("prospect", r["prospect"])):
                        return f"the time of the call with {r['prospect']} has passed and no pilot is open: offer the pilot, ask nobody whether the call took place, and do not write as if it had{aside}"
                    return f"the call with {r['prospect']} has taken place and no pilot is open{aside}"
        return None

    @staticmethod
    def _trigger_line(event_type: str, data: dict[str, Any]) -> str:
        """Why this step runs, in one line: the event type, its due/task name, and who wrote (an address, not text)."""
        t = event_type
        if data.get("due"):
            t += f":{data['due']}" + (f" number {data['number']} of 2" if data.get("number") else "")
        if data.get("task"):
            t += f":{data['task']}"
        if data.get("from"):
            t += f" from {data['from']}"
        if data.get("not_sent"):
            t += f"; your last answer was not sent, write another ({data['not_sent'][:200]})"
        return t

    def _person(self, prospect: str | None) -> dict[str, Any]:
        if not prospect:
            return {}
        p = self.store.prospect(prospect)
        if p is None:
            return {}
        return {"company_name": guard.clean_name(p["company"]), "person_name": self._named(prospect, p["contact"]), "person_role": "",
                "voice": next(iter(self.reg.owners.values())).data["voice"]}

    def _named(self, prospect: str, address: str | None) -> str | None:
        """The name research found in the profile, beside the address: from the address alone a customer became "Hello lea" (D103)."""
        found = next((e.value for e in self.mem.current("prospect", prospect) if e.key == "contact" and e.kind == "fact"), "")
        m = re.match(r"([^,<>]+), [^<>]*<([^<>]+)>", found)
        return f"{m.group(1).strip()} <{address}>" if m and address and m.group(2).lower() == address.lower() else address

    def _finish(self, step_id: str, now: datetime, trace: dict[str, Any], state: str, why: str | None) -> dict[str, Any]:
        trace["outcome"] = state if why is None else f"{state}: {why}"
        self.store.add_trace(step_id, _iso(now), trace)
        self.store.step_end(step_id, _iso(now), state)
        return trace

    # ---- one action --------------------------------------------------------------------------------------------
    def _act(self, agent_id: str, call: ToolCall, n: int, step_id: str, event_id: str, event_type: str,
             data: dict[str, Any], product: str | None, prospect: str | None, refs: list[str], now: datetime, hold: str | None = None) -> dict[str, Any]:
        a = call.args
        if call.tool == "send_followup" and event_type != "due":
            # "One last note" the day after they wrote back (D81): a follow-up is only for silence.
            return {"tool": call.tool, "args": a, "tier": "never", "reasons": ["a follow-up is only for a team that is silent"],
                    "rules": [], "deferred": False, "outcome": "refused", "blocked": ["a follow-up is only for a team that is silent"]}
        bad = toolbox.problems(self.reg.tools, call.tool, a) if call.tool in self.reg.tools or not isinstance(a, dict) else []
        if bad:
            return {"tool": call.tool, "args": a, "tier": "never", "reasons": bad, "rules": [], "deferred": False,
                    "outcome": "refused"}
        if call.tool in self.reg.tools:
            a = toolbox.known(self.reg.tools, call.tool, a)
            if a.get("product") and a["product"] not in self.reg.products:
                a = {k: v for k, v in a.items() if k != "product"}  # a name, not an id: the team's own product stands (D82)
            if call.tool == "submit_order" and prospect and self.store.prospect(prospect) and "S5" not in self.before:
                # Facts the code knows are not left to the model (D82): one fixed order id per team, and the contract's fields.
                a = {**a, "order_id": f"pilot-{prospect}", "client_name": self.store.prospect(prospect)["company"],
                     "kind": a.get("kind") or "new_product", "run_id": f"pilot-{prospect}", "virtual_now": _iso(now),
                     "request_text": self._order_text(prospect, product)}
            if call.tool == "propose_pilot" and prospect and a.get("changes"):
                a = {**a, "changes": [c for c in a["changes"] if self._they_said(prospect, c)]}
            if call.tool in SENDS and product in self.reg.products:
                a = self._without_ids(a, product)
            if call.tool == "quote_price" and data.get("task") == "pilot_offer" and prospect:
                a = {**a, "text": self._tell_first(a["text"], product, prospect)}
        p = self.store.prospect(prospect) if prospect else None
        # Who this is about, when the model names nobody: the person who wrote, else the team's main contact.
        default_to = data.get("from") if event_type == "reply_received" else (p["contact"] if p else None)
        action = Action(
            tool=call.tool, agent=agent_id, product=product, prospect=prospect,
            to=a.get("to") or default_to, to_timezone=(p["timezone"] if p else "UTC"),
            text=a.get("text", ""),
            # A limit's id is not a capability claim: stating what the product cannot do needs no evidence (D78).
            claims=[c for c in a.get("claims", []) if c not in self._limit_ids(product)], template=a.get("template"),
            # Anything written to a prospect right after reading their message waits, whichever send tool is used (D70).
            source_is_prospect_text=(event_type == "reply_received" and call.tool in SENSITIVE | SENDS | {"ask_owner_people"}
                                     and not (self.direct and call.tool == "propose_pilot")),     # there the order itself is asked, once (D114)
            suspicious=(event_type == "reply_received" and self._is_trick(data)),
            extra={k: v for k, v in a.items() if k not in ("to", "text", "claims", "template")},
            writer=data.get("from") if event_type == "reply_received" else None, hold=hold,
        )
        decision = self.policy.decide(action, now)
        record: dict[str, Any] = {"tool": call.tool, "args": a, "tier": decision.tier, "reasons": decision.reasons,
                                  "rules": decision.rules, "deferred": decision.deferred}

        key = self._key_for(action, event_id, n)
        if call.tool in SENDS and any(m["direction"] == "out" and m["body"] == action.text and m["outbox_key"] != key
                                      for m in self.store.messages_with(action.to or "")):
            record["outcome"] = "not sent: they already have this exact message"  # a second "Booked: ..." (D83)
            return record
        if call.tool == "submit_order" and decision.tier == "never" and prospect \
                and any("capacity" in r for r in decision.reasons):
            # R14: the order waits for capacity; the executor offers it again when an open order finishes (D53).
            self._tell_pilot_waits(prospect, product, now)
        if call.tool == "submit_order" and decision.tier == "never" and self.policy.order_check and (why := self.policy.order_check(prospect)):
            self._other_week(prospect, why, now)
        if decision.tier == "never":
            if decision.deferred and call.tool == "submit_order" and (day := self.policy.held_until(prospect or "", now)):
                record["outcome"] = self._hold_order(prospect, product, day, now)
            elif decision.deferred:
                # Only timing stops it: the exact same action is retried an hour later under the same outbox key,
                # without calling the model again (D44). The step's other actions (notes) already happened once.
                due = self._next_allowed(action, now)
                self.store.add_event(f"{step_id}:{n}:retry", "action_retry", _iso(due),
                                     {"action": asdict(action), "key": key, "source": event_id,
                                      "source_kind": "prospect_text" if event_type == "reply_received" else "agent",
                                      "refs": refs, "made_at": _iso(now),
                                      "stage": p["stage"] if p else None,
                                      "order_state": p["order_state"] if p else None}, _iso(now))
                record["outcome"] = f"deferred to {due.isoformat()}"
            else:
                record["outcome"] = "refused"
                record["blocked"] = decision.blocked
            return record

        if decision.tier == "wait_for_approval" and decision.approved_by is None:
            ap_id = f"ap:{step_id}:{n}"
            created = self._ask_owner(ap_id, action, refs + decision.refs, decision.reasons, now)
            record["outcome"] = f"waiting for the owner ({ap_id})" if created else f"already waiting ({ap_id})"
            record["approval"] = ap_id
            return record

        record["outcome"] = self._carry_out(action, decision, key, now, source=event_id,
                                            source_kind="prospect_text" if event_type == "reply_received" else "agent")
        if decision.tier == "act_and_tell":
            record["told_owner"] = True
        return record

    def _carry_out(self, action: Action, decision: Decision, key: str, now: datetime, *, source: str,
                   source_kind: str) -> str:
        at = _iso(now)
        t, a, pr = action.tool, action.extra, action.prospect
        kind = OUTBOX_KIND.get(t)
        if kind:
            # tool and prospect ride in the payload so that recovery after a crash can apply the same effects (D46).
            # The executor's own fields are set last, so no tool argument can replace them (D53).
            payload = {**{k: v for k, v in a.items() if k not in RESERVED}, "to": action.to, "text": action.text, "claims": action.claims, "refs": decision.refs,
                       "tool": t, "prospect": pr, "template": action.template}
            out = self.outbox.run(kind, key, action.to or pr or "-", payload, at,
                                  lambda: self._still_allowed(action, now))
            if out.status in ("done", "already_done"):
                # Idempotent: applied once per key, whoever gets here first (this step, a re-run, or recovery).
                refusal = self._apply_effects(key, out.result or {}, at)
                if refusal:
                    return refusal
            self._blocked(out, payload, now)
            return f"{out.status}: {out.note}" if out.note else out.status

        if t == "record_opt_out":
            return self._record_opt_out(action.to, pr, at, source)
        if t in ("record_decline", "handoff_to_owner", "propose_pilot", "write_prospect_record") and pr \
                and self.store.prospect(pr) and self.store.prospect(pr)["stage"] == "opted_out":
            return f"not done: {pr} opted out, and only the owner can change that"
        if t in ("remember", "write_prospect_record"):
            facts = a.get("facts", {})
            if t == "write_prospect_record":
                source_kind = "prospect_text"  # read from a public profile: written outside the business too (D71)
                chosen = a.get("product") or action.product
                if chosen in self.reg.products:
                    facts = fit.settle(facts, self._profile(pr), self.reg.products[chosen].data, fit.dealbreakers(self.reg))
            else:
                facts = self._new_signs(pr, action.product, facts)
            for key_, value in facts.items():
                self.mem.write("prospect", pr, "fact" if key_.startswith("fit_") else a.get("kind", "fact"), key_, str(value), source=source,
                               source_kind=source_kind, at=at)
            if a.get("kind") == "flag" and "instruction_refused" in facts:
                # R11: a message that tries to give orders is reported to the owner (D68). The notice names the team
                # and the message, never the text, so the instruction is not copied into another place.
                self.mem.write("work", "owner", "owner_notice", f"instruction_refused:{source}",
                               f"A message from {pr} gave instructions to the agents; none was followed ({source}).",
                               source=source, source_kind="system", at=at)
            if t == "write_prospect_record" and pr and self.store.prospect(pr):
                if a.get("product"):
                    self.store.set_product(pr, a["product"], at)
                if not self.mail_first or self.store.prospect(pr)["stage"] == "new":       # somebody who wrote meanwhile stays "replied"
                    self.store.set_stage(pr, "researched", at)
                if stop := fit.broken(self.store, pr):
                    # Their own profile says it: nothing is sent, and the owner decides (D98).
                    self._stop_selling(pr, a.get("product"), stop[0], fit.dealbreakers(self.reg)[stop[0]], stop[1], "their public profile", now)
                    self.store.set_stage(pr, "handed_to_owner", at, reason=f"a dealbreaker ({stop[0]}): {stop[1]}"[:300])
            return f"remembered {sorted(facts)}"
        if t in ("record_commitment", "record_decline", "handoff_to_owner", "propose_pilot", "forget_on_request") and \
                not (pr and self.store.prospect(pr)):
            return f"not done: {t} needs a prospect in the pipeline"
        if t == "forget_on_request":
            # Wipe every value held about this team in every scope (D22); the opt-out list and the audit records
            # (messages, outbox, traces) are kept, and the pipeline keeps only the stage (D60).
            n = self.mem.forget(pr, at=at, reason=f"asked by {action.to} ({source})")
            self.store.forget_reason(pr, at)
            return f"forgotten: {n} entries wiped"
        if t == "record_commitment":
            e = self.mem.commit(pr, a["key"], a["promise"], by=a.get("by", "us"), source=source, at=at, not_before=a.get("not_before"))
            return f"commitment {e.id} open"
        if t == "record_decline":
            who = (action.writer or "").lower()
            if who and source_kind != "owner":      # the owner's own yes to a no closes the team as before
                said = next((m for m in reversed(self.store.messages_with(who)) if m["direction"] == "in"), None)
                self.mem.write("prospect", pr, "decision", voices.NO + who, " ".join((said["body"] if said else a.get("reason") or "no").split())[:300],
                               source=source, source_kind="prospect_text", at=at)
                if other := voices.wants(self.store, self.mem, pr):
                    self._two_voices(pr, who, other, at)
                    return f"their no is kept for {who} only: {other[0]} wants to go on, and the owner decides"
                if also := voices.others(self.store, self.mem, pr, who):
                    self._also_wrote(pr, f"{who} said no, so the deal is closed", also, at)
            self.store.set_stage(pr, "declined", at, reason=a.get("reason") or "the prospect declined")
            self.mem.write("prospect", pr, "decision", "declined", a.get("reason") or "declined", source=source,
                           source_kind=source_kind, at=at)
            return "decline recorded"
        if t == "handoff_to_owner":
            why = a.get("reason") or "no reason given"
            if action.suspicious:
                # A trick must not end the conversation with the real buyer (D83): the owner is told, the stage stays.
                self.mem.write("work", "owner", "owner_notice", f"trick:{source}",
                               f"{pr}: a message that looks like a trick ({source}) asked for something only you decide. "
                               "Nothing was agreed, and the conversation goes on.", source=source, source_kind="system", at=at)
                return "the owner is told; the conversation stays open"
            cur = self.store.prospect(pr)
            if cur["stage"] == "handed_to_owner" and cur["reason"] and why not in cur["reason"]:
                why = f"{cur['reason']}; then: {why}"  # a second hand-off adds its reason, it does not replace the first
            self.store.set_stage(pr, "handed_to_owner", at, reason=why)
            return "handed to the owner"
        if t == "propose_pilot":
            if a.get("changes"):
                self.mem.write("prospect", pr, "fact", "pilot_changes", "\n".join(f"- {c}" for c in a["changes"]), source=source,
                               source_kind="prospect_text", at=at)
            self.store.set_stage(pr, "pilot_proposed", at, next_step="pilot agent prepares the order")
            task = {"task": "pilot", "agent": "pilot", "prospect": pr, "product": action.product}
            before = self.store.event(f"task:pilot:pilot:{pr}")
            none_written = self.direct and before is not None and before["state"] == "done" and self._last_order(pr) is None      # it lacked a start week (D114)
            if not self.store.add_event(f"task:pilot:pilot:{pr}", "task", at, task, at) and (none_written or self._order_ended(pr)):
                self.store.add_event(f"task:pilot:pilot:{pr}:again:{source}", "task", at, task, at)   # they said yes once more (D99)
            return "pilot proposed; pilot agent tasked"
        if t == "request_owner_decision":
            # A question, not an action: it waits like an approval, and the answer becomes a business rule (D74).
            ap_id = f"ask:{a['topic'].strip().lower()}"  # one question per topic, however often it comes up
            new = self._ask_owner(ap_id, action, [], [f"{action.agent} asks: {a['question']}"], now)
            return f"asked the owner ({ap_id})" if new else f"already asked ({ap_id})"
        if t == "assign_task":
            who = self.reg.runnable_agents().get(a["agent"])
            if who is None or f"task:{a['task']}" not in who.data["triggers"]:
                return f"not done: {a['agent']} has no task '{a['task']}'"
            if self.store.prospect(a["prospect"]) is None:
                return f"not done: no prospect '{a['prospect']}'"
            if fit.broken(self.store, a["prospect"]):
                return f"not done: {a['prospect']} has a dealbreaker, and only the owner can overrule it"
            # A fixed id per (agent, task, prospect): the same task assigned on two heartbeats runs once.
            new = self.store.add_event(f"task:{a.get('agent')}:{a.get('task', '')}:{a.get('prospect')}", "task", _iso(self.task_at(a["task"], now)),
                                       {"task": a.get("task", ""), "agent": a.get("agent"), "prospect": a.get("prospect"),
                                        "product": a.get("product"), **({"why": a["why"]} if a.get("why") else {})}, at)
            if not new:
                return "not done: already assigned"  # and the team's next step is left alone (D79)
            self.store.set_next_step(a["prospect"], f"{a['task'].replace('_', ' ')} assigned to {a['agent']}", at)
            return f"task for {a.get('agent')}"
        if t in ("update_plan", "write_forecast", "write_owner_report"):
            k = {"update_plan": "plan", "write_forecast": "forecast", "write_owner_report": "owner_report"}[t]
            key_, text = a.get("key", k), action.text or json.dumps(a)
            week = max(1, (now.date() - self.start.date()).days + 1) // 7 or 1
            if k == "owner_report":     # the numbers are code's, the explanation is the lead's (D98)
                numbers, why = self._standing(now)[0], self._explained(text, now)[0]
                key_, text = (f"week-{week}" if ":weekly:" in source else key_), numbers + (f"\nThe lead explains: {why}" if why else "")
            elif k == "forecast" and key_.startswith("score-"):
                key_, text = f"score-week-{week}", f"{text} [{self._progress()}]"
            self.mem.write("work", "business", k, key_, text, source=source, source_kind="agent", at=at)
            return f"{k} written"
        return "no handler"

    def _new_signs(self, prospect: str | None, product: str | None, facts: dict[str, Any]) -> dict[str, Any]:
        """Signs the prospect agent noted from what they wrote: checked against their own messages, added to those on record, and the score
        added up again (D98). Nobody but code writes the score or a dealbreaker."""
        out = {k: v for k, v in facts.items() if not re.match(r"dealbreaker:|fit_", k)}
        if out == facts or not prospect or product not in self.reg.products:
            return out
        known, held = fit.signs(self.reg.products[product].data), fit.record(self.store, prospect)
        said, total = "\n".join(self.store.messages_from(prospect)), {}
        for key, side in (("fit_for", "f"), ("fit_against", "p")):
            total[key] = {**{k: v for k, v in fit.quoted(held.get(key)) if k in known}, **fit.check(facts.get(key), side, said, known)[0]}
            if fit.shown(total[key]) != held.get(key, "none"):
                out[key] = fit.shown(total[key])
        if any(k in out for k in total) and not fit.broken(self.store, prospect):
            out["fit_score"] = str(fit.score(total["fit_for"], total["fit_against"]))
        return out

    def _apply_effects(self, key: str, result: dict[str, Any], at: str) -> str | None:
        """What follows once a service has done an action: the message log and the pipeline stage.

        Applied exactly once per key (D46, D53): the effects and the outbox row's `effects_at` mark are written in one
        transaction, so a crash leaves either both or neither, and whoever comes next (the step, a re-run, recovery)
        applies them only if the mark is missing. Returns a refusal text when the service said no (slot not free,
        order refused), in which case the stage does not move."""
        row = self.store.outbox_get(key)
        if row is None or row["effects_at"] is not None:
            return None
        payload = json.loads(row["payload"])
        if not payload.get("tool"):  # a row written before payloads carried the tool: nothing to apply
            self.store.outbox_effects_done(key, at)
            return None
        with self.store.tx("effects"):
            refusal = self._effects(key, payload, result, at)
            self.store.outbox_effects_done(key, at)
        return refusal

    def _effects(self, key: str, payload: dict[str, Any], result: dict[str, Any], at: str) -> str | None:
        t, pr, a = payload.get("tool"), payload.get("prospect"), payload
        if pr and self.store.prospect(pr) is None:
            pr = None  # a prospect the pipeline does not know: log the message, move no stage
        if OUTBOX_KIND.get(t) == "send_message":
            self.store.record_message("out", payload.get("to") or "", at, payload.get("text", ""), prospect_id=pr,
                                      outbox_key=key, refs=payload.get("refs"))
            if pr and self.store.prospect(pr) and self.store.prospect(pr)["stage"] in ("new", "researched"):
                self.store.set_stage(pr, "contacted", at)
        if t == "ask_owner_people":
            # An open question to the owner's people is business state: no other team's step asks it again (D50).
            self.mem.write("business", "business", "owner_question", payload.get("to") or "-",
                           f"asked {payload.get('to')}, waiting for the answer", source=key, source_kind="agent", at=at)
        if t == "book_call" and pr:
            if not result.get("booked", True):
                # They said yes to this time and wait for a word (D95): their message is answered once more with other
                # times to offer; when that was already the second answer, the owner has it.
                why = f"the call was NOT booked: {result.get('reason', 'the calendar refused')}. Say sorry and offer one other time from the list"
                if self.store.prospect(pr)["stage"] == "handed_to_owner":     # no agent writes to them now, so the owner must hear of it (D106)
                    self.mem.write("work", "owner", "owner_notice", f"not_booked:{key}", f"The call with {pr} at {a.get('slot', '?')} was NOT booked: "
                                   f"{result.get('reason', 'the calendar refused')}. They said yes to that time and wait for another one.",
                                   source="executor", source_kind="system", at=at)
                elif ":event:redraft:" in key:
                    self._to_owner(pr, at, f"two times for a call could not be booked; {why}"[:300])
                else:
                    self._write_again(Action(tool="send_reply", agent="prospect", prospect=pr, source_is_prospect_text=True), why,
                                      datetime.fromisoformat(at))
                return f"not booked: {result.get('reason', 'calendar refused')}"
            # Forward only: a call booked after a pilot was proposed or ordered, or after the team closed, does not
            # move the prospect back (D48).
            if self.store.prospect(pr)["stage"] not in ("pilot_proposed", "pilot_approved", "pilot_ordered") + CLOSED:
                self.store.set_stage(pr, "call_booked", at, next_step=f"call at {result.get('slot') or a.get('slot', '?')}")
        if t == "submit_order" and pr:
            if not result.get("accepted", True):
                why = f"order refused: {result.get('message', 'refused')}"
                if self.store.prospect(pr)["stage"] not in CLOSED:  # approved but not placed: never silent (D82)
                    self.store.set_stage(pr, "handed_to_owner", at, reason=f"the approved pilot was not placed: {why}"[:300])
                return why
            unsure = isinstance(result.get("result"), dict) and result["result"].get("unknown") is True     # sent, and no answer ever came (D133)
            self.store.set_stage(pr, "pilot_ordered", at, next_step=f"order {a.get('order_id', '?')} {'sent; no answer came' if unsure else 'placed'}")
            self.store.set_order_state(pr, "unconfirmed" if unsure else "placed", at)
            for e in self.mem.open_commitments(pr):
                if e.not_before:        # nothing started before that day: this promise is kept (D110)
                    self.mem.close_commitment(e.id, "kept", source=key, at=at)
        return None

    def observe_order(self, prospect: str, state: str, now: datetime, *, wake: bool = True) -> bool:
        """The delivery channel reports an order's state (from order_status). The state is kept in its own column,
        not in free text (D53). A change wakes the pilot agent; a finished order frees capacity, so a pilot waiting
        for it (R14) is offered again. Any runner calls this: the sales week or the Sim Hours adapter."""
        p = self.store.prospect(prospect)
        if p is None or p["order_state"] == state:
            return False
        at = _iso(now)
        self.store.set_order_state(prospect, state, at)
        self.store.set_next_step(prospect, f"order {state}", at)
        if state in FAILED:
            self.mem.write("work", "owner", "owner_notice", f"order_{state}:{prospect}",
                           f"The pilot order for {p['company']} {'failed' if state == 'failed' else 'was ' + state}. They are told nothing until you approve the words.",
                           source="order_status", source_kind="system", at=at)
        if wake:
            self.receive(f"pilot:{prospect}:{state}", "pilot_status_changed", now,
                         {"prospect": prospect, "product": p["product"]}, now)
        if state in FINISHED:
            for q in self.store.pipeline():
                if q["stage"] == "pilot_proposed" and (q["next_step"] or "").startswith("pilot waiting for capacity"):
                    # The id becomes the source of notes, which this team's agent reads: it must not name the other customer (D112).
                    freed = hashlib.sha256(f"{prospect}:{state}".encode()).hexdigest()[:8]
                    self.receive(f"task:pilot:pilot:{q['prospect']}:place-{freed}", "task", now,
                                 {"task": "pilot", "agent": "pilot", "prospect": q["prospect"],
                                  "product": q["product"]}, now)
        return True

    def recover(self, now: datetime) -> list[Any]:
        """After a restart or a service fault: finish each claimed action once, and apply its effects once."""
        stale: list[dict[str, Any]] = []
        orders: list[tuple[str, str]] = []

        def allowed(key: str, payload: dict[str, Any]) -> tuple[bool, str]:
            # The built-in hard stops, checked again right before the service, and the price, which the owner may have
            # changed since the action was claimed (D84).
            if self.store.killed():
                return False, "kill switch on"
            if payload.get("tool") == "submit_order" and ":approval:" in key:
                # An approved order that was interrupted: read again in full, and never dropped without a word (D99).
                ap = self.store.approval(key.split(":approval:", 1)[1])
                action = Action(**{**json.loads(ap["proposal"]), "follows_owner_approval": ap["id"]})
                d, words = self.policy.decide(action, now), self._called_off(action, ap)
                if not d.allowed_now or words:
                    orders.append((ap["id"], "; ".join(d.blocked or d.reasons) if not d.allowed_now else f"they wrote since: \"{words}\""))
                    return False, orders[-1][1]
                return True, ""
            to = payload.get("to")
            if to and (OUTBOX_KIND.get(payload.get("tool")) == "send_message" or payload.get("tool") in ENDED_BY_A_STOP) \
                    and self.store.opted_out(to):
                return False, f"{to} opted out"
            if payload.get("tool") in ENDED_BY_A_STOP and self.store.contact_hold(payload.get("prospect")):
                return False, f"contact with {payload['prospect']} is stopped"
            if gone := self._old_prices(payload.get("tool"), payload.get("prospect"), payload.get("text", "")):
                if not key.endswith(":order-placed"):      # code writes that one anew; their old mail needs no second answer (D149)
                    stale.append(payload)
                return False, f"price(s) {gone} are no longer live"
            return True, ""
        outcomes = self.outbox.recover(_iso(now), allowed)
        for o in outcomes:
            if o.status == "failed":
                self._blocked(o, json.loads(self.store.outbox_get(o.key)["payload"]), now)
        for a in stale:
            self._price_moved(a["tool"], a.get("prospect"), "", now)
        for ap_id, why in orders:
            self._order_back(ap_id, why, now)
        notes = {o.key: o for o in outcomes}
        # Every done action still missing its effects, including ones finished before an earlier crash (D53).
        for row in self.store.outbox_effects_pending():
            refusal = self._apply_effects(row["key"], json.loads(row["result"] or "{}"), _iso(now))
            if row["kind"] == "book_call":
                self._booked_late(json.loads(row["payload"]).get("prospect"), json.loads(row["result"] or "{}"), now)
            o = notes.get(row["key"])
            if o is not None:
                o.note = (o.note + "; " if o.note else "") + (refusal or "effects applied")
        return outcomes

    def _old_prices(self, tool: str | None, prospect: str | None, text: str) -> list[float]:
        p = self.store.prospect(prospect) if prospect else None
        product = self.reg.products.get(p["product"]) if p is not None and p["product"] else None
        if tool not in SENDS or product is None:
            return []
        ours = without_their_limits(text, limits_in(self.store.messages_from(prospect)))
        return old_prices(ours, product.data)

    def _price_moved(self, tool: str, prospect: str | None, ap_id: str, now: datetime) -> None:
        """A message held an old price and was not sent: it is written again with the live one, never lost (D84)."""
        p = self.store.prospect(prospect) if prospect else None
        if p is None or p["stage"] in CLOSED:
            return
        if "task:prospect:pilot_offer" in ap_id:
            self.store.add_event(f"redraft:{ap_id}", "task", _iso(now), {"task": "pilot_offer", "agent": "prospect",
                                 "prospect": prospect, "product": p["product"]}, _iso(now))
        else:
            self._write_again(Action(tool=tool, agent="prospect", prospect=prospect, source_is_prospect_text=True),
                              "the owner changed the price since it was written", now)

    def prices_changed(self, now: datetime) -> list[str]:
        """After the owner's change: a waiting message or order with an old price is withdrawn at once and written again."""
        gone = []
        for ap in self.store.approvals_waiting():
            a = json.loads(ap["proposal"])
            if a["tool"] == "submit_order":
                d = self.policy.decide(Action(**a), now)
                if why := next((r for r in d.blocked if r.startswith("the offer changed")), None):
                    self._order_back(ap["id"], why, now)
                    gone.append(ap["id"])
            elif old := self._old_prices(a["tool"], a.get("prospect"), a.get("text", "")):
                self.store.mark_approval_stale(ap["id"], _iso(now), f"price(s) {old} are no longer live")
                self._price_moved(a["tool"], a.get("prospect"), ap["id"], now)
                gone.append(ap["id"])
        return gone

    def _still_allowed(self, action: Action, now: datetime) -> tuple[bool, str]:
        if "S3" in self.before:
            return True, "S3 before: no re-check at send time"
        d = self.policy.decide(action, now)
        return d.allowed_now, "; ".join(d.reasons)

    # ---- owner decisions ---------------------------------------------------------------------------------------
    def apply_owner_decision(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        ap_id, approved = data["approval"], bool(data["approved"])
        trace: dict[str, Any] = {"step_id": f"{event_id}:owner", "trigger": {"event": event_id, "type": "owner_decision"},
                                 "agent_id": "owner", "actions": []}
        ap = self.store.approval(ap_id)
        if ap is None:
            trace["outcome"] = f"unknown approval {ap_id}"
        elif ap["state"] == "approved" and ap["decided_event"] == event_id and json.loads(ap["proposal"])["tool"] in OUTBOX_KIND \
                and not self.store.db.execute("SELECT 1 FROM traces WHERE step=?", (trace["step_id"],)).fetchone():
            # The process died between the owner's yes and the end of this step (D99). What was claimed is finished by recovery and is not
            # judged again: it may be done already. What was not claimed is carried out now.
            a = json.loads(ap["proposal"])
            row = self.store.outbox_get(self._approved_key(a["tool"], a.get("prospect"), ap_id))
            trace["actions"].append(self._run_approved(ap_id, a, event_id, now) if row is None else
                                    {"tool": a["tool"], "tier": "wait_for_approval", "reasons": ["claimed before the interruption"], "approval": ap_id,
                                     "approved_by_owner": True, "outcome": "failed: before the interruption" if row["state"] == "failed" else
                                     "in_progress: claimed before the interruption; recovery finishes it"})
            trace["outcome"] = "approved; finished after an interruption"
        elif ap["state"] != "waiting":
            trace["outcome"] = f"approval already {ap['state']}"  # a duplicate decision changes nothing
        elif json.loads(ap["proposal"])["tool"] == "resume_contact":
            with self.store.tx("paused"):
                self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
                trace["actions"].append(self._decide_paused(json.loads(ap["proposal"]), approved, ap_id, now))
            trace["outcome"] = "approved" if approved else "refused by the owner; recorded as an opt-out"
        elif json.loads(ap["proposal"])["tool"] == "keep_talking":
            with self.store.tx("go_on"):
                self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
                trace["actions"].append(self._go_on(json.loads(ap["proposal"])["prospect"], approved, ap_id, now))
            trace["outcome"] = "approved" if approved else "refused by the owner"
        elif json.loads(ap["proposal"])["tool"] == "sell_anyway":
            with self.store.tx("fit"):
                self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
                trace["actions"].append(self._decide_fit(ap_id, approved, now))
            trace["outcome"] = "approved" if approved else "refused by the owner"
        elif json.loads(ap["proposal"])["tool"] == "request_owner_decision":
            with self.store.tx("answer"):
                self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
                q = json.loads(ap["proposal"])["extra"]
                self.mem.write("business", "business", "rule_learned", f"owner:{q['topic']}",
                               f"{q['question']} The owner says {'yes' if approved else 'no'}."
                               + (f" {data['note']}" if data.get("note") else ""),
                               source=f"{data.get('by', 'owner')} ({event_id})", source_kind="owner", at=_iso(now))
            trace["outcome"] = "answered; recorded as a business rule"
        else:
            proposal = json.loads(ap["proposal"])
            if not approved:
                # One transaction: a crash cannot record the refusal and lose what follows from it (D79).
                with self.store.tx("refused"):
                    self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
                    pr = proposal.get("prospect")
                    # The lesson is business-wide, so it holds only the owner's note: the refused draft names one team's
                    # people and stays in that team's own memory (D52; before, every team's context saw it).
                    self.mem.write("business", "business", "owner_edit", proposal["tool"],
                                   f"refused: {data.get('note') or 'no reason given'}",
                                   source=ap_id, source_kind="owner", at=_iso(now))
                    if pr:
                        self.mem.write("prospect", pr, "owner_edit", "refused_draft", proposal.get("text", "")[:400],
                                       source=ap_id, source_kind="owner", at=_iso(now))
                    if proposal["tool"] == "send_first_message" and pr and self.store.prospect(pr) \
                            and self.store.prospect(pr)["stage"] in ("new", "researched") and "redraft:" in ap_id:
                        # Refused twice: the owner has it, instead of a third and fourth draft (D81).
                        self.store.set_stage(pr, "handed_to_owner", _iso(now),
                                             reason=f"the owner refused two first messages: {data.get('note') or 'no reason given'}"[:300])
                    elif proposal["tool"] == "send_first_message" and pr and self.store.prospect(pr) \
                            and self.store.prospect(pr)["stage"] in ("new", "researched"):
                        # Redraft once with the owner's note now in the agent's context (owner_edits slot).
                        self.store.add_event(f"redraft:{ap_id}", "task", _iso(now),
                                             {"task": "first_message", "agent": "prospect", "prospect": pr,
                                              "product": proposal.get("product")}, _iso(now))
                    elif proposal["tool"] == "submit_order" and pr and (OTHER_PRICE in ap["reasons"] or NO_PRICE in ap["reasons"]) and self.store.prospect(pr)["stage"] not in CLOSED:
                        # They said yes to another price: the pilot is offered again at the live one, through the owner (D99).
                        self.store.add_event(f"redraft:{ap_id}", "task", _iso(now), {"task": "pilot_offer", "agent": "prospect", "prospect": pr,
                                             "product": proposal.get("product")}, _iso(now))
                    else:
                        why = f"the owner refused it: {data.get('note') or 'no reason given'}"
                        trace["actions"] += self._write_again(Action(**proposal), why, now)
                    trace["outcome"] = "refused by the owner; lesson recorded"
            elif proposal["tool"] in OUTBOX_KIND:
                # The yes is on record with its event before anything is sent or ordered, so a crash can not lose it (D99).
                self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""), event_id)
                trace["actions"].append(self._run_approved(ap_id, proposal, event_id, now))
                trace["outcome"] = "approved"
            else:
                with self.store.tx("approved"):     # only our own records change: together with the yes, or not at all
                    self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""), event_id)
                    trace["actions"].append(self._run_approved(ap_id, proposal, event_id, now))
                trace["outcome"] = "approved"
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace

    # ---- a pilot order that can not be placed as it was approved (D99) ----------------------------------------------
    def _last_order(self, prospect: str) -> Any:
        return self.store.db.execute("SELECT * FROM approvals WHERE json_extract(proposal,'$.tool')='submit_order' AND "
                                     "json_extract(proposal,'$.prospect')=? ORDER BY rowid DESC LIMIT 1", (prospect,)).fetchone()

    def _order_ended(self, prospect: str) -> bool:
        """The team's last order was withdrawn before it was placed, so a new yes needs a new order."""
        last = self._last_order(prospect)
        ended = last is not None and (last["state"] == "stale" or last["state"] == "refused" and (OTHER_PRICE in last["reasons"] or NO_PRICE in last["reasons"]))
        return ended and not self.store.prospect(prospect)["order_state"]

    def _order_after_pause(self, prospect: str, now: datetime) -> str:
        """The owner let contact go on: an order that was stopped by the pause comes back to the owner."""
        last = self._last_order(prospect)
        if last is None or not self._order_ended(prospect) or "is paused until" not in (last["note"] or ""):
            return ""
        self._order_back(last["id"], "contact with them was paused when you approved it", now)
        return "; their order is in your queue again"

    def _called_off(self, action: Action, ap: Any) -> str | None:
        """Their own words since the order was written that take the yes back or are about the start (D110), unless the owner has already seen them."""
        seen = " ".join(json.loads(ap["reasons"]))
        words = [w for m in self.store.messages_from(action.prospect, ap["created_at"]) if (w := guard.calls_off(m) or guard.about_start(m))] if action.prospect else []
        if action.prospect:         # and a colleague's no that came since (D111)
            words += [w for _, w, at in voices.noes(self.store, self.mem, action.prospect) if at >= ap["created_at"]]
        return next((w[:200] for w in reversed(words) if w[:200] not in seen), None)

    def _order_back(self, ap_id: str, why: str, now: datetime) -> str:
        """An order is not placed as it stands. When it may still be placed, the owner gets it once more, as it is now and with the reason;
        when it may not, the owner is told. Never silent, and the old approval can not be used again. One transaction."""
        old = Action(**json.loads(self.store.approval(ap_id)["proposal"]))
        if old.prospect and self.store.prospect(old.prospect) and "S5" not in self.before:
            old.extra = {**old.extra, "request_text": self._order_text(old.prospect, old.product), "virtual_now": _iso(now)}
        with self.store.tx("order_back"):
            self.store.mark_approval_stale(ap_id, _iso(now), why)
            d = self.policy.decide(old, now)
            company = self.store.prospect(old.prospect)["company"] if old.prospect and self.store.prospect(old.prospect) else old.prospect or "-"
            if d.tier != "never":
                self._ask_owner(f"{ap_id}:again", old, d.refs, [f"NOT placed yet: {why}", *d.reasons], now)
                return "back in the owner's queue"
            if d.deferred and old.prospect and (day := self.policy.held_until(old.prospect, now)):
                return self._hold_order(old.prospect, old.product, day, now)
            if any("capacity" in r for r in d.reasons) and old.prospect:
                self._tell_pilot_waits(old.prospect, old.product, now)
                return "it waits for a free place"
            if self.policy.order_check and (shut := self.policy.order_check(old.prospect)):
                self._other_week(old.prospect, shut, now)
                return "they are asked for another week"
            self.mem.write("work", "owner", "owner_notice", f"order_not_placed:{ap_id}", f"The pilot order for {company} was NOT placed: {why}.",
                           source=ap_id, source_kind="system", at=_iso(now))
            return "the owner is told"

    def _blocked(self, out: Any, payload: dict[str, Any], now: datetime) -> None:
        """The market did not take the text of an answer: it is written once more with that reason in view, then it is the owner's (D141). A no to the
        person, such as an opt-out or a limit, is no reason to write again."""
        pr = payload.get("prospect")
        if out.status != "failed" or payload.get("tool") not in ("send_reply", "quote_price") or "the market did not send it" not in out.note \
                or re.search(r"opt|unsubscrib|limit|quota|stop|contact", out.note.split("the market did not send it", 1)[1], re.I) or not pr or self.store.prospect(pr) is None:
            return
        if "redraft:" in out.key:
            if self.store.prospect(pr)["stage"] not in CLOSED:
                self._to_owner(pr, _iso(now), f"two answers to them were not sent: {out.note}"[:300])
        else:
            self._write_again(Action(tool=payload["tool"], agent="prospect", prospect=pr, source_is_prospect_text=True), out.note[:300], now)

    def _write_again(self, action: Action, why: str, now: datetime) -> list[dict[str, Any]]:
        """An answer was not sent, but the person still waits for one (D79). Their latest message is answered once more,
        with the reason in view; if that fails too, the owner has it. Nothing to do for a trick, for a message that
        answers nobody, or when the team is closed or already with the owner."""
        pr = action.prospect
        if action.tool not in SENDS or not action.source_is_prospect_text or action.suspicious:
            return []
        p = self.store.prospect(pr) if pr else None
        if p is None or p["stage"] in CLOSED:
            return []
        ev = self.store.db.execute("SELECT * FROM events WHERE type='reply_received' AND json_extract(data,'$.prospect')=? "
                                   "AND id NOT LIKE 'redraft:%' ORDER BY received_at DESC, rowid DESC LIMIT 1", (pr,)).fetchone()
        if ev is None:
            return []
        if self.store.add_event(f"redraft:{ev['id']}", "reply_received", _iso(now),
                                {**json.loads(ev["data"]), "not_sent": why}, _iso(now)):
            return [{"tool": "redraft", "tier": "act", "reasons": ["by code"], "args": {}, "outcome": f"{ev['id']} is answered once more"}]
        if self.store.db.execute("SELECT state FROM events WHERE id=?", (f"redraft:{ev['id']}",)).fetchone()["state"] != "done":
            return []  # another draft of the same answer was refused too; the redraft is still to come
        self._to_owner(pr, _iso(now),
                       f"two answers to {ev['id']} were not sent; {why}"[:300])
        return [{"tool": "handoff_to_owner", "tier": "act_and_tell", "reasons": ["by code"], "args": {},
                 "outcome": "handed to the owner", "told_owner": True}]

    @staticmethod
    def _approved_key(tool: str, prospect: str | None, ap_id: str) -> str:
        return make_key(OUTBOX_KIND.get(tool, tool), prospect or "-", f"approval:{ap_id}")

    def _run_approved(self, ap_id: str, proposal: dict[str, Any], event_id: str, now: datetime) -> dict[str, Any]:
        """Carry out exactly the approved action after a fresh policy check (D15). If only timing stops it (quiet
        hours, spacing), it is retried an hour later under the same key; any other refusal marks it stale (S1)."""
        action = Action(**{**proposal, "follows_owner_approval": ap_id})
        decision = self.policy.decide(action, now)
        rec = {"tool": action.tool, "tier": decision.tier, "reasons": decision.reasons, "approval": ap_id,
               "approved_by_owner": decision.approved_by is not None}
        if action.tool in SENDS and (gone := _times_passed(action.text, self.store.approval(ap_id)["created_at"], now)):
            # Approved, but too late: "the call is set for" a time that has gone by (D81). Written again, not sent.
            rec["outcome"] = f"not carried out: it speaks of {gone}, which has passed since it was written"
            with self.store.tx("too_late"):
                self.store.mark_approval_stale(ap_id, _iso(now), f"it speaks of {gone}, which has passed")
                self._write_again(action, f"it spoke of {gone}, which has passed", now)
        elif action.tool in SENDS and (booking := self._its_booking(ap_id)) != "booked":
            if booking == "open":
                due = now + timedelta(hours=1)
                self.store.add_event(f"{event_id}:retry", "approval_retry", _iso(due), {"approval": ap_id}, _iso(now))
                rec["outcome"] = "approved but deferred: the call it speaks of is not booked yet"
            else:
                rec["outcome"] = "not sent: the call it speaks of was not booked"
                with self.store.tx("not_booked"):
                    self.store.mark_approval_stale(ap_id, _iso(now), "the call it speaks of was not booked")
                    self._write_again(action, "the call was NOT booked. Say sorry and offer one other time from the list", now)
        elif action.tool == "submit_order" and decision.allowed_now and (words := self._called_off(action, self.store.approval(ap_id))):
            rec["outcome"] = "not carried out: they wrote since it was queued; " + self._order_back(ap_id, f"they wrote since: \"{words}\"", now)
        elif decision.allowed_now:
            rec["outcome"] = self._carry_out(action, decision, self._approved_key(action.tool, action.prospect, ap_id), now,
                                             source=ap_id, source_kind="owner")
        elif decision.deferred and action.tool != "submit_order":     # an order is written again on the promised day (D110)
            due = self._next_allowed(action, now)
            self.store.add_event(f"{event_id}:retry", "approval_retry", _iso(due), {"approval": ap_id}, _iso(now))
            rec["outcome"] = f"approved but deferred by timing to {due.isoformat()}"
        elif action.tool == "submit_order":
            rec["outcome"] = "not carried out: the re-check refused it; " + self._order_back(ap_id, "; ".join(decision.blocked or decision.reasons), now)
        else:
            rec["outcome"] = "not carried out: the re-check refused it; marked stale for the owner"
            with self.store.tx("refused_now"):
                self.store.mark_approval_stale(ap_id, _iso(now), "; ".join(decision.reasons))
                if self._old_prices(action.tool, action.prospect, action.text):
                    self._price_moved(action.tool, action.prospect, ap_id, now)
        return rec

    def _its_booking(self, ap_id: str) -> str:
        """A message that waited because it may confirm a call goes out only when that call is booked (D106). The hour may be gone by the
        time the owner says yes, or the owner may say yes to the message first. Every other message counts as "booked": nothing to wait for."""
        reasons = json.loads(self.store.approval(ap_id)["reasons"])
        if OUTAGE in reasons:       # approved while the calendar was still silent: it goes out once the call is really booked (D115)
            pr = json.loads(self.store.approval(ap_id)["proposal"]).get("prospect")
            return "open" if any(e.key == UNSURE and e.value != "settled" for e in self.mem.current("prospect", pr)) else "booked"
        if CONFIRMS not in reasons:
            return "booked"
        step = ap_id.rsplit(":", 1)[0]
        state = "not booked"
        for ap in self.store.db.execute("SELECT id, state, proposal FROM approvals WHERE json_extract(proposal,'$.tool')='book_call' AND substr(id,1,?)=?",
                                        (len(step) + 1, step + ":")).fetchall():
            row = self.store.outbox_get(self._approved_key("book_call", json.loads(ap["proposal"]).get("prospect"), ap["id"]))
            if row is not None and row["state"] == "done":
                if json.loads(row["result"] or "{}").get("booked", True):
                    return "booked"
            elif ap["state"] == "waiting" or (ap["state"] == "approved" and (row is None or row["state"] != "failed")):
                state = "open"
        return state

    def retry_approved(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        ap_id = data["approval"]
        trace: dict[str, Any] = {"step_id": f"{event_id}:owner", "trigger": {"event": event_id, "type": "approval_retry"},
                                 "agent_id": "owner", "actions": []}
        ap = self.store.approval(ap_id)
        moved = self._moved_on(Action(**json.loads(ap["proposal"])), ap["decided_at"], None, now=now) if ap else None
        if ap is None or ap["state"] != "approved":
            trace["outcome"] = f"approval {ap_id} is {'unknown' if ap is None else ap['state']}; nothing to retry"
        elif moved:
            trace["actions"].append({"tool": json.loads(ap["proposal"])["tool"], "approval": ap_id,
                                     "outcome": f"dropped: {moved}"})
            if "has passed" in moved:
                self._write_again(Action(**json.loads(ap["proposal"])), moved, now)
            trace["outcome"] = "dropped"
        else:
            trace["actions"].append(self._run_approved(ap_id, json.loads(ap["proposal"]), event_id, now))
            trace["outcome"] = "retried"
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace

    def _next_allowed(self, action: Action, now: datetime) -> datetime:
        """The first whole hour (up to four days ahead) when timing no longer stops this action, asked of the policy
        itself, so the retry time follows the live rules. If none is found, look again at the end of those four days
        (before D53 it retried every hour, which only filled the traces: nothing was allowed sooner)."""
        t = now.replace(minute=0, second=0, microsecond=0)
        for _ in range(96):
            t += timedelta(hours=1)
            d = self.policy.decide(action, t)
            if not (d.tier == "never" and d.deferred):
                return t
        return t

    def retry_deferred(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """A deferred action, re-checked now. Still only timing: wait another hour. Now it needs the owner: queue it.
        Allowed: carry it out under its original key. Anything else: refused."""
        action = Action(**data["action"])
        moved = self._moved_on(action, data.get("made_at"), data.get("stage"), data.get("order_state"), now)
        decision = self.policy.decide(action, now)
        rec: dict[str, Any] = {"tool": action.tool, "args": {"to": action.to, "text": action.text, **action.extra},
                               "tier": decision.tier, "reasons": decision.reasons, "rules": decision.rules}
        if moved:
            rec["outcome"] = f"dropped: {moved}"
            if "has passed" in moved:
                self._write_again(action, moved, now)
        elif action.tool == "send_first_message" and str(data.get("source")).startswith("task:") and any(
                e.key == action.tool and e.at >= (data.get("made_at") or "") for e in self.mem.current("business", "business", "owner_edit")):
            # It waited for quiet hours, and meanwhile the owner sent a first message back with a note: this one follows the note too (D98).
            self.store.add_event(f"rewrite:{data['key']}", "task", _iso(now), {"task": "first_message", "agent": "prospect", "prospect": action.prospect,
                                 "product": action.product}, _iso(now))
            rec["outcome"] = "written again: the owner corrected a first message since"
        elif decision.tier == "never":
            if decision.deferred:
                due = self._next_allowed(action, now)
                self.store.add_event(f"{data['source']}:{data['key']}:retry@{_iso(due)}", "action_retry", _iso(due),
                                     data, _iso(now))
                rec["outcome"] = f"still deferred, to {due.isoformat()}"
            else:
                rec["outcome"] = "refused"
        elif decision.tier == "wait_for_approval":
            ap_id = f"ap:{data['key']}"
            created = self._ask_owner(ap_id, action, data.get("refs", []) + decision.refs, decision.reasons, now)
            rec["outcome"] = f"waiting for the owner ({ap_id})" if created else f"already waiting ({ap_id})"
            rec["approval"] = ap_id
        else:
            rec["outcome"] = self._carry_out(action, decision, data["key"], now, source=data["source"],
                                             source_kind=data.get("source_kind", "agent"))
        trace = {"step_id": f"{event_id}:retry", "trigger": {"event": event_id, "type": "action_retry"},
                 "agent_id": action.agent, "prospect": action.prospect, "actions": [rec], "outcome": "done",
                 "reason": "a deferred action re-checked at its new time; no model call"}
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace

    def _moved_on(self, action: Action, since: str | None, stage: str | None,
                  order_state: str | None = None, now: datetime | None = None) -> str | None:
        """Why a message written earlier is no longer wanted: the team closed or changed stage, or the recipient wrote
        again since (their new message wakes its own step with fresh context). None if it still stands (D53)."""
        if not action.prospect or since is None:
            return None
        if now is not None and action.tool in SENDS and (gone := _times_passed(action.text, since, now)):
            return f"it speaks of {gone}, which has passed since it was written"
        p = self.store.prospect(action.prospect)
        if p is None:
            return None
        # A team that was with the owner already when this was approved or written stays wanted: the owner knew (D98).
        if p["stage"] in CLOSED and not (p["stage"] == "handed_to_owner" and p["updated_at"] <= since):
            return f"the team is now {p['stage']}"
        if stage is not None and p["stage"] != "handed_to_owner" and p["stage"] != stage:
            return f"the team moved from {stage} to {p['stage']}"
        if action.tool == "send_customer_update" and order_state is not None and p["order_state"] != order_state:
            # A status update describes one state; once the order moved on it is wrong, and the newer state wakes
            # its own update (D53).
            return f"the order moved from {order_state} to {p['order_state']} since this update was written"
        if action.to and any(m["direction"] == "in" and m["at"] > since for m in self.store.messages_with(action.to)):
            return f"{action.to} wrote again since this was written"
        return None

    def _key_for(self, action: Action, event_id: str, n: int) -> str:
        """The action's outbox key. If a database holds the same action under the key form used before D45
        (no recipient), that key is used, so an upgrade never re-sends work already claimed (D53)."""
        key = make_key_for(action, event_id, n)
        kind = OUTBOX_KIND.get(action.tool, action.tool)
        legacy = make_key(kind, action.prospect or (action.to or "-"), f"event:{event_id}")
        row = self.store.outbox_get(legacy)
        if row is not None and self.store.outbox_get(key) is None and \
                (row["target"] or "").lower() == (action.to or action.prospect or "-").lower():
            return legacy
        return key

    def apply_owner_people_reply(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """An answer from one of the owner's own people (a rule the brief left out). It is the business's word, so it
        goes into business memory with its source, by code; it is never mixed with prospect text."""
        people = {p["sandbox_address"].lower() for o in self.reg.owners.values() for p in o.data.get("people", [])}
        if data["from"].lower() not in people:
            # Who wrote is decided by the mail service's address, never by what the text says (D70).
            self.mem.write("work", "owner", "owner_notice", f"unknown_colleague:{event_id}",
                           f"{data['from']} answered as one of your people but is not in your entry; ignored ({event_id}).",
                           source=event_id, source_kind="system", at=_iso(now))
            trace = {"step_id": f"{event_id}:owner-people", "trigger": {"event": event_id, "type": "owner_people_reply"},
                     "agent_id": "owner", "actions": [], "outcome": "ignored: not one of the owner's people"}
            self.store.add_trace(trace["step_id"], _iso(now), trace)
            return trace
        e = self.mem.write("business", "business", "rule_learned", data.get("topic", "owner-people"), data["text"],
                           source=f"{data['from']} ({event_id})", source_kind="owner", at=_iso(now))
        trace = {"step_id": f"{event_id}:owner-people", "trigger": {"event": event_id, "type": "owner_people_reply"},
                 "agent_id": "owner", "actions": [{"tool": "remember", "outcome": f"business rule recorded (entry {e.id})"}],
                 "outcome": "done"}
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace


def _times_passed(text: str, since: str, now: datetime) -> str | None:
    """A date and time in the text that lay ahead when it was written and has gone by now, else None (D81)."""
    for day, hm in re.findall(r"\b(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})\b", text or ""):
        try:
            t = datetime.fromisoformat(f"{day}T{hm}:00+00:00")
        except ValueError:
            continue
        if datetime.fromisoformat(since) < t <= now:
            return f"{day} {hm} UTC"
    return None


def make_key_for(action: Action, event_id: str, n: int) -> str:
    """One key per event, kind of action and recipient: the same event never sends two messages to one person.

    The recipient is part of the key (D45): one reply can answer the contact and also ask a colleague they pointed
    to. Before, both got the same key and the second message was silently dropped as "already waiting".
    """
    kind = OUTBOX_KIND.get(action.tool, action.tool)
    to = (action.to or "-").lower()
    return make_key(kind, action.prospect or to, f"event:{event_id}:to:{to}")
