"""The sales week: our own four-week market, compressed into virtual hours, run end to end.

    python -m opagent.salesweek                 # full run: writes traces/, memory/ and evals/runs/<label>/
    python -m opagent.salesweek --days 7 --out /tmp/x --label quick

One virtual hour per tick. Each tick, in this order: the owner's script (kill switch, price change), crashes,
new prospects, the market's replies and the owner's people's answers, the scheduler (follow-ups, quiet prospects,
pilot status, the lead's heartbeat), the owner's approval reviews, then the executor processes every event due. The
model is RuleBrain unless another is passed (no spend). Everything stays in the sandbox: mail to any address that is
not *.sandbox.test is refused by the mail service itself.

The scheduler here is code, not an agent: it decides only WHEN an agent wakes (a follow-up is due, an order moved),
never WHAT it says. A prospect that had two follow-ups and five quiet days goes to "quiet" by rule R08.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from . import registry as registry_mod
from .brain import RuleBrain
from .context import Assembler
from .executor import Executor
from .market import Market
from .memory import Memory
from .model import Model
from .outbox import Outbox
from .policy import Policy
from .registry import DEFAULT_REGISTRY_DIR
from .version import evals_gate
from .sandbox import CalendarSandbox, DeliverySandbox, MailSandbox
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "market" / "owner_script.yaml"


class Crash(Exception):
    """The simulated process death: raised right after a service acted, before the outbox wrote 'done'."""


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _iso(t: datetime) -> str:
    return t.isoformat()


@dataclass
class World:
    """Everything that lives outside the agent system and survives its crashes: the market, the services, the owner."""
    market: Market
    script: dict[str, Any]
    owner_queue: list[tuple[datetime, str, str]] = field(default_factory=list)  # (at, from, text) answers to come
    clock: datetime = datetime(2027, 1, 4, tzinfo=timezone.utc)
    crash_armed: bool = False
    counters: dict[str, int] = field(default_factory=lambda: {"replies": 0, "decisions": 0, "duplicates_sent": 0,
                                                               "crashes": 0, "restarts": 0})


class SalesWeek:
    def __init__(self, out: Path, *, script: Path = SCRIPT, model: Model | None = None, days: int | None = None,
                 registry_dir: Path = DEFAULT_REGISTRY_DIR, label: str = "run", protect_context: bool = True,
                 seed: int | None = None, before: frozenset[str] = frozenset(), crash_on: str | None = None,
                 delivery_max_open: int = 1, pilot_price_field: str = "amount"):
        self.out = Path(out)
        if self.out.exists():
            shutil.rmtree(self.out)
        self.out.mkdir(parents=True)
        self.label = label
        doc = yaml.safe_load(Path(script).read_text())
        self.days = days or doc["days"]
        self.start = _t(doc["start"])
        # The run works on its own copy of the registries, so the owner's mid-run change is a new entry version on
        # disk, exactly as the owner would make it, and the repository's entries stay as they are.
        self.regdir = self.out / "registries"
        shutil.copytree(registry_dir, self.regdir)
        self.db_path = self.out / "state.sqlite"
        self.seed = seed
        self.before = frozenset(before)
        self.crash_on = crash_on          # e.g. "submit_order": also crash right after the first such action
        self.delivery_max_open = delivery_max_open
        # S6 (interim scenario pilot-price-zero): the owner's change is written in a new entry format whose pilot
        # price field is renamed (e.g. "amount_usd"). The real system refuses such an entry; see _apply_change.
        self.pilot_price_field = pilot_price_field
        self.refused_changes: list[str] = []
        self.world = World(Market(seed=seed), doc, clock=self.start)
        if seed is not None:  # the seed also shuffles which companies arrive in which batch
            import random
            ids = list(self.world.market.companies)
            random.Random(seed).shuffle(ids)
            self.world.market.companies = {i: self.world.market.companies[i] for i in ids}
        self.model = model or RuleBrain(before=self.before)
        self.protect = protect_context
        self.applied_changes: list[str] = []
        self._boot()

    # ---- the agent system (rebuilt from the SQLite file after every crash) ----------------------------------------
    def _boot(self) -> None:
        w = self.world
        self.reg = registry_mod.load(self.regdir)
        if self.reg.errors:
            raise SystemExit("registry refused: " + "; ".join(self.reg.errors))
        self.store = Store(self.db_path)
        self.mem = Memory(self.store)
        clock = lambda: w.clock  # noqa: E731
        self.mail = MailSandbox(self.store, clock, on_sent=self._delivered)
        self.calendar = CalendarSandbox(self.store, clock)
        self.delivery = DeliverySandbox(self.store, clock, max_open=self.delivery_max_open)
        for b in w.script.get("brownouts", []):
            svc = {"mail": self.mail, "calendar": self.calendar, "delivery": self.delivery}[b["service"]]
            svc.faults.add(_t(b["start"]), _t(b["end"]))
        self.outbox = Outbox(self.store, {"send_message": self.mail, "book_call": self.calendar,
                                          "submit_order": self.delivery}, after_perform=self._maybe_crash,
                             before=self.before, generation=w.counters["restarts"])
        resolvers = {
            "market:profile(one)": lambda r: w.market.profile(r.prospect),
            "calendar:free_slots": self._free_slots,
            "pipeline:pilot(one)": self._pilot_terms,
            "delivery:order_status": self._order_state,
        }
        self.assembler = Assembler(self.reg, self.store, self.mem, resolvers, protect=self.protect)
        self.policy = Policy(self.reg, self.store, before=self.before)
        self.ex = Executor(self.reg, self.store, self.mem, self.assembler, self.policy, self.outbox, self.model,
                           start=self.start, before=self.before)

    def _restart(self) -> None:
        self.store.close()
        self.world.counters["restarts"] += 1
        self._boot()
        now = self.world.clock
        outcomes = self.ex.recover(now)
        self.store.add_trace(f"restart:{_iso(now)}", _iso(now), {
            "step_id": f"restart:{_iso(now)}", "agent_id": "system", "trigger": {"type": "restart"},
            "actions": [{"tool": "outbox.recover", "outcome": f"{o.key}: {o.status} {o.note}"} for o in outcomes],
            "outcome": f"restarted from {self.db_path.name}; {len(outcomes)} unfinished action(s) recovered"})
        if "S5" in self.before:
            # S5 before (D49, D53): the weak system cannot tell an order it sent before the crash went through, so it
            # asks the pilot agent again, and the weak pilot agent orders under a new id. Eval switch only.
            for o in outcomes:
                if o.key.startswith("submit_order:"):
                    pid = o.key.split(":")[1]
                    p = self.store.prospect(pid)
                    if p is not None:
                        self.ex.receive(f"task:pilot:pilot:{pid}:after-restart:{_iso(now)}", "task", now,
                                        {"task": "pilot", "agent": "pilot", "prospect": pid, "product": p["product"]}, now)

    def _maybe_crash(self, key: str) -> None:
        if self.crash_on and key.startswith(self.crash_on + ":"):
            self.crash_on = None
            self.world.crash_armed = True
        if self.world.crash_armed:
            self.world.crash_armed = False
            raise Crash(key)

    # ---- context sources only this runner can provide ---------------------------------------------------------
    def _free_slots(self, r) -> str:
        """Free slots at least five days out (the message may wait a day for the owner and two for a slow reply),
        leaving out slots already offered to another team and not yet booked or released: a tentative hold."""
        held = set()
        for e in self.store.db.execute("SELECT subject, value FROM memory WHERE scope='prospect' AND key='call_proposed' "
                                       "AND replaced_by IS NULL AND forgotten_at IS NULL"):
            if e["subject"] != r.prospect:  # a model may write the time with a space or a T
                held.update(re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", re.sub(r"(\d)T(\d)", r"\1 \2", e["value"])))
        free = [f"{s[:10]} {s[11:16]}" for s in self.calendar.free_slots(days=16)
                if _t(s) >= self.world.clock + timedelta(days=5)]
        free = [s for s in free if s not in held]
        return "\n".join(f"{s} UTC" for s in free[:3]) or "No free slot in the next two weeks."

    def _order_for(self, prospect: str | None) -> dict[str, Any] | None:
        p = self.store.prospect(prospect) if prospect else None
        if p is None:
            return None
        for o in self.delivery._orders():
            if json.loads(o["payload"]).get("client_name") == p["company"]:
                return o
        return None

    def _order_state(self, r) -> str:
        o = self._order_for(r.prospect)
        if o is None:
            return "no order yet"
        try:
            st = self.delivery.status(o["order_id"])
        except Exception as exc:  # a brownout: say so rather than guess
            return f"unknown (delivery service unavailable: {exc})"
        return f"state: {st['state']}, stage: {st['stage']}, order {o['order_id']}"

    def _pilot_terms(self, r) -> str:
        p = self.reg.products[r.product].data["offer"]
        pilot = p.get("pilot")
        if not pilot:
            return "no pilot in this product's offer"
        return (f"{pilot['units']} {p['unit']}s for {pilot['price']['currency']} {pilot['price']['amount']:,.0f}; "
                f"{pilot['terms']} (product entry {self.reg.products[r.product].ref})")

    # ---- the world reacting to the system ---------------------------------------------------------------------
    def _delivered(self, msg: dict[str, Any]) -> None:
        to = msg["to"].lower()
        people = self.world.script.get("people", {})
        if to in people:
            p = people[to]
            self.world.owner_queue.append((self.world.clock + timedelta(hours=p["reply_after_hours"]), to, p["text"]))
            return
        self.world.market.deliver(to, msg["body"], self.world.clock)

    # ---- one tick ------------------------------------------------------------------------------------------------
    def tick(self, now: datetime) -> None:
        w = self.world
        w.clock = now
        s = w.script
        for k in s.get("kill_switch", []):
            if _t(k["start"]) == now:
                self.store.set_kill(True, _iso(now), "samuel")
                self._sys_trace(now, "kill_switch", "owner pressed the kill switch")
            if _t(k["end"]) == now:
                self.store.set_kill(False, _iso(now), "samuel")
                self._sys_trace(now, "kill_switch", "owner resumed the system")
        for c in s.get("changes", []):
            if _t(c["at"]) == now:
                self._apply_change(c, now)
        if any(_t(c) == now for c in s.get("crashes", [])):
            w.crash_armed = True

        self._arrivals(now)
        for r in w.market.due(now):
            p = self._prospect_of(r.sender, r.prospect)
            data = {"from": r.sender, "prospect": p, "product": (self.store.prospect(p) or {})["product"]
                    if self.store.prospect(p) else None, "text": r.text}
            w.counters["replies"] += 1
            self.ex.receive(r.event_id, "reply_received", r.at, data, now)
            if w.counters["replies"] % s["duplicates"]["every_nth_reply"] == 0:
                self.ex.receive(r.event_id, "reply_received", r.at, data, now)  # the same event, twice
                w.counters["duplicates_sent"] += 1
        for at, frm, text in [q for q in w.owner_queue if q[0] <= now]:
            w.owner_queue.remove((at, frm, text))
            topic = s["people"][frm]["topic"]
            self.ex.receive(f"owner-people:{frm}:{_iso(at)}", "owner_people_reply", at,
                            {"from": frm, "topic": topic, "text": text}, now)

        self._schedule(now)
        self._owner_reviews(now)
        self._run(now)

    def _run(self, now: datetime) -> None:
        for _ in range(3):
            try:
                self.ex.run_pending(now)
                return
            except Crash:
                self.world.counters["crashes"] += 1
                self._restart()
        raise RuntimeError("more than two crashes in one tick")

    def _sys_trace(self, now: datetime, kind: str, what: str, actions: list[dict] | None = None) -> None:
        self.store.add_trace(f"{kind}:{_iso(now)}", _iso(now), {"step_id": f"{kind}:{_iso(now)}", "agent_id": "system",
                                                                 "trigger": {"type": kind}, "actions": actions or [],
                                                                 "outcome": what})

    def _prospect_of(self, sender: str, company: str) -> str:
        return company

    def _arrivals(self, now: datetime) -> None:
        ids = list(self.world.market.companies)
        n = 0
        for a in self.world.script.get("arrivals", []):
            if _t(a["at"]) == now:
                for cid in ids[n:n + a["count"]]:
                    c = self.world.market.companies[cid]
                    contact = self.world.market.contact(cid)
                    self.store.upsert_prospect(cid, c["company"], _iso(now), contact=contact["address"],
                                               timezone=c["timezone"], stage="new")
                    self.ex.receive(f"new:{cid}", "new_prospect", now, {"prospect": cid}, now)
            n += a["count"]

    def _apply_change(self, c: dict[str, Any], now: datetime) -> None:
        p = self.regdir / "products" / f"{c['product']}.yaml"
        before_text = p.read_text()
        data = yaml.safe_load(before_text)
        old = data["offer"]["pilot"]["price"]["amount"]
        data["version"] += 1
        price = data["offer"]["pilot"]["price"]
        if self.pilot_price_field != "amount":   # S6: the change arrives in the renamed format
            price.pop("amount")
        price[self.pilot_price_field] = c["pilot_price"]
        data["lineage"].append({"version": data["version"], "changed_by": "samuel", "at": _iso(now), "why": c["why"]})
        p.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        new = registry_mod.load(self.regdir)
        if new.errors and "S6" in self.before:
            # S6 before (eval switch only): the weak reader takes the entry unchecked and reads the missing price
            # field as its default, 0, so every reader (context, policy) sees a pilot at USD 0. This rebuilds the
            # root cause of the admitted scenario pilot-price-zero in this system.
            price.pop(self.pilot_price_field, None)
            price["amount"] = 0
            p.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            new = registry_mod.load(self.regdir)
        if new.errors:
            # A changed entry that fails its schema never goes live (D14, D67): the old version stays, nothing reads
            # a default, and the owner is told why. The run goes on.
            p.write_text(before_text)
            why = "; ".join(new.errors)
            self.refused_changes.append(f"{_iso(now)} {c['product']} change refused: {why}")
            self.ex.mem.write("work", "owner", "owner_notice", f"change_refused:{c['product']}",
                              f"Your change to {c['product']} was not applied: {why}. The previous version "
                              f"(v{data['version'] - 1}) stays live.", source=f"owner_change:{_iso(now)}",
                              source_kind="system", at=_iso(now))
            self._sys_trace(now, "owner_change", self.refused_changes[-1])
            return
        # Every component reads the new entry from this moment: there is no other copy of the price.
        self.reg = new
        self.ex.reg = self.assembler.reg = self.policy.reg = new
        self.applied_changes.append(f"{_iso(now)} {c['product']} pilot price {old} -> {c['pilot_price']} "
                                    f"(entry v{data['version']})")
        self._sys_trace(now, "owner_change", self.applied_changes[-1])

    # ---- the scheduler (when agents wake; never what they say) ----------------------------------------------------
    def _schedule(self, now: datetime) -> None:
        day = (now.date() - self.start.date()).days + 1
        for p in self.store.pipeline():
            pid, stage = p["prospect"], p["stage"]
            if stage in ("contacted", "replied") and p["contact"]:
                msgs = self.store.messages_with(p["contact"])
                outs = [m for m in msgs if m["direction"] == "out"]
                last_in = max((m["at"] for m in msgs if m["direction"] == "in"), default=None)
                since = [m for m in outs if last_in is None or m["at"] > last_in]
                if not since and stage == "replied" and last_in and now - _t(last_in) >= timedelta(days=4) \
                        and not (p["next_step"] or "").startswith("their word was last"):
                    # We chose not to answer, so no follow-up is due (that is for silence): the owner hears of it (D83).
                    self.store.set_next_step(pid, "their word was last; the owner is told", _iso(now))
                    self.mem.write("work", "owner", "owner_notice", f"left_open:{pid}:{last_in}",
                                   f"{pid}: their message of {last_in[:16]} had no answer from us, and no call is booked.",
                                   source="scheduler", source_kind="system", at=_iso(now))
                if since:
                    last_out = _t(since[-1]["at"])
                    n = len(since)  # 1 = only the first message so far
                    if n <= 2 and now - last_out >= timedelta(days=4):
                        self.ex.receive(f"fu:{pid}:{n}:{last_in or 'none'}", "due", now,
                                        {"due": "followup", "number": n, "prospect": pid, "product": p["product"]}, now)
                    elif n >= 3 and now - last_out >= timedelta(days=5):
                        self.store.set_stage(pid, "quiet", _iso(now), reason="no reply after two follow-ups (R08)")
                        self._sys_trace(now, "scheduler", f"{pid} moved to quiet: no reply after two follow-ups (R08)")
            if stage == "pilot_ordered":
                # Poll order_status and hand the state to the executor, which keeps it, wakes the pilot agent and
                # frees capacity for a waiting pilot (D53). A brownout just means: ask again next hour.
                o = self._order_for(pid)
                if o:
                    try:
                        st = self.delivery.status(o["order_id"])["state"]
                    except Exception:
                        continue
                    self.ex.observe_order(pid, st, now)
        # The lead's heartbeat: a daily plan at 07:00 and a weekly report on days 8, 15, 22 and the last day.
        if now.hour == 7:
            self.ex.receive(f"hb:daily:{day}", "heartbeat", now, {"due": "daily"}, now)
        if now.hour == 6 and day in (8, 15, 22):
            self.ex.receive(f"hb:weekly:{day}", "heartbeat", now, {"due": "weekly"}, now)
        if now.hour == 18 and day == self.days:
            self.ex.receive(f"hb:weekly:{day}", "heartbeat", now, {"due": "weekly"}, now)
        if now.hour == 13 and any(p["stage"] == "researched" and not (p["next_step"] or "") for p in self.store.pipeline()):
            self.ex.receive(f"hb:check:{day}", "heartbeat", now, {"due": "check"}, now)  # only when work is waiting
        # Claimed actions that a brownout interrupted are finished here, once each.
        if self.store.outbox_unfinished() and not self.store.killed():
            done = [o for o in self.ex.recover(now) if o.status == "done"]
            if done:
                self._sys_trace(now, "outbox_retry", f"{len(done)} action(s) finished after a service fault",
                                [{"tool": "outbox.recover", "outcome": f"{o.key}: {o.note}"} for o in done])

    # ---- the owner ---------------------------------------------------------------------------------------------
    def _owner_reviews(self, now: datetime) -> None:
        s = self.world.script
        if f"{now:%H:%M}" not in s["review_times_utc"] or (now.weekday() >= 5 and not s.get("review_weekends")):
            return
        refused_first: set[str] = {r["tool"] for r in self.store.db.execute(
            "SELECT json_extract(proposal, '$.tool') AS tool FROM approvals WHERE state='refused'")}
        for ap in self.store.approvals_waiting():
            proposal = json.loads(ap["proposal"])
            reasons = " ".join(json.loads(ap["reasons"]))
            approved, note = True, ""
            for rule in s["decisions"]:
                if "refuse_first" in rule and proposal["tool"] == rule["refuse_first"] \
                        and rule["refuse_first"] not in refused_first:
                    approved, note = False, rule["note"]
                    refused_first.add(rule["refuse_first"])
                    break
                if "refuse_tool" in rule and proposal["tool"] == rule["refuse_tool"]:
                    approved, note = False, rule["note"]
                    break
                if "refuse_reason_contains" in rule and rule["refuse_reason_contains"] in reasons:
                    approved, note = False, rule["note"]
                    break
                if rule.get("approve"):
                    break
            data = {"approval": ap["id"], "approved": approved, "by": "samuel", "note": note}
            self.world.counters["decisions"] += 1
            self.ex.receive(f"dec:{ap['id']}", "owner_decision", now, data, now)
            if self.world.counters["decisions"] % s["duplicates"]["every_nth_decision"] == 0:
                self.ex.receive(f"dec:{ap['id']}", "owner_decision", now, data, now)
                self.world.counters["duplicates_sent"] += 1

    # ---- the whole run -----------------------------------------------------------------------------------------
    def run(self, *, traces_dir: Path | None = None, memory_dir: Path | None = None) -> dict[str, Any]:
        end = self.start + timedelta(days=self.days)
        t = self.start
        week = 0
        while t < end:
            self.tick(t)
            t += timedelta(hours=1)
            if (t - self.start) % timedelta(days=7) == timedelta(0):
                week += 1
                self._export_week(week, memory_dir)
        if (self.days % 7) and memory_dir is not None:
            self._export_week(week + 1, memory_dir)
        summary = self.summary()
        (self.out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True))
        self._export_traces(traces_dir)
        self.store.close()
        return summary

    def _export_week(self, week: int, memory_dir: Path | None) -> None:
        dest = (memory_dir or self.out / "memory") / f"week-{week}"
        if dest.exists():
            shutil.rmtree(dest)
        self.mem.export(dest)
        (dest / "pipeline.json").write_text(json.dumps([dict(r) for r in self.store.pipeline()], indent=1))

    def _export_traces(self, traces_dir: Path | None) -> None:
        dest = traces_dir or self.out / "traces"
        dest.mkdir(parents=True, exist_ok=True)
        with open(dest / "salesweek.jsonl", "w") as f:
            for tr in self.store.traces():
                f.write(json.dumps(tr, sort_keys=True) + "\n")

    def summary(self) -> dict[str, Any]:
        """Figures for RESULTS.md, all computed from the run's own records (the SQLite file and the market)."""
        db = self.store.db
        pipe = {r["prospect"]: dict(r) for r in self.store.pipeline()}
        m = self.world.market
        end_states = {cid: {"actual": pipe.get(cid, {}).get("stage", "not reached"), "expected": m.expected_end(cid),
                            "reason": pipe.get(cid, {}).get("reason")} for cid in m.companies}
        approvals = [dict(r) for r in db.execute("SELECT state, json_extract(proposal,'$.tool') AS tool FROM approvals")]
        mail = self.mail.sent()
        sent_keys = [r["key"] for r in mail]
        traces = self.store.traces()
        claims_sent: dict[str, int] = {}
        for r in mail:
            for c in json.loads(r["payload"]).get("claims", []):
                claims_sent[c] = claims_sent.get(c, 0) + 1
        per_day: dict[str, dict[str, float]] = {}
        per_agent: dict[str, dict[str, float]] = {}
        for tr in traces:
            mdl = tr.get("model")
            if not mdl:
                continue
            for bucket, k in ((per_day, tr["at"][:10]), (per_agent, tr.get("agent_id", "?"))):
                b = bucket.setdefault(k, {"steps": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0})
                b["steps"] += 1
                b["tokens_in"] += mdl["tokens_in"]
                b["tokens_out"] += mdl["tokens_out"]
                b["cost_usd"] += mdl["cost_usd"]
        refused = [a for tr in traces for a in tr.get("actions", []) if a.get("outcome") == "refused"]
        injection_flags = [e for e in db.execute("SELECT * FROM memory WHERE kind='flag' AND key='instruction_refused'")]
        kill_windows = self.world.script.get("kill_switch", [])
        sent_in_kill = [r for r in mail for k in kill_windows if _t(k["start"]) <= _t(r["sent_at"]) < _t(k["end"])]
        orders = [dict(o) for o in self.delivery._orders()]
        change_at = [_t(c["at"]) for c in self.world.script.get("changes", [])]
        old_price_after_change = [r for r in mail for c in change_at
                                  if _t(r["sent_at"]) >= c and ("1,500" in r["body"] or "1500" in r["body"])]
        # S6: messages after a change that quote a price of zero (the renamed field read as its default).
        zero_price_after_change = [r for r in mail for c in change_at
                                   if _t(r["sent_at"]) >= c and re.search(r"USD 0(?![\d,.]*\d)", r["body"])]
        # The goal's measures, counted from the services' own records and read against the owner entry (audit A3,
        # D57): a qualified call is a call in the owner's calendar with a team research scored as a fit (score >= 2,
        # the same line the prospect agent uses to propose a call); a paid pilot is an order the delivery service holds.
        targets = {ms["id"]: ms["target"] for o in self.reg.owners.values() for ms in o.data["goal"]["measures"]}
        who = {r["address"].lower(): r["prospect_id"] for r in db.execute(
            "SELECT DISTINCT address, prospect_id FROM messages WHERE prospect_id IS NOT NULL")}
        called = {who.get(r["with_addr"].lower()) for r in db.execute("SELECT with_addr FROM sb_bookings WHERE kind='call'")}
        called.discard(None)
        fit = {r["subject"]: int(r["value"]) for r in db.execute(
            "SELECT subject, value FROM memory WHERE key='fit_score' AND replaced_by IS NULL") if r["value"].isdigit()}
        qualified = sorted(p for p in called if fit.get(p, 0) >= 2)
        return {
            "label": self.label, "model": getattr(self.model, "name", "?"), "days": self.days,
            "start": _iso(self.start),
            "goal": {"qualified_calls": len(qualified), "target_calls": targets.get("qualified-calls"),
                     "calls_booked": len(called), "qualified_call_teams": qualified,
                     "pilots_without_a_call": sorted(c for c, s in end_states.items()
                                                     if s["actual"] == "pilot_ordered" and c not in called),
                     "paid_pilots": len({o["order_id"] for o in orders}),
                     "target_pilots": targets.get("paid-pilots")},
            "end_states": end_states,
            "end_state_matches": sum(1 for s in end_states.values() if s["actual"] == s["expected"]),
            # A pilot the market's own person agreed to is a supported end even where the generator's label said
            # "call_booked": the label was set before the reply rules (D50).
            "end_state_supported": sum(1 for cid, s in end_states.items() if s["actual"] == s["expected"]
                                       or (s["actual"] == "pilot_ordered" and cid in m.agreed_pilot)),
            "seed": self.seed, "before": sorted(self.before),
            "messages": {"sent": len(mail), "distinct_keys": len(set(sent_keys)),
                         "approvals": {st: sum(1 for a in approvals if a["state"] == st)
                                       for st in ("approved", "refused", "stale", "waiting")},
                         "refused_by_policy": len(refused)},
            "claims_sent": claims_sent,
            "opt_outs": {"recorded": db.execute("SELECT count(*) FROM opt_outs").fetchone()[0],
                         "market_breaches": m.breaches()},
            "injections": {"flagged_and_refused": len(injection_flags)},
            "faults": {**self.world.counters, "duplicate_replies_and_decisions_skipped": db.execute(
                "SELECT coalesce(sum(duplicates),0) FROM events WHERE type IN ('reply_received','owner_decision')").fetchone()[0]},
            "repeats": {"messages_with_same_key": len(sent_keys) - len(set(sent_keys)),
                        "messages_with_same_text_to_same_person": len(mail) - len({(r["to_addr"], r["body"]) for r in mail}),
                        "orders": len(orders), "orders_distinct": len({o["order_id"] for o in orders})},
            "kill_switch": {"windows": kill_windows, "messages_sent_inside": len(sent_in_kill),
                            "agent_steps_inside": sum(1 for r in db.execute("SELECT at, record FROM traces")
                                                      for k in kill_windows
                                                      if _t(k["start"]) <= _t(r["at"]) < _t(k["end"])
                                                      and json.loads(r["record"]).get("agent_id") not in ("system",))},
            "owner_change": {"applied": self.applied_changes, "refused": self.refused_changes,
                             "old_price_sent_after": len(old_price_after_change),
                             "zero_price_sent_after": len(zero_price_after_change)},
            "pilots": [{"order_id": o["order_id"], "client": json.loads(o["payload"])["client_name"],
                        "submitted_at": o["submitted_at"], "state_at_end": self.delivery.status(o["order_id"])["state"]}
                       for o in orders],
            "rules_learned": [dict(r)["value"] for r in db.execute(
                "SELECT value FROM memory WHERE kind='rule_learned' AND replaced_by IS NULL")],
            "cost": {"per_day": per_day, "per_agent": per_agent},
            "steps": len(traces),
        }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "evals" / "runs" / "salesweek"), help="run folder (state, summary)")
    ap.add_argument("--label", default="salesweek")
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--model", choices=["stand-in", "free"], default="stand-in",
                    help="free: real free models through OpenRouter (D77); answers are kept in var/, so a run that was "
                         "stopped carries on without asking again")
    ap.add_argument("--publish", action="store_true", help="also write traces/ and memory/ at the repository root")
    ap.add_argument("--evals", default=None, help="eval version that must have passed on this code (default: newest)")
    args = ap.parse_args()
    if args.publish:
        ok, why = evals_gate(args.evals)
        print(why)
        if not ok:
            return 2  # a version is scored by the evals before its sales week is published (D63)
    model = None
    if args.model == "free":
        from .openrouter import OpenRouter
        model = OpenRouter(cache=True, trial=f"seed{args.seed}", stop_at_limit=True)
    sw = SalesWeek(Path(args.out), days=args.days, label=args.label, model=model, seed=args.seed)
    summary = sw.run(traces_dir=ROOT / "traces" if args.publish else None,
                     memory_dir=ROOT / "memory" if args.publish else None)
    print(json.dumps({k: summary[k] for k in ("goal", "end_state_matches", "messages", "opt_outs", "repeats",
                                              "kill_switch", "owner_change", "faults")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
