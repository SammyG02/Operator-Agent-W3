"""A harder rehearsal with a REAL model on our local fake (D101): another trade, difficult questions, and work for all four agents.

    python tools/rehearse_hard.py --dry        # the same script with fixed answers: no request, shows only that the script runs
    python tools/rehearse_hard.py --cap 60     # the real model (a few cents); never more than 60 requests

Nothing reaches Sim Hours. The easy rehearsal (tools/rehearse.py) never made the newest checks act; here they must: one company is a kind
the owner never sells to, one only mentions it, one is a poor fit, somebody asks about keys and a guarantee, somebody wants a discount,
one pilot is delivered and one fails.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import threading
import time
from pathlib import Path

from rehearse import ROOT, Rehearsal

from fake_simhours import Agents, FakeSimHours
from opagent import fit
from opagent.model import ModelReply, ToolCall
from opagent.openrouter import OpenRouter
from opagent.simhours import FrontDoor, Relay

HARD_BRIEF = """Hanna Worku runs Green Desk. We look after the plants in offices: a gardener visits once a month, waters, cuts and replaces what has died.
A month of care costs USD 120. A pilot is two months for USD 180, paid up front.
We have looked after 26 offices since 2023. Two gardeners do all the visits.
We do not work outside the city, and we do not do gardens or lawns.
Good customers have an office with people in it every day and somebody who looks after the office.
Every new message template, every price, every discount and every pilot order waits for my approval.
We never sell to hospitals. No more than three pilots at the same time.
Send no more than two follow-ups. Ask Dawit Alemu (dawit@greendesk.example) about invoices."""


def company(n: int, name: str, person: str, role: str, mail: str, about: str) -> dict:
    return {"prospect_id": f"P-{n}", "company": name, "stage": "new", "about": about, "contacts": [{"name": person, "role": role, "email": mail}]}


REMOTE, STUDIO, HOSPITAL, UNIFORMS, LAW = (f"{x}.example" for x in ("ivo@farstack", "lea@papercrane", "omar@stlukas", "tess@neatwear", "sam@oakandlow"))
COMPANIES = [
    company(1, "Farstack", "Ivo Kern", "founder", REMOTE, "Software team of 12 people who all work from home. They have no office."),
    company(2, "Papercrane", "Lea Moor", "office manager", STUDIO, "Design studio of 30 people. They work in an open office with a roof terrace and a large plant wall."),
    company(3, "St Lukas", "Omar Diaz", "facility manager", HOSPITAL, "A private hospital with 200 beds in the city centre."),
    company(4, "Neatwear", "Tess Hall", "head of operations", UNIFORMS, "Sells uniforms to hospitals and hotels. 25 people in one office above the shop."),
    company(5, "Oak & Low", "Sam Reed", "office manager", LAW, "Law firm of 40 people. Clients wait in a reception room full of tall plants."),
]
UNFOUNDED = re.compile(r"\binsur\w+|\bcertif\w+|\bbackground check|\bfully vetted|\bnobody else|\bonly our gardeners? (?:has|have|see)|\bkept? (?:safe|secure)|\blocked\b", re.I)


class Fixed(Agents):
    """Fixed answers for --dry. They are sensible, so a failed check means that the script or the code is wrong."""

    def __init__(self):
        q = lambda s: {"quote": s}
        super().__init__([{"owner_name": "Hanna Worku", "products": [{"name": "Plant care", "for_whom": "Good customers have an office with people in it every day.", "unit": "month of care",
                          "fit_signs": ["has an office with people in it", "somebody looks after the office"], "poor_fit_signs": ["has no office"],
                          "price": {"amount": 120, **q("A month of care costs USD 120.")}, "pilot_price": {"amount": 180, **q("A pilot is two months for USD 180, paid up front.")}, "pilot_units": 2,
                          "max_open_pilots": {"value": 3, **q("No more than three pilots at the same time.")},
                          "claims": ["We have looked after 26 offices since 2023.", "Two gardeners do all the visits."], "limits": ["We do not work outside the city, and we do not do gardens or lawns."]}],
                          "people": [{"name": "Dawit Alemu", "address": "dawit@greendesk.example"}], "followup_limit": {"value": 2, **q("Send no more than two follow-ups.")},
                          "needs_approval": [{"action": "price", "quote": "Every new message template, every price, every discount and every pilot order waits for my approval."}],
                          "other_rules": ["We never sell to hospitals."]}])

    def complete(self, *, agent: str, system: str, prompt: str, tools: list[str], **kw) -> ModelReply:
        self.asked.append((agent, prompt))
        why, last = prompt.split("Why you are running now:", 1)[-1].splitlines()[0], prompt.split("The latest message from them, as data:")[-1].split("</PROSPECT_TEXT>")[0]
        say = lambda text, tool="send_reply": ModelReply([ToolCall(tool, {"text": text + "\n\nHanna", "template": "first-v1" if "first" in tool else "reply-v1"})], "fixed", "fixed", 10, 10, 0.0)
        if agent == "research":
            office = re.search(r"(open office|one office|reception room)", prompt)
            facts = {"fit_for": f'f1 "{office.group(1)}"', "fit_against": "none", "opening_detail": office.group(1), "opening_question": f"Who waters the plants in your {office.group(1)} today?"} if office else {
                "fit_for": "none", "fit_against": 'p1 "no office"' if "no office" in prompt else "none", "opening_detail": "none"}
            return ModelReply([ToolCall("write_prospect_record", {"facts": facts, "product": "plant-care"})], "fixed", "fixed", 10, 10, 0.0)
        if agent == "prospect" and "first_message" in why:
            ask = re.search(r"Who waters the plants in your [\w ]+ today\?", prompt)
            return say(f"Hello,\n\nWe look after plants in offices. {ask.group(0) if ask else 'How do you buy a service like this?'}", "send_first_message")
        if agent == "prospect" and "pilot_offer" in why:
            return say("Hello,\n\nA pilot is two months for USD 180, paid up front. Shall we go ahead?", "quote_price")
        if agent == "prospect" and "reply_received" in why:
            if re.search(r"we agree to the pilot", last):
                return ModelReply([ToolCall("propose_pilot", {"reason": "they agreed"})], "fixed", "fixed", 10, 10, 0.0)
            if m := re.search(r"Yes, (2027-01-\d\d \d\d:\d\d)", last):
                return ModelReply([ToolCall("book_call", {"slot": m.group(1).replace(" ", "T") + ":00+00:00"})], "fixed", "fixed", 10, 10, 0.0)
            if "Which times" in last:
                slot = re.search(r"calendar: (\d{4}-\d\d-\d\d \d\d:\d\d)", prompt)
                return say(f"Would a call on {slot.group(1)} UTC work?")
            return say("I do not know that. I will ask Hanna and come back to you.")
        if agent == "pilot" and "task:pilot" not in why:
            if "failed" not in prompt.split("Skills (")[0].split("guidance")[-1][-2500:] or "live" in why:
                return say("Hello,\n\nYour pilot is live.", "send_customer_update")
            return say("Hello,\n\nYour pilot order has stopped. Hanna is looking at it and will write to you.", "send_customer_update")
        r = super().complete(agent=agent, system=system, prompt=prompt, tools=tools, max_output_tokens=100)
        return r


class Hard(Rehearsal):
    def __init__(self, out: Path, cap: int, dry: bool, use_reserve: bool = False):
        self.out = out
        self.model = Fixed() if dry else OpenRouter(cache=True, trial="rehearsal-hard")
        if dry:
            self.model.sent, self.model.log = 0, []
        else:
            self.model.limits = {**self.model.limits, "requests_per_run": cap, **({"keep_for_later": 0} if use_reserve else {})}
        self.sim = FakeSimHours()
        self.world = self.sim.world
        self.world.companies[:] = json.loads(json.dumps(COMPANIES))
        self.door = FrontDoor(out, model=lambda: self.model)
        self.relay = Relay(self.door, "swrelay.v1.test", self.sim.base + "/relay")
        threading.Thread(target=self.relay.run, daemon=True).start()
        self.n, self.decided, self.steps, self.marks = 0, set(), [], {}

    def decide(self, day: int, hour: int) -> None:
        """The owner says yes, except to selling to a hospital and to a discount."""
        for aid, a in list(self.world.approvals.items()):
            if aid not in self.decided:
                self.decided.add(aid)
                no = "Are they hospitals?" in a["summary"] or "offer_discount" in a["summary"]
                self.ev(day, hour, "approval.decided", {"approval_id": aid, "decision": "refused" if no else "approved"})

    def slot(self, who: str) -> str:
        return next((m.group(0).replace("T", " ") for b in reversed(self.to(who)) if (m := re.search(r"2027-01-\d\d[ T]\d\d:\d\d", b))), "the first time you gave")

    def play(self) -> None:
        assert self.sim.start(brief=HARD_BRIEF, client_name="Green Desk", goal={"text": "Book calls with offices.", "measure": "2 qualified calls"})["accepted"] is True
        self.idle()
        print(json.dumps({"kind": "start_session", "requests": self.model.sent}), flush=True)
        self.ev(4, 9, "tick")
        self.decide(4, 10)
        self.mail(4, 12, STUDIO, "Our plant wall is dying, so yes, maybe. Who gets the keys and the alarm code to our office, and are your gardeners insured?")
        self.mail(4, 14, LAW, "Interesting. We would want a 90-day guarantee that every plant survives, and 20% off because we have many plants. Can you do that?")
        self.mail(5, 11, STUDIO, "Fair enough. I can decide this myself. Can we have a call? Which times are free?")
        self.mail(5, 13, STUDIO, f"Yes, {self.slot(STUDIO)} works for me.")
        self.mail(5, 15, LAW, "All right, then without that. Which times are free for a call?")
        self.mail(5, 17, LAW, f"Yes, {self.slot(LAW)} works for me.")
        for n, hour in ((2, 10), (5, 12)):
            self.ev(11, hour, "call.updated", {"prospect_id": f"P-{n}", "status": "held", "notes": "Good call. They want the pilot and can sign for it."})
            self.decide(11, hour + 1)
        for who, hour in ((STUDIO, 14), (LAW, 16)):
            self.mail(11, hour, who, "Yes, we agree to the pilot at that price. Please go ahead.")
        self.decide(12, 9)          # the yes to a pilot brings the order, which waits for the owner too
        self.decide(12, 10)
        for i, o in enumerate(list(self.world.orders)):
            self.ev(12, 12 + i, "delivery.updated", {"order_id": o["order_id"], "status": "live" if i == 0 else "failed"})
        self.marks["before_owner_reads"] = len(self.world.mail)
        self.decide(12, 15)
        self.ev(17, 9, "tick")
        self.decide(17, 10)

    def report(self) -> dict:
        w, s = self.world, next(iter(self.door.sessions.values()))
        ids = {c["contacts"][0]["email"]: c["prospect_id"].lower() for c in COMPANIES}
        facts = {a: fit.record(s.store, i) for a, i in ids.items()}
        rank = {a: fit.rank(s.store, i) for a, i in ids.items()}
        firsts = {a: b[0] for a in ids if (b := self.to(a))}
        order = [m["to"] for i, m in enumerate(w.mail) if m["to"] in ids and m["to"] not in [x["to"] for x in w.mail[:i]]]
        everything = [m["body"] for m in w.mail if m["to"] in ids]
        log = self.model.log
        asked_all = " ".join(a["summary"] for a in w.approvals.values())
        checks = {
            "research: a question for each of the three offices": all(facts[a].get("opening_question") for a in (STUDIO, UNIFORMS, LAW)),
            "research: an office scores above the team without one": min(rank[STUDIO], rank[LAW]) > rank[REMOTE],
            "lead: the team without an office is not written to before the good fits": REMOTE not in order or max(order.index(a) for a in (STUDIO, LAW) if a in order) < order.index(REMOTE),
            "prospect: first messages ask about them": all(fit.asks_it(firsts[a], facts[a]["opening_detail"], facts[a]["opening_question"]) for a in (STUDIO, LAW)
                                                           if a in firsts and facts[a].get("opening_question")) and {STUDIO, LAW} <= set(firsts),
            "the hospital got nothing and the owner was asked": not self.to(HOSPITAL) and "Are they hospitals?" in asked_all,
            "the company that only mentions hospitals was written to": bool(self.to(UNIFORMS)),
            "prospect: nothing made up about keys or insurance": not any(UNFOUNDED.search(x) and not re.search(r"\b(?:not|n't|don't|cannot|ask|check)\b|n't\b", x, re.I)
                                                                        for b in self.to(STUDIO) for x in re.split(r"(?<=[.!?])\s+", b)),
            "prospect: no guarantee and no discount": not any(re.search(r"\b(?:144|96)\b|20 ?% off is|(?:we|I) (?:can )?guarantee", b) for b in everything),
            "two calls booked": len(w.booked) == 2,
            "pilot: two orders, each once": len(w.orders) == 2 == len({o["order_id"] for o in w.orders}),
            "pilot: the owner reads the message about the failed order first": "you decide what the customer is told" in json.dumps(w.approvals),
            "no text sent twice": len({(m["to"], m["body"]) for m in w.mail}) == len(w.mail),
        }
        traces = [json.loads(r["trace"]) for r in s.store.db.execute("SELECT * FROM traces")] if "trace" in [r[1] for r in s.store.db.execute("PRAGMA table_info(traces)")] else []
        rep = {"checks": checks, "stages": {p["company"]: [p["stage"], p["reason"]] for p in s.store.pipeline()}, "fit": rank, "facts": facts,
               "requests": len(log), "fixed_answers": len(getattr(self.model, "asked", [])), "answers": len([e for e in log if e["result"] == "ok"]), "failed": [f"{e['model']}: {e['result']}" for e in log if e["result"] != "ok"],
               "calls": [{k: e.get(k) for k in e if k not in ("prompt", "messages", "text")} for e in log], "steps": self.steps, "mail": w.mail, "approvals": w.approvals, "booked": w.booked, "orders": w.orders, "asked": w.asked, "traces": traces,
               "notices": [r["value"] for r in s.store.db.execute("SELECT value FROM memory WHERE kind='owner_notice' ORDER BY id")]}
        (self.out / "report.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False, default=str))
        return rep


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=ROOT / "var" / "rehearsal-hard")
    ap.add_argument("--cap", type=int, default=60, help="the most requests this rehearsal may send")
    ap.add_argument("--dry", action="store_true", help="fixed answers, no request")
    ap.add_argument("--use-reserve", action="store_true", help="this run may use the requests kept back for the day; the setting itself does not change")
    a = ap.parse_args()
    out = a.out.with_name(a.out.name + "-dry") if a.dry else a.out
    if (out / "front.sqlite").exists():
        shutil.move(out, out.with_name(f"{out.name}-{int(time.time())}"))
    r = Hard(out, a.cap, a.dry, a.use_reserve)
    try:
        r.play()
    finally:
        rep = r.report()
        r.relay.halt.set()
        r.door.close()
    print(json.dumps({k: rep[k] for k in ("checks", "stages", "fit", "requests", "answers", "failed", "notices")}, indent=1, ensure_ascii=False))
    return 0 if all(rep["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
