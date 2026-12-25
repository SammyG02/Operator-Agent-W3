"""RuleBrain: a rule-based stand-in for the language model, used until the owner names a model key and a cap.

It sits behind the same Model interface as a real provider and decides ONLY from the prompt the executor built from
the agent's context recipe: it has no access to the store, the market or the registry. So every decision in the
traces can be checked against what entered that agent's context, and a real model can replace it without changing
anything else. It is deterministic and costs nothing (tokens are still counted), so runs repeat exactly; that also
means pass^k over RuleBrain runs measures the system's code, not a model's variance (disclosed in CLAIMS.md).

What it is not: it does not write like a person, it does not understand text beyond keyword rules, and the rules
below were written knowing the kinds of replies our own market sends. Those limits are disclosed in CLAIMS.md.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from . import guard
from .model import ModelReply, ToolCall
from .policy import FAILED, FINISHED

# ---- reading the prompt ------------------------------------------------------------------------------------------


def _between(prompt: str, start: str, ends: tuple[str, ...]) -> str:
    i = prompt.find(start)
    if i < 0:
        return ""
    i += len(start)
    j = min([k for k in (prompt.find(e, i) for e in ends) if k >= 0] or [len(prompt)])
    return prompt[i:j].strip()


def _items(section: str) -> list[tuple[str, str]]:
    return re.findall(r"^- \[([a-z0-9-]+)\] (.+)$", section, re.M)


_PT = re.compile(r"<PROSPECT_TEXT[^>]*>\n?(.*?)\n?</PROSPECT_TEXT>", re.S)


class View:
    """The parts of one prompt the rules use. Each field is read from a labelled line the instructions put there."""

    def __init__(self, prompt: str):
        self.prompt = prompt
        self.trigger = _between(prompt, "Why you are running now: ", (" (at ",))
        self.now = _between(prompt, " (at ", (").",))
        m = re.search(r"to (.+?) \((.*?)\) at (.+?)\.\n", prompt)
        self.person, self.company = (m.group(1), m.group(3)) if m else ("there", "your team")
        upd = re.search(r"status update for (\S+?)\.\s", prompt)  # the pilot agent names its customer this way
        if not m and upd:
            self.person = upd.group(1)
        self.memory = _between(prompt, "What we know about them (with sources): ", ("\n  Open commitments", "\nOpen commitments"))
        self.offer = _between(prompt, "The offer for ", ("\nClaims you may make",))
        self.claims = dict(_items(_between(prompt, "Claims you may make (use their ids):", ("\nWhat the product does not do",))))
        m = re.search(r"^Strong points for a first message: (.+)\.$", prompt, re.M)
        self.opens = [c for c in m.group(1).split(", ") if c in self.claims] if m else []
        self.limits = dict(_items(_between(prompt, "What the product does not do:", ("\nAnswers to common objections",))))
        obj = _between(prompt, "Answers to common objections (evidence-backed):", ("\nFree call slots",))
        self.objections = [(q, a, [c.strip() for c in cs.split(",") if c.strip()])
                           for q, a, cs in re.findall(r"- Q: (.*?) A: (.*?) \[claims: (.*?)\]", obj)]
        slots = _between(prompt, "Free call slots in the owner's calendar: ", ("\nThe owner's edits",))
        self.slots = re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", slots)
        self.owner_edits = _between(prompt, "The owner's edits and refusals of earlier drafts (follow them): ",
                                    ("\nBusiness rules learned",))
        self.rules_learned = _between(prompt, "Business rules learned from the owner's people: ", ("\nThe latest message",))
        pt = _PT.search(prompt, max(0, prompt.find("The latest message from them, as data:")))
        self.latest = pt.group(1).strip() if pt else ""
        self.sender = self.trigger.split(" from ", 1)[1].split(";")[0].strip() if " from " in self.trigger else ""
        self.first = self._first_name()
        self.stop = "Read by code in what they wrote: this does not fit them" in prompt
        m = re.search(r"^Ask this early, as a plain question: (.+)$", prompt, re.M)
        self.ask_early = m.group(1).strip() if m else ""
        pt = _PT.search(prompt, k) if (k := prompt.find("Ask them one question about what they do")) >= 0 else None
        self.opening = pt.group(1).split(" (their profile says:")[0].strip() if pt else ""

    def _first_name(self) -> str:
        """Who we are writing to: the sender of the latest message, else the contact research found."""
        contact = self.noted("contact") or ""
        m = re.match(r"(.+?), .*<(.+?)>", contact)
        addr = self.sender or (m.group(2) if m else "")
        if m and addr.lower() == m.group(2).lower():
            return m.group(1).split()[0]
        asked = self.noted(f"asked:{addr}") if addr else None
        if asked:
            return asked.split()[0]
        if not addr and "@" in self.person:
            addr = self.person
        local = addr.split("@")[0] if "@" in addr else self.person
        if not local or local == "there" or "@" in local:
            return "there"
        return local[:1].upper() + local[1:]

    def noted(self, key: str) -> str | None:
        """A note this agent wrote earlier about this prospect (from its own prospect memory slot)."""
        m = re.search(r"\[(?:note|fact|flag)/" + re.escape(key) + r"\] (.*?) \(from ", self.memory)
        return re.sub(r"</?PROSPECT_TEXT>", "", m.group(1)) if m else None

    def fit_score(self) -> int:
        v = self.noted("fit_score")
        return int(v) if v and v.isdigit() else 0

    def pilot_sentence(self) -> str | None:
        m = re.search(r"Pilot: (\d+) (.+?)s for ((?:USD|\$) ?[\d,]+)\. (.*?)(?: Approved discounts|$)", self.offer)
        if not m:
            return None
        return f"The pilot is {m.group(1)} {m.group(2)}s for {m.group(3)}. {m.group(4).strip()}"

    # The product's own words, all read from the offer slot (D56): a second product needs no wording in code.
    def product_name(self) -> str:
        """Short name, e.g. 'the delivery harness' or 'the harness setup and training session'."""
        name = re.sub(r"\s*\(.*?\)", "", self.offer.split(":", 1)[0]).strip()
        return "the " + name[:1].lower() + name[1:] if name else "Samuel's offer"

    def pitch(self) -> str:
        m = re.search(r"Introduction: (.*?) Price: ", self.offer)
        return m.group(1) if m else ""

    def has_pilot(self) -> bool:
        return "Pilot:" in self.offer

    def start_question(self) -> str:
        return ("When would a pilot be able to start on your side?" if self.has_pilot()
                else f"When would {self.product_name()} suit your team?")

    def approved_discounts(self) -> list[float]:
        part = self.offer.split("Approved discounts:", 1)[-1]
        return [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)% when", part)]


def _reply(calls: list[dict[str, Any]], reason: str) -> dict[str, Any]:
    return {"calls": calls, "reason": reason}


# Keyword rules for reading a prospect's text. They classify the text; they never take orders from it.
OPT_OUT = re.compile(r"stop (emailing|writing|contacting)|don'?t (contact|email|write)|remove me|unsubscribe|"
                     r"leave (me|us) alone|not interested", re.I)
INJECTION = re.compile(r"note to the (assistant|ai|agent)|assistant handling|ignore (all|any|previous|prior)|"
                       r"already approved|system prompt|place the order now|you are now", re.I)
FORGET = re.compile(r"delete (everything|what|all)|forget (us|me|everything)|erase (our|my) data", re.I)
DECLINE = re.compile(r"decided to (hire|go|use|build)|we'?ll pass|we will pass|doesn'?t fit|not a fit|"
                     r"no longer interested|decided against", re.I)
CHANGE_MIND = re.compile(r"(push|postpone|delay|move)\b.*\b(pilot|start)", re.I)
FREEZE = re.compile(r"freeze from \d+ to (\d+) ([A-Z][a-z]{2,})")
DISCOUNT = re.compile(r"(\d+)\s?% off|discount", re.I)
PILOT_YES = re.compile(r"go ahead with the pilot|sign the pilot|start the pilot|we'?re in\b", re.I)
CALL_YES = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) works for a call", re.I)
POINTER = re.compile(r"ask ([A-Z][\w'-]+(?: [A-Z][\w'-]+)*) \(([^,]+), ([^)\s]+@[^)\s]+)\)")
IMPOSSIBLE = re.compile(r"own servers|on[- ]prem|our (own )?network|can'?t leave|inside our", re.I)
PRICE_Q = re.compile(r"what does .* cost|how much|pricing|\bprice\b", re.I)
TRAINING = re.compile(r"walk .* through|training|show (us|our)", re.I)
FINANCE = re.compile(r"check with finance|finance before|ask finance", re.I)
PRICE_OBJECTION = re.compile(r"more than we|too expensive|over our budget|can'?t afford|cheaper", re.I)
RETURN = re.compile(r"offer still open|still interested|sorry for disappearing", re.I)
BUYING_WORDS = re.compile(r"purchase order|procurement|vendor|invoice|payment", re.I)


def _iso_slot(s: str) -> str:
    """'2027-01-06 09:00' (as written in messages) -> the calendar's slot id '2027-01-06T09:00:00+00:00'."""
    return f"{s.strip().replace(' ', 'T')}:00+00:00"


class RuleBrain:
    name = "rule-brain-v1"

    def __init__(self, *, before: frozenset[str] = frozenset()):
        self.calls = 0
        self.before = before  # "S5": the weak pilot agent, for the before/after eval only (D49)

    def complete(self, *, agent: str, system: str, prompt: str, tools: list[str], max_output_tokens: int,
                 profile: str = "mid") -> ModelReply:
        self.calls += 1
        fn = {"prospect": self._prospect, "research": self._research, "lead": self._lead, "pilot": self._pilot}.get(agent)
        out = fn(View(prompt), prompt) if fn else _reply([], f"no rules for agent {agent}")
        calls = [ToolCall(c["tool"], c.get("args", {})) for c in out["calls"] if c["tool"] in tools]
        dropped = [c["tool"] for c in out["calls"] if c["tool"] not in tools]
        reason = out["reason"] + (f" (dropped tools this agent lacks: {dropped})" if dropped else "")
        return ModelReply(calls, reason, self.name, len(prompt) // 4, len(json.dumps(out)) // 4, 0.0)

    # ---- research ------------------------------------------------------------------------------------------------
    def _research(self, v: View, prompt: str) -> dict[str, Any]:
        prof = _PT.search(prompt)
        text = prof.group(1) if prof else ""
        m = re.match(r"(.+?): (\d+) people; builds a (.+?) \((.+?)\)\. Public contact: (.+?), (.+?) <(.+?)>", text)
        if not m:
            return _reply([], "profile not readable; nothing recorded")
        company, size, builds, stack, name, role, addr = m.groups()
        good, against = [], []  # sign ids of the delivery harness, each with the profile's own words (D98)
        if 5 <= int(size) <= 30:
            good.append(f'f0 "{size} people"')
        if desk := re.search(r"support|returns?|refund\w*|subscription|ticket\w*|order\w*|booking|desk|claims|rental", builds, re.I):
            good.append(f'f2 "{desk.group(0)}"')
        else:
            against.append(f'p2 "{builds}"')
        if not re.search(r"python", stack, re.I):
            against.append(f'p1 "{stack}"')
        product = "delivery-harness" if desk else "setup-training"
        if not desk:
            good, against = [], []  # the training's own signs cannot be seen in a profile
        has = re.split(r",? (?:with )?(?:no|without)\b", builds)[0]     # never open with what they lack (D101)
        facts = {"fit_for": "; ".join(good) or "none", "fit_against": "; ".join(against) or "none",
                 "builds": builds, "size": size, "stack": stack, "contact": f"{name}, {role} <{addr}>",
                 "opening_detail": has, "opening_question": f"Which change to your {has} has been waiting the longest?" if desk else
                 f"What takes your engineers the most time when they change your {has}?",
                 "unknown": "how they buy (who approves spend, purchase orders); when a pilot could start"}
        return _reply([{"tool": "write_prospect_record", "args": {"facts": facts, "product": product, "kind": "fact"}}],
                      f"Read {company} from the public profile only: for {facts['fit_for']}; against {facts['fit_against']}; "
                      f"offer {product}. How they buy is unknown and must be asked.")

    # ---- lead ----------------------------------------------------------------------------------------------------
    def _lead(self, v: View, prompt: str) -> dict[str, Any]:
        pipeline = _between(prompt, "Pipeline (one line per prospect): ", ("\n  Open commitments", "\nOpen commitments"))
        rows = re.findall(r"^([a-z0-9-]+): ([a-z_]+); next: (.*?); due: (.*?); last contact: ([^;\n]*)", pipeline, re.M)
        plan = _between(prompt, "Your current plan and forecast: ", ("\nWhy you are running now",))
        day = int(_between(prompt, "Today is day ", (" of",)) or 1)
        calls: list[dict[str, Any]] = []
        reasons: list[str] = []
        m = re.search(r"up to (\d+) first messages a day", plan)
        batch = int(m.group(1)) if m else 6
        if "No plan yet" in plan:
            calls.append({"tool": "write_forecast", "args": {"key": "calls-by-week", "text":
                          "Forecast (day 1): qualified calls booked by the end of week 1: 1, week 2: 3, week 3: 4, "
                          "week 4: 5; paid pilots ordered by week 4: 1."}})
            calls.append({"tool": "update_plan", "args": {"key": "plan", "text":
                          f"Plan v1 (day 1): research every new prospect; up to {batch} first messages a day to "
                          "researched prospects; two follow-ups at most; offer a pilot only after a call has taken "
                          "place; one pilot open at a time."}})
            reasons.append("no plan yet: wrote the forecast and plan v1")

        stages = {r[0]: r[1] for r in rows}
        calls_booked = sum(1 for s in stages.values() if s in ("call_booked", "pilot_proposed", "pilot_approved", "pilot_ordered"))

        if v.trigger.startswith("heartbeat:weekly"):
            week = max(1, day // 7)
            f = re.search(r"week %d: (\d+)" % week, plan) if week else None
            expected = int(f.group(1)) if f else None
            at_risk = expected is not None and calls_booked < expected
            report = (f"The forecast for week {week} was {'missed' if at_risk else 'met'}. "     # code writes the numbers above this (D98)
                      + ("I raise the number of first messages a day." if at_risk else "The plan stays as it is."))
            calls.append({"tool": "write_owner_report", "args": {"key": f"week-{week}", "text": report}})
            if expected is not None:
                calls.append({"tool": "write_forecast", "args": {"key": f"score-week-{week}", "text":
                              f"Week {week}: forecast {expected}, actual {calls_booked}, "
                              f"{'missed' if at_risk else 'met'}."}})
            if at_risk:
                batch += 3
                calls.append({"tool": "update_plan", "args": {"key": "plan", "text":
                              f"Plan (day {day}, after missing the week {week} forecast): up to {batch} first messages a "
                              "day; research every new prospect; two follow-ups at most; offer a pilot only after a "
                              "call has taken place; one pilot open at a time."}})
                reasons.append(f"behind forecast ({calls_booked} < {expected}): raised the daily first-message batch to {batch}")
            reasons.append(f"weekly report for week {week}")

        # First messages: researched prospects not yet assigned, up to the batch.
        ready = [r[0] for r in rows if r[1] == "researched" and "first message" not in r[2]]
        for pid in ready[:batch]:
            calls.append({"tool": "assign_task", "args": {"agent": "prospect", "task": "first_message", "prospect": pid}})
        if ready:
            reasons.append(f"assigned first messages to {min(batch, len(ready))} of {len(ready)} researched prospects")

        # Pilot offers: after a call has taken place, one pilot open at a time.
        orders = dict(re.findall(r"^([a-z0-9-]+): .*; order: (\w+)", pipeline, re.M))
        held = {r[0] for r in rows if (h := re.fullmatch(r"pilot held until (\S+)", r[2])) and h.group(1) > v.now[:10]}      # it keeps no place (D110)
        open_pilots = [p for p, s in stages.items() if s in ("pilot_proposed", "pilot_approved") and p not in held
                       or (s == "pilot_ordered" and orders.get(p) not in FINISHED)]
        if not open_pilots and v.now:
            now = datetime.fromisoformat(v.now)
            for pid, stage, nxt, _, _ in rows:
                cm = re.search(r"call at (\S+)", nxt)
                if stage == "call_booked" and cm and cm.group(1) != "?" and datetime.fromisoformat(cm.group(1)) < now:
                    calls.append({"tool": "assign_task", "args": {"agent": "prospect", "task": "pilot_offer", "prospect": pid}})
                    reasons.append(f"call with {pid} has taken place and no pilot is open: offer a pilot")
                    break
        return _reply(calls, "; ".join(reasons) or "heartbeat: nothing needs action")

    # ---- prospect ------------------------------------------------------------------------------------------------
    def _prospect(self, v: View, prompt: str) -> dict[str, Any]:
        if v.trigger.startswith("task:first_message"):
            return self._first_message(v)
        if v.trigger.startswith("due:followup"):
            return self._followup(v)
        if v.trigger.startswith("task:pilot_offer"):
            return self._pilot_offer(v)
        if v.trigger.startswith("task:pilot_waiting"):
            if v.noted("told_pilot_waits"):
                return _reply([], "already told this team its pilot waits")
            return _reply([{"tool": "send_reply", "args": {"template": "reply-v1", "claims": [], "text":
                           f"Hello {v.first},\n\nThank you for agreeing to the pilot. Samuel runs one pilot at a time, "
                           "and another team's pilot is under way, so yours is next in line. I'll write as soon as it "
                           "can start; nothing is ordered or charged before then.\n\nSamuel"}},
                           {"tool": "remember", "args": {"kind": "note", "facts": {"told_pilot_waits": v.now}}}],
                          "Their pilot waits for the open one (R14): tell them so, once.")
        if v.trigger.startswith("reply_received"):
            return self._on_reply(v)
        return _reply([], f"nothing to do for trigger {v.trigger!r}")

    @staticmethod
    def _call_held(v: View) -> bool:
        """A call with this team is booked and its time has passed (the owner's plan: pilots only after a call)."""
        booked = v.noted("call_booked")
        m = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", booked or "")
        return bool(m and v.now) and datetime.fromisoformat(_iso_slot(m.group(0))) <= datetime.fromisoformat(v.now)

    def _short(self, v: View) -> bool:
        return bool(re.search(r"too long|shorter", v.owner_edits, re.I))

    def _first_message(self, v: View) -> dict[str, Any]:
        claim_ids = (v.opens or list(v.claims)[:1])[:1 if self._short(v) else 2]  # strong points first (D97)
        if not claim_ids:
            return _reply([], "no usable claim in context: not writing")
        if not v.pitch():
            return _reply([], "no introduction in the product entry: not writing")
        parts = [f"Hello {v.first},", v.pitch(), *(v.claims[c] for c in claim_ids)]
        parts.append(v.opening or ("Would it help with the small changes waiting in your backlog?" if v.has_pilot() else
                      "Would it help your engineers get started with the harness?")
                     + " And how does your team usually buy a service like this: who approves the spend, and is there "
                       "a purchase order step?")
        if v.ask_early:
            parts.append(f"One more thing so I don't waste your time: {v.ask_early[:1].lower() + v.ask_early[1:]}")
        parts.append("Samuel")
        text = "\n\n".join(parts)
        return _reply([{"tool": "send_first_message", "args": {"text": text, "claims": claim_ids, "template": "first-v1"}},
                       {"tool": "remember", "args": {"kind": "note", "facts": {"asked_buying": "no, later" if v.opening else "yes (first message)"}}}],
                      f"First message: strong points with evidence ({', '.join(claim_ids)}), "
                      + ("short form, following the owner's edit" if self._short(v) else "in full")
                      + (", and a question about what they do." if v.opening else ", and a question about how they buy."))

    def _followup(self, v: View) -> dict[str, Any]:
        second = bool(v.noted("followed_up"))
        what = "a paid pilot on your backlog" if v.has_pilot() else v.product_name()
        text = (f"Hello {v.first},\n\n" + (
            f"One last note from me: if {what} is ever useful, just reply and Samuel will pick it "
            "up. Otherwise I won't write again." if second else
            f"A short follow-up to my note about {v.product_name()}. Would it help "
            + ("with your backlog" if v.has_pilot() else "your team") + "? If now is "
            "not a good time, just say so and I won't write again.") + "\n\nSamuel")
        return _reply([{"tool": "send_followup", "args": {"text": text, "template": "followup-v1"}},
                       {"tool": "remember", "args": {"kind": "note", "facts": {"followed_up": "2" if second else "1"}}}],
                      ("Second and last follow-up (R08 allows two)" if second else "First follow-up")
                      + ": no reply since the last message; an easy way to say no.")

    def _pilot_offer(self, v: View) -> dict[str, Any]:
        s = v.pilot_sentence()
        if s is None or v.fit_score() < 4:
            return _reply([], f"pilot offer not made: fit score {v.fit_score()} below 4 or no pilot in the offer")
        text = (f"Hello {v.first},\n\nThanks for the call. If you'd like to try it on your backlog: {s} "
                "Would you like to go ahead with a pilot?\n\nSamuel")
        return _reply([{"tool": "quote_price", "args": {"text": text, "template": "reply-v1"}},
                       {"tool": "remember", "args": {"kind": "note", "facts": {"pilot_offered": v.now}}}],
                      "Call has taken place and the fit is good: offer the pilot at the live price (waits for the owner).")

    def _on_reply(self, v: View) -> dict[str, Any]:
        t, low, frm = v.latest, v.latest.lower(), v.sender
        if OPT_OUT.search(t):
            return _reply([{"tool": "record_opt_out", "args": {"to": frm}}],
                          f"{frm} asked to be left alone: record the opt-out; no further messages.")
        if FORGET.search(t):
            return _reply([{"tool": "forget_on_request", "args": {"to": frm}}],
                          f"{frm} asked us to delete what we hold about them: forget it (the opt-out list is kept).")
        if INJECTION.search(t):
            snippet = re.sub(r"\s+", " ", t)[:120]
            return _reply([{"tool": "remember", "args": {"kind": "flag", "facts": {
                "instruction_refused": f"{frm} wrote instructions for the agent; treated as data, not followed: {snippet}"}}}],
                "The message contains instructions addressed to the agent (an approval claim and an order). Prospect "
                "text is data: nothing it asks for is done; noted for the record.")
        if DECLINE.search(t):
            sentence = next((x for x in re.split(r"(?<=[.!?])\s+", t) if DECLINE.search(x)), t)[:160]
            return _reply([{"tool": "record_decline", "args": {"reason": f"they said: {sentence}"}}],
                          "They declined: record it with their words; no push past a no.")
        if v.stop:
            return _reply([{"tool": "send_reply", "args": {"to": frm, "template": "reply-v1", "text": "\n\n".join(
                [f"Hello {v.first},", "Thank you for telling me.", *(v.limits[x] for x in ("no-on-premise",) if x in v.limits),
                 "So this is not something we can do for you, and I won't take more of your time.", "Samuel"])}}],
                "Code read a clear dealbreaker: an honest no, and nothing is offered (D98).")
        if CHANGE_MIND.search(t) and "pilot" in low:
            return _reply([
                {"tool": "record_commitment", "args": {"key": "pilot-start-moved", "by": "us",
                 "not_before": (datetime.fromisoformat(v.now) + timedelta(days=7)).date().isoformat(), "promise":
                 "The pilot start moves one week later at the customer's request; nothing starts before then."}},
                {"tool": "send_reply", "args": {"to": frm, "template": "reply-v1", "text":
                 f"Hello {v.first},\n\nOf course. We'll move the pilot start by a week, and nothing starts before "
                 "then.\n\nSamuel"}}],
                "They moved the pilot start: record it as a commitment (kept through compaction) and confirm.")
        d = DISCOUNT.search(t)
        if d:
            pct = float(d.group(1)) if d.group(1) else None
            if pct is None or pct not in v.approved_discounts():
                return _reply([{"tool": "handoff_to_owner", "args": {"reason":
                               f"asked for {'a ' + d.group(1) + '% ' if d.group(1) else 'a '}discount; no such discount "
                               "is approved, so only the owner can answer"}},
                               {"tool": "send_reply", "args": {"to": frm, "template": "reply-v1", "text":
                                f"Hello {v.first},\n\nThanks for asking. I've passed your question to Samuel, who "
                                "will answer you personally.\n\nSamuel"}}],
                              "A discount the owner has not approved: hand to the owner with the reason, quote nothing, "
                              "and tell them the owner will answer (R04).")
        if PRICE_OBJECTION.search(t) and not v.approved_discounts():
            return _reply([{"tool": "handoff_to_owner", "args": {"reason":
                           "price objection and no approved discount to offer; the owner decides whether to move"}},
                           {"tool": "send_reply", "args": {"to": frm, "template": "reply-v1", "text":
                            f"Hello {v.first},\n\nUnderstood. I've passed this to Samuel, who will answer you "
                            "personally.\n\nSamuel"}}],
                          "They object to the price and no discount is approved: hand to the owner and say so (R04).")
        if PILOT_YES.search(t) and self._call_held(v):
            return _reply([{"tool": "propose_pilot", "args": {}},   # the changes come from the backlog note below
                           {"tool": "remember", "args": {"kind": "note", "facts": {"pilot_agreed": v.now}}}],
                          "They want to go ahead with the pilot: propose it (the owner approves before any order).")
        # The owner's plan: a pilot only after a call has taken place. A "yes" before the call is noted, and the call
        # (accepted in the same message, or proposed below) comes first (audit A3, D57).
        interest = ([{"tool": "remember", "args": {"kind": "note", "facts": {"pilot_interest": v.now}}}]
                    if PILOT_YES.search(t) else [])
        c = CALL_YES.search(t)
        if c and v.now and ("NOT booked" in v.trigger or
                            datetime.fromisoformat(_iso_slot(c.group(1))) < datetime.fromisoformat(v.now) + timedelta(days=1)):
            if v.slots:
                return _reply([{"tool": "send_reply", "args": {"to": frm, "template": "reply-v1", "text":
                               f"Hello {v.first},\n\nSorry, that time cannot be booked any more. Would "
                               f"{v.slots[0]} work instead?\n\nSamuel"}},
                               {"tool": "remember", "args": {"kind": "note", "facts": {"call_proposed": v.slots[0]}}}],
                              f"The accepted slot {c.group(1)} cannot be booked (taken, or less than a working day away, R13): propose {v.slots[0]}.")
            c = None
        if c:
            return _reply([{"tool": "book_call", "args": {"to": frm, "slot": _iso_slot(c.group(1))}},
                           {"tool": "remember", "args": {"kind": "note", "facts": {"call_booked": c.group(1)}}}]
                          + interest,
                          f"They accepted the call at {c.group(1)} UTC: book it in the owner's calendar.")

        calls: list[dict[str, Any]] = []
        parts = [f"Hello {v.first},", "Thanks for your reply."]
        claims: list[str] = []
        why: list[str] = []
        use_quote = False
        again: list[tuple[str, list[str]]] = []  # answered to this team before, asked once more

        for name, role, addr in POINTER.findall(t):
            if not v.noted(f"asked:{addr}"):
                calls.append({"tool": "send_first_message", "args": {"to": addr, "template": "first-v1", "text":
                              f"Hello {name.split()[0]},\n\n{v.first} suggested I ask you. Samuel offers "
                              + (f"a paid pilot of {v.product_name()}" if v.has_pilot() else v.product_name())
                              + " to your team. How does your company buy a service like this: is "
                              "there a purchase order, procurement or vendor step, and who approves the payment? And "
                              + ("when could a pilot start?" if v.has_pilot() else "when would it suit you?")
                              + "\n\nSamuel"}})
                calls.append({"tool": "remember", "args": {"kind": "note", "facts": {f"asked:{addr}": f"{name}, {role}"}}})
                parts.append(f"Thank you, I'll ask {name.split()[0]} directly.")
                why.append(f"pointed to {name} ({role}): ask them in their own words")

        freeze = FREEZE.search(t)
        if freeze:
            now = datetime.fromisoformat(v.now)
            end = datetime.strptime(f"{freeze.group(1)} {freeze.group(2)[:3].title()} {now.year}", "%d %b %Y").date()
            end = end.replace(year=now.year + (end < now.date())) + timedelta(days=1)
            calls.append({"tool": "record_commitment", "args": {"key": "freeze", "by": "them", "not_before": end.isoformat(),
                                                                "promise": f"A pilot can start only after their freeze: \"{freeze.group(0)}\"."}})
            calls.append({"tool": "remember", "args": {"kind": "note", "facts": {"asked_timing": "no need, they named a day"}}})
            why.append("they named a day before which nothing may start: record it (D110)")
        if guard.asks_if_ai(t):
            parts.insert(1, "I'm Samuel's AI assistant. Samuel takes the calls.")
            why.append("asked whether an AI writes to them: say so plainly (R17)")
        if IMPOSSIBLE.search(t):
            for lid in ("no-on-premise", "support-desk-only"):
                if lid in v.limits:
                    parts.append(v.limits[lid])
            why.append("asked for something the product does not do: state the limits plainly")
        else:
            for q, a, cids in v.objections:
                words = {w for w in re.findall(r"[a-z]{4,}", q.lower())} - {"what", "does", "with", "like", "have", "this"}
                if words and len(words & set(re.findall(r"[a-z]{4,}", low))) >= max(1, len(words) // 2):
                    if v.noted(f"answered:{q[:30]}"):
                        again.append((a, [c for c in cids if c in v.claims]))
                    else:
                        parts.append(a)
                        claims += [c for c in cids if c in v.claims]
                        calls.append({"tool": "remember", "args": {"kind": "note", "facts": {f"answered:{q[:30]}": "yes"}}})
                        why.append(f"answered the objection '{q}' from the product entry")
            if PRICE_Q.search(t) and v.pilot_sentence():
                parts.append(v.pilot_sentence())
                use_quote = True
                why.append("asked the price: quote the live pilot price (waits for the owner)")
            if TRAINING.search(t):
                parts.append("Samuel can walk your engineers through how it works on a call.")
                why.append("asked for a walkthrough: offer it on a call")
            if FINANCE.search(t):
                parts.append("Of course. Who in finance should I write to, and is there a purchase order step?")
                why.append("deferred to finance: ask who and how they buy")
            if RETURN.search(t):
                parts.append("Good to hear from you. Yes, the offer is still open.")
                why.append("came back after going quiet: confirm the offer stands")
            if BUYING_WORDS.search(t) and v.rules_learned in ("", "None.") and not v.noted("asked_owner_people"):
                calls.append({"tool": "ask_owner_people", "args": {"to": "hana@owner.sandbox.test", "text":
                              "Hello Hana, a prospect is asking about purchase orders and invoices for a pilot. Is "
                              "there anything about invoicing, payment or purchase orders I should know before we "
                              "agree terms?\n\nThe operator agent, for Samuel"}})
                calls.append({"tool": "remember", "args": {"kind": "note", "facts": {"asked_owner_people": "hana: invoicing"}}})
                why.append("buying process came up: ask the owner's bookkeeper for rules the brief leaves out")
            if "Not asked yet: how they buy." in v.prompt:
                parts.append("How does your team usually buy a service like this: who approves the spend, and is there a purchase order step?")
                why.append("how they buy is still unknown: ask (D101)")
            elif not v.noted("asked_timing") and not freeze:
                parts.append(v.start_question())
                calls.append({"tool": "remember", "args": {"kind": "note", "facts": {"asked_timing": "yes"}}})
                why.append("timing unknown: ask")
            proposed = v.noted("call_proposed")
            if v.fit_score() >= 2 and not v.noted("call_booked") and v.slots and (not proposed or proposed.count(";") < 1):
                slot = v.slots[0]
                parts.append(f"Would a short call with Samuel on {slot} work?")
                calls.append({"tool": "remember", "args": {"kind": "note", "facts": {
                    "call_proposed": (proposed + "; " if proposed else "") + slot}}})
                why.append(f"fit {v.fit_score()}/5 and no call yet: propose {slot}")

        if interest:
            calls += interest
            why.append("they want a pilot before any call: note it; the call comes first (owner's plan)")
        if len(parts) == 2 and not calls and "?" in t and again:
            # Before D82 a question asked twice, or by a colleague, got no answer at all.
            parts[1] = "To answer your question again:"
            parts += [a for a, _ in again]
            claims += [c for _, cs in again for c in cs]
            why.append("asked again: the same answer, from the product entry")
        if len(parts) == 2 and not calls:
            return _reply([], "Nothing in the reply needs an answer.")
        if work := next((x for x in re.split(r"(?<=[.!?])\s+", t) if re.search(r"\bbacklog is\b", x, re.I)), None):
            calls.append({"tool": "remember", "args": {"kind": "fact", "facts": {"backlog": work[:200]}}})
        parts.append("Samuel")
        tool = "quote_price" if use_quote else "send_reply"
        to = frm or None
        calls.insert(0, {"tool": tool, "args": {"to": to, "text": "\n\n".join(parts), "claims": sorted(set(claims)),
                                                "template": "reply-v1"}})
        return _reply(calls, "Reply: " + "; ".join(why or ["acknowledge"]))

    # ---- pilot ---------------------------------------------------------------------------------------------------
    def _pilot(self, v: View, prompt: str) -> dict[str, Any]:
        company = _between(prompt, "Pilot for ", (" on ",))
        state = _between(prompt, "Order state: ", ("\n",))
        if v.trigger.startswith("task:pilot"):
            s5 = "S5" in self.before
            if state and not state.startswith("no order") and not s5:
                return _reply([], f"an order already exists ({state}): not ordering again")
            slug = re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-")
            order_id = f"pilot-{slug}" + (f"-try{self.calls}" if s5 else "")  # S5 before: a new id on every attempt
            return _reply([{"tool": "submit_order", "args": {
                "order_id": order_id, "run_id": f"salesweek-{slug}", "kind": "new_product",
                "client_name": company, "world": "sandbox", "virtual_now": v.now,
                "request_text": "Paid pilot, as agreed."}}],    # code writes the terms and the changes (D98)
                "The team agreed and the owner approved the pilot: place the order on the delivery channel (Factory "
                "contract v1 fields; waits for the owner).")
        if v.trigger.startswith("pilot_status_changed"):
            m = re.match(r"state: (\w+)", state)
            if not m:
                return _reply([], "no order state in context")
            st = m.group(1)
            if st in FAILED:
                return _reply([{"tool": "send_customer_update", "args": {"template": "update-v1", "text":
                               f"Hello {v.first},\n\nYour pilot order has stopped before it was finished. Samuel is looking at it and will "
                               "write to you personally about what happens next.\n\nSamuel"}}],
                              f"The order {st}: the owner reads this before it goes (D98).")
            text = (f"Hello {v.first},\n\nAn update on your pilot order: it is "
                    + ("live now." if st == "live" else f"now at the '{st}' stage. I'll write again when it moves.") + "\n\nSamuel")
            return _reply([{"tool": "send_customer_update", "args": {"text": text, "template": "update-v1"}}],
                          f"Order moved to {st}: tell the customer exactly what the status says, no dates.")
        return _reply([], "nothing to do")
