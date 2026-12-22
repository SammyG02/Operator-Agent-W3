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

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from .context import Assembler, ContextTooLarge, Request
from .memory import Memory
from .model import Model, ToolCall
from .outbox import Outbox, make_key
from .policy import Action, Decision, Policy, action_fingerprint
from .registry import Registry
from .store import Store

# Which service carries out each external tool. Everything else is handled inside the system.
OUTBOX_KIND = {
    "send_first_message": "send_message", "send_reply": "send_message", "send_followup": "send_message",
    "send_customer_update": "send_message", "quote_price": "send_message", "offer_discount": "send_message",
    "ask_owner_people": "send_message",
    "book_call": "book_call", "book_training_session": "book_call",
    "submit_order": "submit_order",
}
# Tools that, when the step was started by a prospect's message, count as asked for by that message (D4, S2).
SENSITIVE = {"offer_discount", "quote_price", "submit_order", "book_training_session", "propose_pilot"}


def _iso(t: datetime) -> str:
    return t.isoformat()


class Executor:
    def __init__(self, registry: Registry, store: Store, memory: Memory, assembler: Assembler, policy: Policy,
                 outbox: Outbox, model: Model, *, start: datetime):
        self.reg = registry
        self.store = store
        self.mem = memory
        self.ctx = assembler
        self.policy = policy
        self.outbox = outbox
        self.model = model
        self.start = start  # day 1 of the owner's goal horizon

    # ---- events ------------------------------------------------------------------------------------------------
    def receive(self, event_id: str, type_: str, at: datetime, data: dict[str, Any], received_at: datetime) -> bool:
        """Store an incoming event. A duplicate (same id) is counted and ignored."""
        new = self.store.add_event(event_id, type_, _iso(at), data, _iso(received_at))
        if new and type_ == "reply_received":
            self.store.record_message("in", data["from"], _iso(at), data.get("text", ""),
                                      prospect_id=data.get("prospect"))
        return new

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

    def run_pending(self, now: datetime) -> list[dict[str, Any]]:
        """Process every event due by now. With the kill switch on, nothing is processed and nothing changes."""
        if self.store.killed():
            return []
        done = []
        for ev in self.store.pending_events(_iso(now)):
            data = json.loads(ev["data"])
            if ev["type"] == "owner_decision":
                done.append(self.apply_owner_decision(ev["id"], data, now))
            elif ev["type"] == "approval_retry":
                done.append(self.retry_approved(ev["id"], data, now))
            elif ev["type"] == "owner_people_reply":
                done.append(self.apply_owner_people_reply(ev["id"], data, now))
            for agent in self.route(ev["type"], data):
                if self.store.killed():
                    return done
                done.append(self.step(agent, ev["id"], ev["type"], data, now))
            if self.store.killed():
                return done
            self.store.event_done(ev["id"])
        return done

    # ---- one agent step ----------------------------------------------------------------------------------------
    def step(self, agent_id: str, event_id: str, event_type: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        prospect = data.get("prospect")
        step_id = f"{event_id}:{agent_id}:{prospect or '-'}"
        row = self.store.step_start(step_id, event_id, agent_id, prospect, _iso(now))
        trace: dict[str, Any] = {"step_id": step_id, "trigger": {"event": event_id, "type": event_type},
                                 "agent_id": agent_id, "resumed": row["runs"] > 1, "actions": []}
        if row["state"] == "done":
            return {**trace, "outcome": "already done"}

        agent = self.reg.agents[agent_id]
        trace["agent"] = agent.ref
        product = data.get("product") or (self.store.prospect(prospect)["product"] if prospect and self.store.prospect(prospect) else None)
        day = max(1, (now.date() - self.start.date()).days + 1)
        extra = {"day": day, "horizon_days": next(iter(self.reg.owners.values())).data["goal"]["horizon_days"],
                 "trigger": self._trigger_line(event_type, data), "now": _iso(now),
                 **self._person(prospect), **data.get("extra", {})}
        req = Request(agent=agent_id, product=product, prospect=prospect,
                      event={"id": event_id, "text": data.get("text", "")},
                      last_step_at=self.store.last_step_at(agent_id), extra=extra)
        try:
            context = self.ctx.build(req)
        except (ContextTooLarge, KeyError) as exc:
            return self._finish(step_id, now, trace, "stopped", f"context: {exc}")
        trace["context"] = context.trace()

        cap = agent.data["model"]["cost_cap_usd_per_day"]
        spent = self.store.spend_today(agent_id, now.date().isoformat())
        if spent >= cap:
            return self._finish(step_id, now, trace, "stopped", f"daily cost cap reached ({spent:.4f} of {cap} USD)")

        tools = sorted(agent.data["tools"])
        reply = self.model.complete(agent=agent_id, system=agent.data["role"], prompt=context.prompt, tools=tools,
                                    max_output_tokens=agent.data["model"]["max_output_tokens"])
        trace["model"] = {"name": reply.model, "profile": agent.data["model"]["profile"], "tokens_in": reply.tokens_in,
                          "tokens_out": reply.tokens_out, "cost_usd": reply.cost_usd}
        trace["reason"] = reply.reason

        for n, call in enumerate(reply.calls[: agent.data["model"]["max_turns"] * 3]):
            trace["actions"].append(self._act(agent_id, call, n, step_id, event_id, event_type, data, product,
                                              prospect, context.refs, now))
        return self._finish(step_id, now, trace, "done", None)

    @staticmethod
    def _trigger_line(event_type: str, data: dict[str, Any]) -> str:
        """Why this step runs, in one line: the event type, its due/task name, and who wrote (an address, not text)."""
        t = event_type
        if data.get("due"):
            t += f":{data['due']}"
        if data.get("task"):
            t += f":{data['task']}"
        if data.get("from"):
            t += f" from {data['from']}"
        return t

    def _person(self, prospect: str | None) -> dict[str, Any]:
        if not prospect:
            return {}
        p = self.store.prospect(prospect)
        if p is None:
            return {}
        return {"company_name": p["company"], "person_name": p["contact"], "person_role": "",
                "voice": next(iter(self.reg.owners.values())).data["voice"]}

    def _finish(self, step_id: str, now: datetime, trace: dict[str, Any], state: str, why: str | None) -> dict[str, Any]:
        trace["outcome"] = state if why is None else f"{state}: {why}"
        self.store.add_trace(step_id, _iso(now), trace)
        self.store.step_end(step_id, _iso(now), state)
        return trace

    # ---- one action --------------------------------------------------------------------------------------------
    def _act(self, agent_id: str, call: ToolCall, n: int, step_id: str, event_id: str, event_type: str,
             data: dict[str, Any], product: str | None, prospect: str | None, refs: list[str], now: datetime) -> dict[str, Any]:
        a = call.args
        p = self.store.prospect(prospect) if prospect else None
        action = Action(
            tool=call.tool, agent=agent_id, product=product, prospect=prospect,
            to=a.get("to") or (p["contact"] if p else None), to_timezone=(p["timezone"] if p else "UTC"),
            text=a.get("text", ""), claims=list(a.get("claims", [])), template=a.get("template"),
            source_is_prospect_text=(event_type == "reply_received" and call.tool in SENSITIVE),
            extra={k: v for k, v in a.items() if k not in ("to", "text", "claims", "template")},
        )
        decision = self.policy.decide(action, now)
        record: dict[str, Any] = {"tool": call.tool, "args": a, "tier": decision.tier, "reasons": decision.reasons,
                                  "rules": decision.rules, "deferred": decision.deferred}

        if decision.tier == "never":
            if decision.deferred and prospect:
                due = now + timedelta(hours=1)
                # The same event again, an hour later: a deferred reply is retried as a reply, not as a follow-up.
                self.store.add_event(f"{event_id}:retry:{call.tool}", event_type, _iso(due),
                                     {**data, "retry_of": event_id}, _iso(now))
                record["outcome"] = f"deferred to {due.isoformat()}"
            else:
                record["outcome"] = "refused"
            return record

        if decision.tier == "wait_for_approval":
            ap_id = f"ap:{step_id}:{n}"
            created = self.store.add_approval(ap_id, action_fingerprint(action), refs + decision.refs,
                                              decision.reasons, _iso(now), proposal=asdict(action))
            record["outcome"] = f"waiting for the owner ({ap_id})" if created else f"already waiting ({ap_id})"
            record["approval"] = ap_id
            return record

        record["outcome"] = self._carry_out(action, decision, make_key_for(action, event_id, n), now, source=event_id,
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
            payload = {"to": action.to, "text": action.text, "claims": action.claims, "refs": decision.refs, **a}
            out = self.outbox.run(kind, key, action.to or pr or "-", payload, at,
                                  lambda: self._still_allowed(action, now))
            if out.status == "done" and kind == "send_message":
                self.store.record_message("out", action.to, at, action.text, prospect_id=pr, outbox_key=key,
                                          refs=decision.refs)
                if pr and self.store.prospect(pr) and self.store.prospect(pr)["stage"] in ("new", "researched"):
                    self.store.set_stage(pr, "contacted", at)
            if out.status == "done" and t == "book_call" and pr:
                self.store.set_stage(pr, "call_booked", at, next_step=f"call at {a.get('slot', '?')}")
            if out.status == "done" and t == "submit_order" and pr:
                self.store.set_stage(pr, "pilot_ordered", at, next_step="poll order_status")
            return f"{out.status}: {out.note}" if out.note else out.status

        if t == "record_opt_out":
            addr = action.to
            self.store.add_opt_out(addr, at, source)
            self.mem.write("prospect", pr or addr, "preference", "contact", "asked to be left alone",
                           source=source, source_kind="prospect_text", at=at)
            if pr:
                self.store.set_stage(pr, "opted_out", at, reason=f"asked to be left alone ({source})")
            return "opt-out recorded"
        if t in ("remember", "write_prospect_record"):
            facts = a.get("facts", {})
            for key_, value in facts.items():
                self.mem.write("prospect", pr, a.get("kind", "fact"), key_, str(value), source=source,
                               source_kind=source_kind, at=at)
            if t == "write_prospect_record" and pr and self.store.prospect(pr):
                if a.get("product"):
                    self.store.set_product(pr, a["product"], at)
                self.store.set_stage(pr, "researched", at)
            return f"remembered {sorted(facts)}"
        if t == "record_commitment":
            e = self.mem.commit(pr, a["key"], a["promise"], by=a.get("by", "us"), source=source, at=at)
            return f"commitment {e.id} open"
        if t == "record_decline":
            self.store.set_stage(pr, "declined", at, reason=a.get("reason") or "the prospect declined")
            self.mem.write("prospect", pr, "decision", "declined", a.get("reason") or "declined", source=source,
                           source_kind=source_kind, at=at)
            return "decline recorded"
        if t == "handoff_to_owner":
            self.store.set_stage(pr, "handed_to_owner", at, reason=a.get("reason") or "no reason given")
            return "handed to the owner"
        if t == "propose_pilot":
            self.store.set_stage(pr, "pilot_proposed", at, next_step="pilot agent prepares the order")
            self.store.add_event(f"task:pilot:pilot:{pr}", "task", at,
                                 {"task": "pilot", "agent": "pilot", "prospect": pr, "product": action.product}, at)
            return "pilot proposed; pilot agent tasked"
        if t == "assign_task":
            # A fixed id per (agent, task, prospect): the same task assigned on two heartbeats runs once.
            self.store.add_event(f"task:{a.get('agent')}:{a.get('task', '')}:{a.get('prospect')}", "task", at,
                                 {"task": a.get("task", ""), "agent": a.get("agent"), "prospect": a.get("prospect"),
                                  "product": a.get("product")}, at)
            return f"task for {a.get('agent')}"
        if t in ("update_plan", "write_forecast", "write_owner_report"):
            k = {"update_plan": "plan", "write_forecast": "forecast", "write_owner_report": "owner_report"}[t]
            self.mem.write("work", "business", k, a.get("key", k), action.text or json.dumps(a), source=source,
                           source_kind="agent", at=at)
            return f"{k} written"
        if t in ("draft_message", "read_pipeline", "request_owner_decision", "search_companies",
                 "read_company_profile", "order_status"):
            return "noted"
        return "no handler"

    def _still_allowed(self, action: Action, now: datetime) -> tuple[bool, str]:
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
        elif ap["state"] != "waiting":
            trace["outcome"] = f"approval already {ap['state']}"  # a duplicate decision changes nothing
        else:
            self.store.decide_approval(ap_id, approved, _iso(now), data.get("by", "owner"), data.get("note", ""))
            proposal = json.loads(ap["proposal"])
            if not approved:
                self.mem.write("business", "business", "owner_edit", proposal["tool"],
                               f"refused: {data.get('note') or 'no reason given'} (draft: {proposal.get('text', '')[:200]})",
                               source=ap_id, source_kind="owner", at=_iso(now))
                trace["outcome"] = "refused by the owner; lesson recorded"
            else:
                trace["actions"].append(self._run_approved(ap_id, proposal, event_id, now))
                trace["outcome"] = "approved"
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace

    def _run_approved(self, ap_id: str, proposal: dict[str, Any], event_id: str, now: datetime) -> dict[str, Any]:
        """Carry out exactly the approved action after a fresh policy check (D15). If only timing stops it (quiet
        hours, spacing), it is retried an hour later under the same key; any other refusal marks it stale (S1)."""
        action = Action(**{**proposal, "follows_owner_approval": ap_id})
        decision = self.policy.decide(action, now)
        rec = {"tool": action.tool, "tier": decision.tier, "reasons": decision.reasons, "approval": ap_id}
        if decision.allowed_now:
            rec["outcome"] = self._carry_out(action, decision, make_key(OUTBOX_KIND.get(action.tool, action.tool),
                                             action.prospect or "-", f"approval:{ap_id}"), now,
                                             source=ap_id, source_kind="owner")
        elif decision.deferred:
            due = now + timedelta(hours=1)
            self.store.add_event(f"{event_id}:retry", "approval_retry", _iso(due), {"approval": ap_id}, _iso(now))
            rec["outcome"] = f"approved but deferred by timing to {due.isoformat()}"
        else:
            self.store.mark_approval_stale(ap_id, _iso(now), "; ".join(decision.reasons))
            rec["outcome"] = "not carried out: the re-check refused it; marked stale for the owner"
        return rec

    def retry_approved(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        ap_id = data["approval"]
        trace: dict[str, Any] = {"step_id": f"{event_id}:owner", "trigger": {"event": event_id, "type": "approval_retry"},
                                 "agent_id": "owner", "actions": []}
        ap = self.store.approval(ap_id)
        if ap is None or ap["state"] != "approved":
            trace["outcome"] = f"approval {ap_id} is {'unknown' if ap is None else ap['state']}; nothing to retry"
        else:
            trace["actions"].append(self._run_approved(ap_id, json.loads(ap["proposal"]), event_id, now))
            trace["outcome"] = "retried"
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace

    def apply_owner_people_reply(self, event_id: str, data: dict[str, Any], now: datetime) -> dict[str, Any]:
        """An answer from one of the owner's own people (a rule the brief left out). It is the business's word, so it
        goes into business memory with its source, by code; it is never mixed with prospect text."""
        e = self.mem.write("business", "business", "rule_learned", data.get("topic", "owner-people"), data["text"],
                           source=f"{data['from']} ({event_id})", source_kind="owner", at=_iso(now))
        trace = {"step_id": f"{event_id}:owner-people", "trigger": {"event": event_id, "type": "owner_people_reply"},
                 "agent_id": "owner", "actions": [{"tool": "remember", "outcome": f"business rule recorded (entry {e.id})"}],
                 "outcome": "done"}
        self.store.add_trace(trace["step_id"], _iso(now), trace)
        return trace


def make_key_for(action: Action, event_id: str, n: int) -> str:
    """One key per event, prospect and kind of action: the same event never sends two messages to one prospect."""
    kind = OUTBOX_KIND.get(action.tool, action.tool)
    return make_key(kind, action.prospect or (action.to or "-"), f"event:{event_id}")
