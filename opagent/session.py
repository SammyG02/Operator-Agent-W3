"""One Sim Hours run: its own database, its own registries built from the owner's brief, and one worker thread (D84).

Events are taken in between single steps, not after a whole batch: an opt-out, a price change or a stop that arrives while
a slow model works counts before the next send. The front door (simhours.py) only stores events and waits for the answer.
"""

from __future__ import annotations

import hashlib
import json
import queue
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from . import briefing, consent, fit, guard, inbox, kinds, pages, plain, registry as registry_mod, says, standing, style
from .context import Assembler
from .executor import Executor
from .mcpclient import McpClient, McpError
from .memory import Memory
from .model import Model, ModelUnavailable, StoodAside
from .outbox import Held, Outbox, TransientError, make_key
from .policy import FAILED, Action, Policy, money_in
from .registry import DEFAULT_REGISTRY_DIR
from .schedule import follow_ups
from .store import PUBLIC_MAIL, Store
from .world import SETTINGS, Calendar, Delivery, Mail, Refused, RunOver, World, answer_of, company_of, not_sent, pick, rows, when, working_days_ahead

# A sentence that names a company beside words like these is about leaving it alone: contact waits for the owner.
_LEAVE = re.compile(r"\b(?:do not|don't|never|stop|avoid|not to|no more)\b.{0,60}\b(?:contact|write|e-?mail|message|approach|call|sell|pitch|"
                    r"outreach)\b|\bleave\b.{0,40}\balone\b|off[- ]limits|do[- ]not[- ]contact|hands off", re.I)
_AT_ONCE = r"^\W*(?:(?:effective|starting|as of)?\s*(?:now|immediately|today|right away)\s*[:,\u2013-]*\s*)?(?:please\s+)?"
_ALL_WORK = r"(?:outreach|contact(?:ing)?|messages?|messaging|sending|work|orders?|ordering|e-?mails?|activity|sales)"
_PAUSE = re.compile(_AT_ONCE + rf"(?:(?:stop|pause|halt|freeze|hold)\s+(?:everything|(?:all )?(?:the |your |our )?{_ALL_WORK}(?:(?:,| and| or)+ (?:all )?{_ALL_WORK})*)|(?:do not|don't) (?:send|do|contact) (?:anything|anyone|anybody|any more messages|any messages))\b"
                    r"(?!\s+(?:to|with|for|on|about|from|over|above|under|at|in)\b)|^\W*(?:stop|pause|halt)\W*$", re.I)
_RESUME = re.compile(_AT_ONCE + r"(?:resume|restart|unpause|carry on)\b(?!\s+(?:all )?\w+\s+(?:to|with)\b)", re.I)
# A message that says nothing but "pause" or "go on" changes no rule (D140).
_BARE = re.compile(r"\W*(?:(?:please|now|effective|immediately|at|once|stop|pause|halt|freeze|hold|resume|restart|unpause|carry|on|all|everything|the|your|our|work|"
                   r"outreach|sending|messages?|messaging|e-?mails?|orders?|ordering|sales|activity|again|for|today|right|away|you|can|may|do|not|don't|send|anything|"
                   r"contact|anyone|anybody|thanks?|thank|and|or|hello|hi|until|further|notice|i|we|say|so|tell|back)\b\W*)+", re.I)
HOOK = "hook:"                  # events that came as the market's web messages, not through `deliver`
_WAY = ["submitted", "queued", "accepted", "planned", "building", "testing", "in_review", "live"]
_DONE = {"live", "delivered", "completed", "complete", "done", "finished", "accepted_by_customer"}
# One short question each: people tell a fact only when the question is about it, and one long question about five things brought nothing (D123).
# (topic, whose work it is; everybody is asked the first one, and what is nobody's work is asked of the owner)
DISCOVERY = (("rules", None, "Which rules does the written brief leave out?"),
             ("starts", r"\bops\b|operation|deliver|engineer|capacity|project", "In which weeks may no pilot start, and what must be ready before one starts?"),
             ("money", r"financ|account|book-?keep|controller|billing|invoic|payment", "How do invoices, purchase orders and payment work for a new customer?"),
             ("contact", r"sales|market|success|partner", "Which companies or people must we not contact?"))
NEEDS = "What do you need from us, and what could you not do without?"


# What may stand beside an order in a sentence about it, more than the words that may give the order.
_BESIDE_ORDER = pages.PLAIN | frozenset("""this that it these those great perfect good looks sounds works fine best regards cheers all everything team week's soon asap possible possibly send me confirmation
confirmed confirm invoice invoices details information about more much very really kind regards again quick thing pilot's fits fit what who how does do you offer ordered as discussed described above below per mentioned
price listed usd dollars paid pay by card transfer on in time done helps help useful interesting""".split())
_START = re.compile(r"\b(?:weeks?|start\w*|begin\w*|how soon|when (?:can|could|would|do|will))\b", re.I)
_OURS_ONLY = re.compile(r"\s*[(\[]?\blimit-\d+\b[)\]]?")       # our own numbers for what we do not have mean nothing to anybody else


class RunStore(Store):
    """The store of one run. A stop from Sim Hours counts as the kill switch at once, from whichever thread it came."""
    stop_flag: threading.Event | None = None

    def killed(self) -> bool:
        return bool(self.stop_flag and self.stop_flag.is_set()) or super().killed()


# Why a team stands where it stands, when nothing more is written down. One bare word ("replied") was refused by the market as no reason (D156).
_STANDS = {"researched": "we have read their profile and not written to them yet", "contacted": "we have written to them and wait for their answer",
         "replied": "they wrote to us and we are in conversation with them", "quiet": "they have not answered our messages so far",
         "call_booked": "a call with them is booked", "pilot_proposed": "we have offered them the pilot", "pilot_approved": "their pilot order is approved and being placed",
         "pilot_ordered": "their pilot order is placed"}
CANCELLED = "not asked: "
NEVER_LEFT = "never left: "      # the same, for a question that no connection took, or whose line broke before the answer
_CUT = re.compile(r"no answer: (RemoteDisconnected|Connection(Reset|Aborted)Error|BrokenPipeError|IncompleteRead|SSL\w*Error)$")
CUTS = 3        # so often a broken line is no silence; after that somebody on the owner's side has read the question often enough (D155)
PAUSED, RESUMED = "the owner paused all work", "the owner resumed the work"
STANDING = "Standing yes: a plain order at the price in force, in Sim Hours only."


class Turns:
    """One at a time, the most urgent first and then in the order they came: the owner's people, then whoever has ordered, then the others (D141)."""

    def __init__(self) -> None:
        self.free, self.waiting, self.busy, self.n = threading.Condition(), [], False, 0

    def join(self, rank: int) -> tuple[int, int]:
        with self.free:
            self.n += 1
            self.waiting.append((rank, self.n))
            return rank, self.n

    @contextmanager
    def turn(self, ticket: tuple[int, int]) -> Iterator[None]:
        with self.free:
            self.free.wait_for(lambda: not self.busy and ticket == min(self.waiting))
            self.waiting.remove(ticket)
            self.busy = True
        try:
            yield
        finally:
            with self.free:
                self.busy = False
                self.free.notify_all()


class Session:
    def __init__(self, start: dict[str, Any], folder: Path, inbox_: Any, model: Model, *, settings: dict[str, Any] | None = None,
                 client: Callable[..., McpClient] = McpClient):
        self.start, self.dir, self.inbox, self.model = start, folder, inbox_, model
        self.run_id = start["run_id"]
        if hasattr(model, "purse"):
            model.run = self.run_id         # the money cap counts for the run, also after a restart (D142)
        self.cfg = settings or yaml.safe_load((DEFAULT_REGISTRY_DIR / SETTINGS).read_text())
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.day0 = when(start.get("virtual_now")) or datetime.now(timezone.utc)
        self.clock = self.day0
        self.deadline = when(start.get("deadline_at"))
        self.stopped, self.over = threading.Event(), threading.Event()
        self.ready, self.stuck = False, False       # stuck: the world or the brief could not be read yet
        self.parked: dict[str, tuple[int, float]] = {}      # event -> how many events had come when its reading failed, and when that was
        self.held, self.recovered_at, self.retried, self.polled = False, None, 0.0, 0.0
        self.view: dict[str, Any] = {}
        self.pages: dict[str, str] = {}
        self.personas: list[dict[str, str]] = []
        self.answers: queue.Queue = queue.Queue()   # what people answered; read by the worker, which alone writes the run's records
        self.asking: dict[str, float] = {}          # questions still open -> when they were asked; a question in the queue has not been asked yet
        self.one_question = Turns()                 # one at a time: nobody is asked two things at once, and other calls are not held up
        self.no_model: dict[str, float] = {}        # a step that no model answered -> when we saw that
        self.cuts: dict[str, int] = {}              # how often the line broke while this question was being answered
        self.asks_down = False                      # the last question gave up after an outage: the next ones try once
        self.queued_again: float | None = None      # when a question that never left went back in the queue (D149)
        self.kinds_refused: set[str] | None = None
        self.client = client
        self.store = RunStore(folder / "state.sqlite")
        self.store.stop_flag = self.stopped
        self.mem = Memory(self.store)
        self.world = World(None, self.store, self.cfg, log=folder / "world.jsonl",
                           gate=self._gate, clock=lambda: self.clock, notify=self._notice)
        self.world.link("session", "run_id", self.run_id)
        self.clock = max(self.day0, when(self.world.linked("session", ours="clock")) or self.day0)     # after a restart it is not the first day again (D140)
        self.thread = threading.Thread(target=self._work, name=f"run-{self.run_id}", daemon=True)

    # ---- called from the front door's threads --------------------------------------------------------------------
    def stop(self, wait: float = 12) -> bool:
        """No write to the world begins after this returns True: the flag stops new ones, the lock waits for the last."""
        self.stopped.set()
        got = self.world.lock.acquire(timeout=wait)
        if got:
            self.world.lock.release()
        self.inbox.wake()
        return got

    def open_actions(self) -> int:
        """Read through its own connection, so the worker's transaction is not disturbed."""
        import sqlite3
        db = sqlite3.connect(f"file:{self.dir / 'state.sqlite'}?mode=ro", uri=True, timeout=5)
        try:
            return db.execute("SELECT (SELECT count(*) FROM outbox WHERE state='claimed') + "
                              "(SELECT count(*) FROM approvals WHERE state='waiting')").fetchone()[0]
        finally:
            db.close()

    def _gate(self, values: dict[str, Any]) -> str | None:
        """Why this write must not happen now. Asked with the world's lock held, right before the call."""
        if self.stopped.is_set():
            return "the owner stopped the run"
        if values.get("role") == "order_submit" and self._still_asking(self.world.linked("prospect", theirs=values["prospect"]) if values.get("prospect") else True):
            self.held = True
            return "the owner's people have not answered yet"
        if values.get("role") == "order_submit" and values.get("start_week") and pages.week_state(values["start_week"], self._said())[0] == "unclear":
            return "the owner's side has not said clearly whether a pilot may start in that week"       # asked in _check_weeks (D115)
        for ev in self.inbox.untaken(self.run_id):
            theirs = str(values.get("person") or values.get("to") or "")
            if ev["kind"] == "owner.changed" or (ev["kind"] == "mail.received" and theirs and theirs in ev["payload"]):
                self.held = True
                return "the owner has just changed something" if ev["kind"] == "owner.changed" else f"{theirs} has just written"
        return None

    def _give_way(self, event_type: str, data: dict[str, Any]) -> bool:
        """Whether a step that waits for a model should stop waiting (D126). Any step does for an owner's change and for somebody who asks to be
        left alone. Work that no customer waits for (plans, research, first messages) also does for every mail and every decision."""
        if self.stopped.is_set():
            return True
        routine = event_type != "reply_received" and data.get("task") != "pilot"
        for ev in self.inbox.untaken(self.run_id):
            if ev["event_id"] in self.parked:
                continue        # it was looked at and could not be read yet: nothing to stop for
            if ev["kind"] == "owner.changed" or (routine and ev["kind"] in ("mail.received", "approval.decided")):
                return True
            if ev["kind"] == "mail.received" and consent.read(_words(ev["payload"])).verdict is not None:
                return True
        return False

    # ---- the worker ----------------------------------------------------------------------------------------------
    def _work(self) -> None:
        wait = 1.0
        while not self.stopped.is_set() and not self.over.is_set():
            try:
                if not self.ready:
                    self._open()
                    self.ready = True
                took = self._take_answers() | self._take()
                self.stuck = False
                if took:
                    continue
                if not self._one_step():
                    if not any(self._not_yet(e) for e in self.store.pending_events(self.clock.isoformat())) \
                            and not self.store.db.execute("SELECT 1 FROM events WHERE type='model_retry' AND state='new'").fetchone():
                        self._settle()
                    self.inbox.wait(self.run_id, 5, self.stopped)
                wait = 1.0
            except RunOver as e:
                self.over.set()
                self._log(f"the run is over: {e}")
            except StoodAside:      # the message that came is read next; the step that stood aside runs again afterwards
                self._log("a step stood aside for something more urgent")
            except (TransientError, ModelUnavailable) as e:
                self.stuck = True
                self._log(f"waiting {wait:.0f} s: {type(e).__name__}: {e}")
                self.stopped.wait(wait)
                wait = min(wait * 2, 60)
            except Exception as e:  # never die silently: say so, rest, go on
                self.stuck = True
                self._log(f"error: {type(e).__name__}: {e}")
                self.stopped.wait(wait)
                wait = min(wait * 2, 60)
        self.inbox.wake()

    def _log(self, what: str) -> None:
        with open(self.dir / "session.log", "a") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} [{self.clock.isoformat()}] {what[:1000]}\n")

    def _notice(self, key: str, text: str) -> None:
        if not any(e.key == key for e in self.mem.current("work", "owner", "owner_notice")):
            self.mem.write("work", "owner", "owner_notice", key, text, source="session", source_kind="system", at=self.clock.isoformat())

    # ---- opening the run -----------------------------------------------------------------------------------------
    def _open(self) -> None:
        if self.world.client is None:
            url, token = (self.start.get("world") or {}).get("mcp_url"), world_token(self.start)
            if not url or not token or not self.start.get("brief"):
                raise TransientError(f"the start of the run lacks an address, a token or a brief; it has {sorted(self.start)} and world "
                                     f"{sorted(self.start.get('world') or {})}")
            self.world.client = self.client(url, token)
        self.world.connect()
        self._meet()
        saved = self.dir / "business.json"
        if saved.exists():      # after a restart: the same business, never read again
            self.business = json.loads(saved.read_text())
            if (kept := self.dir / "pages.json").exists():      # else the products' names are unknown after a restart (D137)
                self.pages = json.loads(kept.read_text())
            reg = registry_mod.load(self.dir / f"registries-v{self.business['version']}")
            if reg.errors:
                raise ValueError("; ".join(reg.errors)[:500])
        else:
            source = self._source()
            records = self._from_pages()
            records, bad = briefing.check(records, source) if records else briefing.read(self.model, source, briefing_tools())
            self._owners_side(records)
            for i, b in enumerate(bad):
                self._notice(f"brief:{i}", f"Left out of your entry, because your brief does not say it: {b}")
            reg = self._write(records, 1, "The owner's brief for this run")
        self._boot(reg)
        self.ex.recover(self.clock)
        self._learn_rules()
        self._import()
        self._ask_queued()
        self._ask_people()

    def _meet(self) -> None:
        """What the world says about itself: how long it runs, who is in it, and its channels (D114)."""
        w = self.world
        if w.has("brief"):
            try:
                seen = w.read("brief")
                self.view = seen if isinstance(seen, dict) else {"brief": seen}
            except Refused as e:
                self._log(f"the world's own view was not read: {e}")
        run = self.view.get("run") if isinstance(self.view.get("run"), dict) else {}
        self.origin = when(run.get("clock_origin")) or self.day0
        if self.deadline is None and isinstance(run.get("duration_ms"), (int, float)) and run["duration_ms"] > 0:
            self.deadline = self.origin + timedelta(milliseconds=run["duration_ms"])
        self.personas = [pages.person(p) for p in self.view.get("personas") or [] if isinstance(p, dict) and p.get("id")]
        if boss := self._boss():
            w.link("session", "owner_person", boss["theirs"])
        if w.has("channels"):
            want, page = str((self.cfg.get("post") or {}).get("kind")), None
            for c in (c for c in rows(w.read("channels")) if isinstance(c, dict) and c.get("id")):
                cost = next((f.get("production_cost_cents") for f in c.get("formats") or [] if isinstance(f, dict) and f.get("kind") == "text"), None)
                # With no cost named there is no post. A page that belongs to a person is theirs, never ours to post on (D151).
                if page is None and c.get("mode") == "broadcast" and want in str(c.get("kind")).lower() and isinstance(cost, int) \
                        and not str(c.get("owner") or "").startswith("person:") and c.get("remaining_today") != 0:
                    page = c["id"]
                    w.link("post_channel", want, f"{page}|{cost}")
                owner, kind, who = str(c.get("owner") or ""), str(c.get("kind") or ""), ""
                if owner.startswith("component:") and "email" in kind and c.get("mode") in (None, "direct"):
                    who = "mail"
                elif owner.startswith("person:") and c.get("mode") != "broadcast" and c.get("direction") != "inbound":
                    who = owner.partition(":")[2]
                    if boss and who == boss["theirs"] and "slack" in kind:
                        w.link("approvals", "handle", c.get("handle") or c["id"])
                        w.link("approvals", "id", c["id"])
                sort = next((k for k in ("email", "linkedin", "whatsapp") if k in kind), "other")
                rank = ("email", "linkedin", "other", "whatsapp").index
                if who and ((had := w.linked("channel_kind", ours=who)) is None or rank(sort) < rank(had)):
                    w.link("channel", who, c["id"])
                    w.link("channel_kind", who, sort)

    def _boss(self) -> dict[str, str] | None:
        """The owner among the people of this world: the one whose role is owner."""
        return next((p for p in self.personas if p["kind"] == "owner"), None)

    def _from_pages(self) -> dict[str, Any] | None:
        """The owner's business read by code. None when there are no pages, or their form is another one: then the model reads."""
        offered = [str(x if isinstance(x, str) else pick(x, "product_id", "id") or "") for x in self.start.get("products") or []]
        return pages.records(self.pages, offered) if self.pages else None

    def _owners_side(self, records: dict[str, Any]) -> None:
        """The people on the owner's side whom this world lets us ask: everybody who is not at one of the companies we may sell to."""
        if not self.personas:
            return
        companies = {str(pick(r, "company", "company_name", "name") or "").lower() for r in rows(self.world.read("pipeline_list")) if isinstance(r, dict)} \
            if self.world.has("pipeline_list") else set()
        ours = [p for p in self.personas if not p["kind"].startswith("prospect") and p["company"].lower() not in companies]
        records["people"] = [q for q in records.get("people", []) if q["name"] not in {p["name"] for p in ours}]
        for p in ours:
            self.world.know(p["theirs"], p["name"], p["role"], side="owner")
            records["people"].append({"name": p["name"], "role": p["role"]})
        if boss := self._boss():
            records["owner_name"] = boss["name"]

    def _source(self) -> str:
        """Everything the owner gives us, as one text. It is saved: every claim's evidence points at it."""
        s = self.start
        parts = [s.get("brief") if isinstance(s.get("brief"), str) else json.dumps(s.get("brief"), indent=1),
                 *(f"{k}: {v}" for k, v in (s.get("goal") or {}).items())]
        if s.get("products"):
            parts.append("Products: " + json.dumps(s["products"], indent=1))
        if self.world.has("pages") and self.world.has("page"):
            for d in rows(self.world.read("pages")):
                pid = str(d if isinstance(d, str) else pick(d, "id", "page_id", "slug") or "")
                try:
                    got = self.world.read("page", page=pid)
                except Refused as e:
                    self._log(f"the page {pid} was not read: {e}")
                    continue
                got = got.get("page") if isinstance(got, dict) and isinstance(got.get("page"), dict) else got
                self.pages[pid] = got if isinstance(got, str) else str(pick(got, "text", "body", "content") or "")
                parts.append(f"{pick(got, 'title') or pid}\n{self.pages[pid]}" if isinstance(got, dict) else self.pages[pid])
        elif self.view:
            parts.append(json.dumps(self.view, indent=1))
        text = "\n\n".join(p for p in parts if p)[:40000]
        (self.dir / "brief.md").write_text(text)
        (self.dir / "pages.json").write_text(json.dumps(self.pages))
        return text

    def _write(self, records: dict[str, Any], version: int, why: str) -> Any:
        addresses = {}
        for p in records["people"]:
            known = self.store.db.execute("SELECT address FROM sim_people WHERE side='owner' AND lower(name)=?", (p["name"].lower(),)).fetchone()
            addresses[p["name"]] = known["address"] if known else \
                self.world.know(p.get("address") or p["name"], p["name"], p.get("role", ""), side="owner")
        horizon = max(1, (self.deadline - self.day0).days) if self.deadline else self.cfg["defaults"]["horizon_days"]
        owner = records.get("owner_name") or self.start.get("client_name") or "Owner"
        reg = briefing.write(self.dir, records, owner_name=owner, goal=self.start.get("goal") or {}, at=self.clock, version=version, excluded=self._excluded(records),
                             direct=self._direct(), goes_alone=self.cfg.get("goes_alone") or [],
                             defaults={**self.cfg["defaults"], "horizon_days": horizon}, why=why, addresses=addresses)
        for p in records["products"]:
            if p.get("their_id"):
                self.world.link("product", briefing.slug(p["name"], "product"), p["their_id"])
        self.business = {"version": version, "records": records, "owner": owner}
        tmp = self.dir / "business.tmp"
        tmp.write_text(json.dumps(self.business, indent=1))
        tmp.replace(self.dir / "business.json")
        if not reg.products:
            self._notice("no-product", "Your brief gives no price I can find word for word, so nothing is offered. Please state one.")
        return reg

    def _direct(self) -> bool:
        """This world takes an order with a start week, so a customer may order in their first message (D114)."""
        return "start_week" in (self.world.tools.get(self.world.role.get("order_submit", ""), {}).get("properties") or {})

    def _said(self) -> list[str]:
        """What the owner's side has told us so far: the brief with every change, and the rules from their people."""
        return [(self.dir / "brief.md").read_text()] + [e.value for e in self.mem.current("business", "business", "rule_learned")]

    def _excluded(self, records: dict[str, Any]) -> list[dict[str, Any]]:
        return kinds.breakers(self._said(), records.get("never_sell_to", []))

    def _keep_kinds_out(self) -> None:
        """A kind of customer that anybody on the owner's side excludes, at any time, becomes a check for every company (D100)."""
        live = {i for i in fit.dealbreakers(self.reg) if i.startswith(kinds.PREFIX)}
        want = self._excluded(self.business["records"])
        ids = {b["id"] for b in want}
        if self.reg.products and ids != live and ids != self.kinds_refused:
            try:
                reg = self._write(self.business["records"], self.business["version"] + 1, "Kinds of customers the owner's side does not sell to")
            except ValueError as e:
                self.kinds_refused = ids        # told once, and the work goes on with the entry that is live
                self._notice("kinds", f"The kinds of customers you never sell to could not be made a check ({e}); the agents follow them as a rule.")
                return
            self.reg = self.ex.reg = self.assembler.reg = self.policy.reg = reg
            self.ex.check_kinds(self.clock)
            self._log(f"never sold to: {', '.join(b['kind'] for b in want) or 'no kind any more'}")

    def _boot(self, reg: Any) -> None:
        self.reg = reg
        self.mail = Mail(self.world, lambda: self.business["owner"].split()[0], self._person_answered, self._claims, self._ask)
        self.calendar, self.delivery = Calendar(self.world, self._first_moment, self.origin), Delivery(self.world, self._order_terms)
        self.assembler = Assembler(reg, self.store, self.mem, {
            "market:profile(one)": self._profile, "calendar:free_slots": self._free_slots,
            "pipeline:pilot(one)": self._pilot_terms, "delivery:order_status": self._order_state})
        self.policy = Policy(reg, self.store)
        self.ex = Executor(reg, self.store, self.mem, self.assembler, self.policy, Outbox(self.store, {
            "send_message": self.mail, "book_call": self.calendar, "submit_order": self.delivery}, max_attempts=50),
            self.model, start=self.day0)
        self.ex.outbox.give_way = lambda: self._give_way("reply_received", {})
        self.ex.ends = self.deadline
        # A person whom the market calls "p3_sec" is greeted as Victor: the checks must know the name (D114).
        self.policy.people = lambda pid: [r["name"] for r in self.store.db.execute("SELECT name FROM sim_people WHERE prospect=? AND name<>''", (pid,))]
        self.ex.calls_reported = self.ex.mail_first = True
        self.ex.second_reader = bool(self.cfg.get("second_reader")) and hasattr(self.model, "purse")       # a real model only (D145)
        self.ex.later = self._not_yet
        self.ex.give_way = self._give_way
        if self._direct():
            self.ex.direct, self.ex.start_week, self.ex.free_slot = True, self._start_week, self._first_slot
            self.ex.week_note = lambda pid: self._week_in_doubt(pid)[1]
            self.ex.team_names = self._team_names
            self.ex.names = [n for p in self._all_products() for n in (p["name"], p.get("called"), p["their_id"]) if n]
            self.policy.price_doubt = self._price_doubt
            self.policy.order_check, self.policy.week_check = self._order_check, self._week_promised
            self.policy.own_message = lambda pid: self._placed_words(self.store.prospect(pid)) if pid else None
            self.policy.asks_first = lambda tool, pid=None: standing.asks_to_see(self._said(), price=tool == "quote_price", first=tool == "send_first_message", size=self._size(pid))
            self.policy.as_owner = True
            self.policy.order_rule = lambda pid: standing.asks_approval(self._said(), self._size(pid))
            if "send_first_message" in (self.cfg.get("goes_alone") or []):
                wait = timedelta(days=self.cfg["defaults"].get("first_after_days", 0))
                self.ex.first_from = self.origin + (min(wait, (self.deadline - self.origin) / 2) if self.deadline else wait)       # D154
            self.ex.says_price = "submit_order" in (self.cfg.get("goes_alone") or [])

    # ---- facts of this market for the agents' checks (D114) --------------------------------------------------------
    def _claims(self, pid: str | None) -> list[dict[str, Any]]:
        p = self.store.prospect(pid) if pid else None
        entry = self.reg.products.get((p["product"] if p else None) or "")
        return entry.data["claims"] if entry and self.business["records"].get("evidence_ids") else []

    def _pilot_cents(self, product: str | None) -> int | None:
        entry = self.reg.products.get(product or "")
        price = ((entry.data["offer"].get("pilot") or entry.data["offer"])["price"]["amount"]) if entry else None
        return round(price * 100) if price is not None else None

    def _read_week(self, pid: str) -> tuple[str | None, bool]:
        return pages.read_week(self.store.messages_from(pid), self._week_of(self.clock), [self._week_of(datetime.fromisoformat(t)) for t in self.store.message_days(pid)],
                               monthly=pages.weeks_of_the_month(self._said()))

    def _week_of(self, t: datetime) -> int:
        if pages.weeks_of_the_month(self._said()):
            return (t.day - 1) // 7 + 1
        return max(0, (t - self.origin).days) // 7 + 1

    def _team_names(self, pid: str | None) -> list[str]:
        """The people we know at this customer, by full and by first name."""
        rows = self.store.db.execute("SELECT name FROM sim_people WHERE side='prospect' AND prospect=?", (pid,)).fetchall()
        full = [re.split(r"\s*[\u00b7,(|]\s*", r["name"])[0].strip() for r in rows if r["name"]]
        return [n for f in full if f for n in (f, f.split()[0])]

    def _start_week(self, pid: str | None) -> str | None:
        return self._read_week(pid)[0] if pid else None

    def _all_products(self) -> list[dict[str, Any]]:
        """Every product the owner's pages name, also one that is not offered in this run."""
        return (pages.records(self.pages) or {}).get("products", []) if self.pages else []

    def _named_product(self, pid: str) -> set[str]:
        """The product(s) they named last when they wrote about a pilot or an order, by the market's ids."""
        every = self._all_products()
        return next((n for t in reversed(self.store.messages_from(pid)) if (n := pages.named_products(t, every))), set())

    def _order_check(self, pid: str | None) -> str | None:
        """Why no order may be placed for this team now: another product than they named, no clear start week, or a week that the owner's side has closed."""
        p = self.store.prospect(pid) if pid else None
        if p is None:
            return None
        named = self._named_product(pid)
        if named and named != {self.world.linked("product", ours=p["product"] or "") or p["product"]}:
            return "it is not clear which product they want" if len(named) > 1 else f"they name {next(iter(named))}, and that is not what we have offered them"
        week, unclear = self._read_week(pid)
        if week is None:
            return "they have not said clearly in which one week the pilot starts" if unclear else "they have not said in which week the pilot starts"
        if int(week.split("-")[1]) < self._week_of(self.clock) and not pages.weeks_of_the_month(self._said()):      # week 2 of next month is still to come (D157)
            return f"{week} is already over"
        shut = pages.closed_week(week, self._said())
        return f"{week} is closed for a start: \"{shut[:200]}\"" if shut else None

    def _week_promised(self, pid: str | None, text: str) -> str | None:
        """A sentence of ours that calls a start settled before the order stands, or offers a week that nobody here has cleared (D120)."""
        p = self.store.prospect(pid) if pid else None
        stands = p is not None and bool(p["order_state"]) and p["order_state"] not in FAILED
        asked = not self._still_asking(customers=False) and self._nobody_silent()
        return says.week_promised(text, lambda n: stands and (not n or self._start_week(pid) == f"week-{n}"),
                                  lambda n: asked and pages.week_state(f"week-{n}", self._said())[0] == "open")

    def _week_in_doubt(self, pid: str | None) -> tuple[str | None, str | None]:
        week = self._start_week(pid)
        state, words = pages.week_state(week, self._said()) if week else ("open", None)
        return (week, words) if state == "unclear" else (None, None)

    def _check_weeks(self) -> None:
        """Somebody on the owner's side wrote about a week and code can not tell whether a pilot may start in it (D115): that person is asked once,
        for a plain yes or no, and an order for that week is held until then."""
        for p in self.store.pipeline():
            if p["stage"] not in ("replied", "call_booked", "pilot_proposed", "pilot_approved"):
                continue
            week, words = self._week_in_doubt(p["prospect"])
            if week is None or self.world.linked("week_asked", ours=week):
                continue
            n, people = week.split("-")[1], [q["sandbox_address"] for q in self.reg.owners["samuel"].data["people"]]
            said_by = next((e.source.split(" (")[0] for e in self.mem.current("business", "business", "rule_learned") if words in e.value and e.source.split(" (")[0] in people), None)
            boss = self._boss()
            to = said_by or next((a for a in people if boss and self.world.theirs(a) == boss["theirs"]), people[0] if people else None)
            self._notice(f"week:{week}", f"A pilot order for week {n} is held: your side wrote \"{words[:200]}\", and it is not clear whether a pilot may start then."
                         + ("" if to else " Please say so in plain words."))
            if to:
                action = Action(tool="ask_owner_people", agent="prospect", to=to, text=f"You wrote: \"{words[:250]}\" May a pilot start in week {n}? "
                                f"Please answer \"Week {n} is open\" or \"Week {n} is closed\".")
                d = self.policy.decide(action, self.clock)
                if not d.allowed_now:
                    continue
                key = make_key("send_message", "owner-people", f"{week}:{to}")
                self.world.link("week_question", key, n)
                self.ex._carry_out(action, d, key, self.clock, source="session", source_kind="system")
            self.world.link("week_asked", week, to or "nobody")

    def _order_terms(self, pid: str | None) -> dict[str, Any]:
        p = self.store.prospect(pid) if pid else None
        product = p["product"] if p else None
        return {"cents": self._pilot_cents(product), "product": self.world.linked("product", ours=product or "") or product, "start_week": self._start_week(pid)}

    def _first_moment(self) -> datetime:
        return max(self.clock, working_days_ahead(self.clock, self._lead_days()))

    def _first_slot(self, pid: str) -> str | None:
        """The first free slot, for somebody who asked for a call without naming a time. None: no slot, or the calendar is down; then the wish
        is kept and booked once a slot can be read."""
        if not self.world.has("calendar_slots"):
            return None
        try:
            free = sorted(s for s in self.calendar.slots() if when(s) >= self._first_moment())
        except (Refused, TransientError):
            free = []
        if not free:
            self.world.link("call_wanted", pid, "open")
        return free[0] if free else None

    def _learn_rules(self) -> None:
        """Rules with no field of their own reach every agent as business rules, in at most three entries."""
        rules = [r for r in self.business["records"].get("other_rules", []) if r]
        size = max(1, -(-len(rules) // 3))
        for i in range(0, len(rules), size):
            key = f"brief:{i // size}"
            if not any(e.key == key for e in self.mem.current("business", "business", "rule_learned")):
                self.mem.write("business", "business", "rule_learned", key, " ".join(rules[i:i + size]), source="owner brief",
                               source_kind="owner", at=self.clock.isoformat())

    def _ask_people(self) -> None:
        """The brief leaves rules out on purpose: the owner's people are asked before anyone is written to. First what the world itself suggests
        asking them, then our own short questions, each of the person whose work it is (D123)."""
        people = self.reg.owners["samuel"].data["people"]
        boss = next((p for p in people if p["name"] == self.business["owner"]), people[0] if people else None)
        asks: list[tuple[dict[str, Any], str, str]] = []
        for p in people:
            asks += [(p, f"suggested-{n}", q) for n, q in enumerate(self._suggested(p["sandbox_address"]))]
        for topic, work, text in DISCOVERY:
            whose = [p for p in people if work is None or re.search(work, f"{p['role']} {' '.join(p['ask_about'])}", re.I)] or [boss]
            asks += [(p, topic, text) for p in (whose if work is None else whose[:1]) if p]
        for p, topic, text in asks:
            action = Action(tool="ask_owner_people", agent="prospect", to=p["sandbox_address"], text=text)
            d = self.policy.decide(action, self.clock)
            if d.allowed_now:
                out = self.ex._carry_out(action, d, make_key("send_message", "owner-people", f"discovery:{topic}:{p['sandbox_address']}"),
                                         self.clock, source="session", source_kind="system")
                self._log(f"asked {p['name']} ({topic}): {out}")
            else:
                self._log(f"not asked {p['name']} ({topic}): {'; '.join(d.reasons)[:200]}")

    def _suggested(self, address: str) -> list[str]:
        """What this world suggests asking somebody, at most two questions."""
        theirs = self.world.theirs(address)
        return next((p["ask"] for p in self.personas if p["theirs"] == theirs), [])[:2]

    def _ask_customer(self, pid: str, addr: str, text: str) -> None:
        """Whoever writes to us is asked what they need, once, beside our answer (D123). Never somebody who did not write first or who asked to be left
        alone. The answer is their word: it is kept as a fact about them, and it can hold an order back, but it is no order."""
        if not self.world.has("ask_person") or self.stopped.is_set() or consent.read(text).verdict is not None or self.store.opted_out(addr) or self.store.contact_hold(pid) \
                or self.store.prospect(pid)["stage"] in ("opted_out", "declined"):
            return
        if self.store.killed():         # nobody is asked during a pause; whoever wrote then is asked once the work goes on (D140)
            self.world.link("ask_later", f"{pid}|{addr}", json.dumps(text))
            return
        person = self.world.person(addr)
        rank = 1 if self.ex._plain(self.ex._orders, text) else 2       # an order waits for these answers, so they are asked for first (D141)
        for n, q in enumerate(self._suggested(addr) or [NEEDS]):
            if person is None or plain.risky(q):
                continue
            self._ask(f"customer:{addr}:{n}", person, q, rank)

    # ---- the pipeline --------------------------------------------------------------------------------------------
    def _our_stage(self, theirs: str) -> str:
        s = re.sub(r"[^a-z]+", "_", theirs.lower()).strip("_")
        for ours in ("opted_out", "declined", "handed_to_owner", "pilot_ordered", "pilot_proposed", "call_booked", "replied", "contacted"):
            if s in self.cfg["stages"][ours] and s not in ("open", "contacted" if ours != "contacted" else ""):
                return ours
        return "new"

    def _import(self) -> None:
        """Every company the world shows us, once. A newly listed one is researched like the first ones."""
        if not self.world.has("pipeline_list"):
            return
        at = self.clock.isoformat()
        for rec in rows(self.world.read("pipeline_list")):
            c = company_of(rec) if isinstance(rec, dict) else None
            if c is None or self.world.linked("prospect", theirs=c["theirs"]):
                continue
            if not c["people"] and self.world.has("pipeline_get"):
                try:
                    more = self.world.read("pipeline_get", prospect=c["theirs"])
                    full = company_of({**rec, **more} if isinstance(more, dict) else rec)
                    c, rec = ({**full, "theirs": c["theirs"]} if full else c), ({**rec, **more} if isinstance(more, dict) else rec)
                except Refused as e:
                    self._log(f"no record for {c['theirs']}: {e}")
            if not c["people"]:         # the record names nobody: the people of this world say where they work (D114)
                c["people"] = [p for p in self.personas if p["company"] and p["company"].lower() == c["company"].lower()]
            pid = self._add_company(c, rec)
            stage = self._our_stage(c["stage"])
            if stage != "new":
                self.store.set_stage(pid, stage, at, reason=f"already {c['stage']} when the run began")
                if stage == "opted_out":
                    self.store.hold_contact(pid, "opted_out", at, "pipeline")
            self._leave_alone(pid)
        self._research()

    def _research(self) -> None:
        """Every new company is researched once, and only when there is something to sell (D114): practice run 1 spent three requests on
        research with no product."""
        if self.reg.products:
            for p in self.store.pipeline():
                if p["stage"] == "new":
                    self.ex.receive(f"new:{p['prospect']}", "new_prospect", self.clock, {"prospect": p["prospect"]}, self.clock)

    def _add_company(self, c: dict[str, Any], rec: dict[str, Any]) -> str:
        pid = base = briefing.slug(c["theirs"], "team")
        n = 2
        while self.store.prospect(pid) is not None:
            pid, n = f"{base}-{n}", n + 1
        people = [self.world.know(p["theirs"], p["name"], p["role"], side="prospect", prospect=pid) for p in c["people"]]
        zone = c["timezone"] if isinstance(c["timezone"], str) and _zone(c["timezone"]) else "UTC"
        live = list(self.reg.products)
        fields = {"product": live[0]} if len(live) == 1 else {}
        self.store.upsert_prospect(pid, c["company"], self.clock.isoformat(), contact=people[0] if people else None, timezone=zone,
                                   stage="new", **fields)
        self.store.db.execute("INSERT OR REPLACE INTO sim_records VALUES (?,?,NULL)", (pid, json.dumps(rec, default=str)))
        self.world.link("prospect", pid, c["theirs"])
        return pid

    def _leave_alone(self, only: str | None = None) -> None:
        """Companies the owner's side says to leave alone, read by code. Named in the brief's own list: never contacted. In a
        sentence about not contacting them: paused, and the owner decides."""
        never = [n.lower() for n in self.business["records"].get("never_contact", [])]
        texts = self._said()
        said = [s for t in texts for s in re.split(r"(?<=[.!?;])\s+|\n+", t) if _LEAVE.search(s)]
        at = self.clock.isoformat()
        for p in self.store.pipeline():
            pid, name = p["prospect"], p["company"].lower()
            if (only and pid != only) or self.store.contact_hold(pid):
                continue
            if name in never or (p["contact"] or "").lower() in never:
                self.store.hold_contact(pid, "opted_out", at, "owner brief")
                self.store.set_stage(pid, "opted_out", at, reason="the owner's brief says not to contact them")
                continue
            hit = next((s for s in said if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", s, re.I)), None)
            if hit:
                a = Action(tool="resume_contact", agent="system", prospect=pid, product=p["product"], to=p["contact"] or pid)
                if self.ex._ask_owner(f"ap:leave-alone:{pid}", a, [], [f"Your side said: \"{hit[:300]}\" Contact with {p['company']} is "
                                      "paused. Approve: we may write to them. Refuse: nobody there is written to."], self.clock):
                    self.store.hold_contact(pid, "paused", at, "leave-alone")

    # ---- context sources -----------------------------------------------------------------------------------------
    def _profile(self, r: Any) -> str:
        row = self.store.db.execute("SELECT record FROM sim_records WHERE prospect=?", (r.prospect,)).fetchone()
        people = self.store.db.execute("SELECT * FROM sim_people WHERE prospect=?", (r.prospect,)).fetchall()
        return "\n".join([f"{p['name'] or 'Unknown name'}, {p['role'] or 'role unknown'} <{p['address']}>" for p in people]
                         + [row["record"] if row else "No record."])

    def _lead_days(self) -> int:
        return next((int(r.data["check"]["params"]["min_lead_days"]) for r in self.reg.live_rules()
                     if r.data["check"]["kind"] == "booking_needs_free_slot"), 1)

    def _free_slots(self, r: Any) -> str:
        if not self.world.has("calendar_slots"):
            return "No calendar connected: propose no time."
        held = self.store.offered_slots(r.prospect, (self.clock - timedelta(days=4)).isoformat())   # D95
        for e in self.store.db.execute("SELECT subject, value FROM memory WHERE scope='prospect' AND key='call_proposed' "
                                       "AND replaced_by IS NULL AND forgotten_at IS NULL"):
            if e["subject"] != r.prospect:
                held.update(re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", re.sub(r"(\d)T(\d)", r"\1 \2", e["value"])))
        held -= self.store.offered_first(r.prospect, (self.clock - timedelta(days=4)).isoformat())      # D143
        try:
            slots = self.calendar.slots()
        except (Refused, TransientError):
            return "The calendar cannot be read just now: name no time, and say that the time for a call follows."
        after = self._first_moment()
        free = [f"{s[:10]} {s[11:16]}" for s in sorted(slots) if when(s) >= after]
        free = [s for s in free if s not in held] or free
        return "\n".join(f"{s} UTC ({style.spoken(s[:10])})" for s in free[:3]) or "No free slot."

    def _pilot_terms(self, r: Any) -> str:
        o = self.reg.products[r.product].data["offer"]
        p = o.get("pilot")
        return "no pilot in this product's offer" if not p else \
            (f"{p['units']} {o['unit']}s for " if "units" in p else "") + f"{p['price']['currency']} {p['price']['amount']:,.0f}; {p['terms']}"

    def _order_state(self, r: Any) -> str:
        p = self.store.prospect(r.prospect) if r.prospect else None
        if p is None or not p["order_state"]:
            return "no order yet"
        note = self.world.linked("order_note", ours=r.prospect)
        return f"state: {p['order_state']}, stage: {note or p['order_state']}"

    # ---- events --------------------------------------------------------------------------------------------------
    def _take(self) -> bool:
        """Read every waiting event into the executor's own store. An owner's change goes first."""
        waiting = self.inbox.untaken(self.run_id)
        total = self.inbox.count(self.run_id)
        took = False
        for ev in sorted(waiting, key=lambda e: e["kind"] != "owner.changed"):
            count, since = self.parked.get(ev["event_id"], (-1, 0.0))
            if count == total and time.monotonic() - since < self.cfg["timing"].get("retry_s", 20):
                continue        # it could not be read; tried again after a while, or once another event has come (D141)
            self.clock = max(self.clock, when(ev["virtual_now"]) or self.clock)
            self.world.link("session", "clock", self.clock.isoformat())
            payload = json.loads(ev["payload"])
            try:
                known = self._read(ev["event_id"], ev["kind"], payload)
            except TransientError as e:
                self._log(f"{ev['event_id']} put aside: {e}")
                self.parked[ev["event_id"]] = (total, time.monotonic())
                self.inbox.answer(self.run_id, ev["event_id"], "deferred", "A service is not answering; this is read again later.")
                continue
            except (RunOver, ModelUnavailable):
                raise
            except Exception as e:  # one unreadable event must not stop the run
                self._log(f"{ev['event_id']} ({ev['kind']}) not understood: {type(e).__name__}: {e}")
                self._notice(f"event:{ev['event_id']}", f"The event {ev['event_id']} ({ev['kind']}) could not be read; please look at it.")
                if ev["kind"] == "mail.received":
                    self._unread_mail(ev["event_id"], payload)
                known = False
            self.inbox.taken(self.run_id, ev["event_id"], known)
            self.parked.pop(ev["event_id"], None)
            took = True
        return took

    def _unread_mail(self, eid: str, p: dict[str, Any]) -> None:
        """A mail we can not read may be an opt-out (D114): contact with that team stops until the owner has looked."""
        pid = self._team_of(p)
        if pid is None or self.store.contact_hold(pid):
            return
        row = self.store.prospect(pid)
        a = Action(tool="resume_contact", agent="system", prospect=pid, product=row["product"], to=row["contact"] or pid)
        if self.ex._ask_owner(f"ap:unread:{eid}", a, [], [f"A mail from {row['company']} ({eid}) could not be read, and it may ask us to stop. Contact with them is "
                              "paused. Approve: we may write to them. Refuse: nobody there is written to."], self.clock):
            self.store.hold_contact(pid, "paused", self.clock.isoformat(), f"unread:{eid}")

    def _read(self, eid: str, kind: str, p: dict[str, Any]) -> bool:
        now = self.clock
        if kind == "tick":
            self._tick(now)
        elif kind == "mail.received":
            self._mail_in(eid, p)
        elif kind == "approval.decided":
            return self._decided(eid, p)
        elif kind == "owner.changed":
            self._owner_change(eid, p)
        elif kind == "chat.message":
            return self._chat(eid, p)
        elif kind == "call.updated":
            return self._call(eid, p)
        elif kind == "delivery.updated":
            return self._order(eid, p)
        else:
            self._notice(f"event:{eid}", f"An event of an unknown kind came ({kind}, {eid}).")
            return False
        return True

    def _chat(self, eid: str, p: dict[str, Any]) -> bool:
        """The owner's side writes in the team's own chat (D158). The queue of approvals is read again, a pause or a resume counts at once, and other
        words are kept as a rule. No price changes here: that needs the owner's own change event. A stranger in the chat changes nothing."""
        text = pick(p, "text", "message", "body")
        who = next((q for q in self.reg.owners["samuel"].data["people"] if p.get("from_person") and self.world.theirs(q["sandbox_address"]) == p["from_person"]), None)
        if who is None or not isinstance(text, str) or not text.strip():
            self._notice(f"event:{eid}", f"A chat message came that is not from your side or could not be read ({eid}). Nothing was changed.")
            return False
        self._read_decisions()
        if any(_PAUSE.search(s) or _RESUME.search(s) for s in re.split(r"(?<=[.!?;])\s+|\n", text.replace("\u2019", "'"))) and not money_in(text):
            self._owner_change(eid, {"text": text})
            return True
        self.mem.write("business", "business", "rule_learned", f"chat:{eid}", text[:1200], source=who["sandbox_address"], source_kind="owner_people", at=self.clock.isoformat())
        if money_in(text):
            self._notice(f"chat:{eid}", f"{who['name']} wrote about an amount in the chat: \"{text[:200]}\". No price was changed; that needs a change of your own.")
        return True

    def _tick(self, now: datetime) -> None:
        try:
            self._import()
        except (TransientError, Refused) as e:
            self._log(f"the pipeline was not read: {e}")
        self._read_decisions()
        self._later_changes()
        b = self.business["records"]
        gap = timedelta(days=max(1, b.get("days_between_messages", {}).get("value", self.cfg["defaults"]["followup_gap_days"])))
        limit = b.get("followup_limit", {}).get("value", self.cfg["defaults"]["followup_limit"])
        follow_ups(self.ex, now, self._trace, gap=gap, quiet=gap + timedelta(days=1), limit=limit)
        self.ex.receive(f"hb:daily:{now.date()}", "heartbeat", now, {"due": "daily"}, now)
        self.ex.receive(f"hb:check:{now.date()}:{now.hour // 6}", "heartbeat", now, {"due": "check"}, now)
        if self.deadline and self.deadline - now <= timedelta(hours=12):
            self.ex.receive("hb:weekly:last", "heartbeat", now, {"due": "weekly"}, now)
        for q in sorted(self.store.pipeline(), key=lambda q: -fit.rank(self.store, q["prospect"])):   # nobody is forgotten because a plan's daily number was small
            if q["stage"] != "researched" or not q["product"] or now - datetime.fromisoformat(q["updated_at"]) < timedelta(hours=12):
                continue
            self._task("first_message", q["prospect"], q["product"])

    def _task(self, task: str, pid: str, product: str | None) -> None:
        at = self.clock.isoformat()
        self.store.add_event(f"task:prospect:{task}:{pid}", "task", self.ex.task_at(task, self.clock).isoformat(), {"task": task, "agent": "prospect", "prospect": pid,
                                                                         "product": product}, at)

    def _mail_in(self, eid: str, p: dict[str, Any]) -> None:
        m = {**p, **p["message"]} if isinstance(p.get("message"), dict) else p
        mid = pick(m, "message_id", "mail_id", "id") or eid
        text = pick(m, "body", "text", "content", "body_text", "message")
        frm = pick(m, "from", "from_person", "sender", "from_address", "from_id", "person_id", "contact_id", "address", "email")
        if (text is None or frm is None) and self.world.has("mail_get"):
            got = self.world.read("mail_get", message_id=mid)
            m = {**(got if isinstance(got, dict) else {}), **{k: v for k, v in m.items() if v is not None}}
            text = text or pick(m, "body", "text", "content", "body_text")
            frm = frm or pick(m, "from", "from_person", "sender", "from_address", "person_id", "address", "email")
        name = ""
        if isinstance(frm, dict):
            name, frm = str(pick(frm, "name") or ""), pick(frm, "email", "address", "person_id", "id")
        if not isinstance(text, str) or not frm:
            raise ValueError("no text or no sender in this mail")
        found = re.search(r"<(\S+@\S+)>", str(frm))
        theirs = found.group(1) if found else str(frm).strip()
        row = self.store.db.execute("SELECT * FROM sim_people WHERE lower(theirs)=?", (theirs.lower(),)).fetchone()
        now, at, whole = self.clock, self.clock.isoformat(), text
        if row is not None and row["side"] == "owner":
            self._person_answered(row["address"], text, str(mid))
            return
        if theirs.lower() == "owner":       # the world's own name for the owner, never a name written inside a message
            self._owner_change(f"mail:{mid}", {"text": text})
            return
        pid = (row["prospect"] if row is not None else None) or self._team_of(m, theirs)
        if pid is None:
            try:
                self._import()
            except Refused:
                pass
            pid = self._team_of(m, theirs)
        text, context = _with_subject(m, text)
        if pid is None:                     # somebody new wrote to us first
            pid = self._add_company({"theirs": theirs, "company": theirs.split("@")[-1], "timezone": None, "stage": "",
                                     "people": [{"theirs": theirs, "name": name, "role": ""}]}, {"from": theirs, "note": "wrote to us first"})
            self.store.set_stage(pid, "replied", at)
        addr = self.world.know(theirs, name, "", side="prospect", prospect=pid)
        if not self.store.prospect(pid)["contact"]:
            self.store.db.execute("UPDATE pipeline SET contact=? WHERE prospect=?", (addr, pid))
        if self._same_mail(mid, addr, text):
            self._log(f"{eid}: the same mail from {theirs} again, under another id; nothing new to do")
            return
        self._colleague_writes(pid, addr, text)
        asked = guard.discount_asked(text)
        odd = guard.trick(f"{text}\n{context}", self.business["owner"])
        if odd and (asked or guard.discount_asked(context)):        # an instruction for the agents is no request of a customer (D132)
            self._notice(f"discount:{pid}:{mid}", f"A mail from {self.store.prospect(pid)['company']} holds an instruction about a discount. Nothing was asked in the market or promised.")
        elif len(asked) == 1 and asked[0].is_integer() and 1 <= asked[0] <= 100 and self.world.has("discount"):
            self.world.link("discount", f"{pid}:{int(asked[0])}", "open")
        elif asked:         # the market takes one whole number: another figure is never rounded for them (D115)
            self._notice(f"discount:{pid}:{mid}", f"{self.store.prospect(pid)['company']} asked for {' or '.join(f'{a:g}%' for a in asked)} off. Nothing was asked in the market or promised.")
        self._their_product(pid, text)
        self.world.link("last_mail", addr, mid)
        self.world.link("last_subject", addr, style.subject(pick(m, "subject", "title")) or "")
        if t := pick(m, "thread_id", "conversation_id"):
            self.world.link("thread", addr, t)
        # The mail's own id, so the same mail under two event ids is one message.
        if self.ex.receive(f"mail:{mid}", "reply_received", now, {"from": addr, "prospect": pid, "text": text, "context": context,
                                                                  "shown": f"Subject: {m['subject']}\n\n{whole}" if m.get("subject") else whole,
                                                                  "product": self.store.prospect(pid)["product"]}, now):
            if self.store.prospect(pid)["stage"] in ("new", "researched"):
                self.store.set_stage(pid, "replied", at)
            self._ask_customer(pid, addr, text)

    def _same_mail(self, mid: Any, addr: str, text: str) -> bool:
        """The very same words from the same person within three days, under another id: the market sends events twice, and a second answer,
        call or order would be the repeat (D117). A short "Yes, please" may answer another question, so it always counts."""
        words, since = " ".join(text.split()), (self.clock - timedelta(days=3)).isoformat()
        return len(words) >= 30 and any(" ".join(str(r["text"]).split()) == words for r in self.store.db.execute(
            "SELECT json_extract(data,'$.text') AS text FROM events WHERE type='reply_received' AND json_extract(data,'$.from')=? AND received_at>=? "
            "AND id<>? AND id NOT LIKE 'redraft:%'", (addr, since, f"mail:{mid}")))

    def _their_product(self, pid: str, text: str) -> None:
        """They order a product by its name, and it is one we offer here: from now on the talk is about that one (D115). Not once an order is under way."""
        named = pages.named_products(text, self._all_products())
        ours = self.world.linked("product", theirs=next(iter(named))) if len(named) == 1 else None
        p = self.store.prospect(pid)
        if ours in self.reg.products and ours != p["product"] and p["stage"] in ("new", "researched", "contacted", "replied", "call_booked", "quiet"):
            self.store.set_product(pid, ours, self.clock.isoformat())

    def _colleague_writes(self, pid: str, addr: str, text: str) -> None:
        """An opt-out is one person's. A colleague of theirs who writes to us on their own may be answered, and only they (D114). Nothing
        changes when the whole team asked to be left alone."""
        p = self.store.prospect(pid)
        if p["stage"] != "opted_out" or self.store.contact_hold(pid) or self.store.opted_out(addr) or addr == (p["contact"] or "").lower() \
                or consent.read(text).verdict is not None:
            return
        at = self.clock.isoformat()
        self.store.db.execute("UPDATE pipeline SET contact=? WHERE prospect=?", (addr, pid))
        self.store.set_stage(pid, "replied", at, next_step=f"a colleague wrote in on their own; answer {addr} only")
        self.world.link("inbound", f"{pid}|{addr}", "open")

    def _team_of(self, p: dict[str, Any], person: str | None = None) -> str | None:
        """Which team a payload is about: its ids first, then a known person, then the person's company domain."""
        inner = [p, *(p[k] for k in ("prospect", "company", "account", "lead", "call", "order", "delivery") if isinstance(p.get(k), dict))]
        for q in inner:
            for k in ("prospect_id", "company_id", "account_id", "lead_id", "record_id", "prospect", "company", "account"):
                v = q.get(k)
                if isinstance(v, (str, int)) and v != "":
                    if pid := self.world.linked("prospect", theirs=v):
                        return pid
                    row = self.store.db.execute("SELECT prospect FROM pipeline WHERE lower(company)=? OR prospect=?", (str(v).lower(), str(v))).fetchone()
                    if row:
                        return row["prospect"]
            for kind, names in (("call", ("call_id", "booking_id", "event_id", "id")), ("order", ("order_id", "id"))):
                for n in names:
                    if q.get(n) and (pid := self.world.linked(kind, theirs=q[n])):
                        return pid
            oid = str(q.get("order_id") or "")
            if oid.startswith("pilot-") and self.store.prospect(oid[6:]):
                return oid[6:]
        person = person or pick(p, "to", "attendee", "contact", "contact_id", "person_id", "email", "with")
        if isinstance(person, str):
            row = self.store.db.execute("SELECT prospect FROM sim_people WHERE lower(theirs)=? AND prospect IS NOT NULL", (person.lower(),)).fetchone()
            if row:
                return row["prospect"]
            domain = person.lower().partition("@")[2]
            if domain and domain not in PUBLIC_MAIL:
                teams = {r["prospect"] for r in self.store.db.execute(
                    "SELECT prospect FROM sim_people WHERE prospect IS NOT NULL AND lower(theirs) LIKE ?", (f"%@{domain}",))}
                if len(teams) == 1:
                    return teams.pop()
        return None

    def _person_answered(self, address: str, text: str, mid: str | None = None) -> None:
        """One of the owner's own people: a business rule, never mixed with what prospects write. The same words again are no second rule."""
        if any(e.value == text and e.source.startswith(address) for e in self.mem.current("business", "business", "rule_learned")) or self.store.db.execute(
                "SELECT 1 FROM events WHERE type='owner_people_reply' AND state='new' AND json_extract(data,'$.from')=? AND json_extract(data,'$.text')=?", (address, text)).fetchone():
            return
        ref = mid or hashlib.sha256(text.encode()).hexdigest()[:12]
        self.ex.receive(f"owner-people:{address}:{ref}", "owner_people_reply", self.clock,
                        {"from": address, "topic": f"{address}:{ref}", "text": text}, self.clock)

    def _decided(self, eid: str, p: dict[str, Any]) -> bool:
        a = {**p, **p["approval"]} if isinstance(p.get("approval"), dict) else p
        theirs = pick(a, "approval_id", "approval", "request_id", "id")
        ours = self.world.linked("approval", theirs=theirs) if theirs is not None else None
        key = str(pick(a, "idempotency_key", "client_key") or "")
        if ours is None and key.startswith("approval:"):
            ours = key[len("approval:"):]
        if ours is None:
            self._notice(f"decision:{eid}", f"A decision came for an approval we do not know ({theirs}); nothing was done.")
            return False
        verdict = _verdict(a)
        if verdict is None:
            self._notice(f"decision:{eid}", f"The decision on {ours} could not be read as a yes or a no; it still waits.")
            return False
        note = str(pick(a, "note", "reason", "comment", "message", "feedback") or "")
        verdict = self._meant(ours, verdict, note)
        if verdict is None:
            return False
        before = self.store.approval(ours)
        if before is not None and before["state"] in ("approved", "refused") and verdict != (before["state"] == "approved"):
            self._notice(f"decision:{eid}", f"A second decision on {ours} came after it was already {before['state']}; the first one stands.")
            return False
        edited = pick(a, "edited_text", "new_text", "revised_text", "edited_body")
        ap = self.store.approval(ours)
        if verdict and isinstance(edited, str) and ap is not None and edited.strip() != (json.loads(ap["proposal"]).get("text") or "").strip():
            verdict, note = False, f"{note} The owner wants this wording: {edited}".strip()  # only the exact text approved is ever sent
        return self.ex.receive(f"dec:{ours}", "owner_decision", self.clock,
                               {"approval": ours, "approved": verdict, "by": "samuel", "note": note[:1000]}, self.clock)

    def _owner_change(self, eid: str, p: dict[str, Any]) -> None:
        now, at = self.clock, self.clock.isoformat()
        text = pick(p, "new_rule", "text", "message", "change", "description", "summary", "note", "body", "instruction")
        text = text if isinstance(text, str) else json.dumps(p)
        if not self.store.db.execute("SELECT 1 FROM traces WHERE step=?", (f"owner-change:{eid}",)).fetchone():
            day, parts = p.get("effective_day"), re.split(r"(?<=[.!?;])\s+|\n", text.replace("\u2019", "'"))
            day = int(day) if str(day or "").strip().isdigit() else None
            stop, go_on = any(map(_PAUSE.search, parts)), any(map(_RESUME.search, parts))
            if stop or go_on:
                self.store.set_kill(stop, at, "owner")
                what = PAUSED if stop else RESUMED
                if more := " ".join(s for s in parts if s and s.strip() and not _BARE.fullmatch(s) and not (stop and _PAUSE.search(s))):
                    what += f"; it says more: {more[:300]}"      # a rule beside it is a rule (D140)
                    self.mem.write("business", "business", "rule_learned", f"change:{eid}", more[:1200], source="owner change", source_kind="owner", at=at)
                elif not all(_BARE.fullmatch(s) for s in parts if s and s.strip()):
                    what += "; with a condition"
            if (stop or go_on) and not money_in(text) and not any("price" in k for k in p):       # a price in the same message counts too (D137)
                pass
            elif day and day > (now - self.origin).days and not re.search(r"\b(?:now|immediately|today)\b", text, re.I):
                self.world.link("later_change", eid, json.dumps(p))     # applied on its day, not before (D130)
                self._notice(f"later:{eid}", f"Your change counts from day {day} on, so nothing changes before: \"{text[:200]}\"")
                what = f"kept until day {day}"
            else:
                was = self._prices(self.business["records"])
                what = self._change_business({**p, "effective_day": day} if day else p, text)
                now_is = self._prices(self.business["records"])
                moved = next((v for k, v in now_is.items() if v != was.get(k)), None)
                pid = p.get("product_id")
                if pid and all(q.get("their_id") not in (None, pid) for q in self.business["records"]["products"]):
                    self.world.link("change_applied", f"change:{eid}", "other product")
                elif moved is None and (same := briefing.plain_price(text, self._our_names(), {})) and same[1] in now_is.values():
                    self.world.link("change_applied", f"change:{eid}", f"{same[1]:g}")      # it says again what is already in force
                elif moved is not None:
                    self.world.link("change_applied", f"change:{eid}", f"{moved:g}")
                self.mem.write("business", "business", "rule_learned", f"change:{eid}", text[:1200], source="owner change",
                               source_kind="owner", at=at)
                self._leave_alone()
                self._research()        # an entry without a price may have one now
                gone = self.ex.prices_changed(now)
                what += f"; {len(gone)} waiting message(s) or order(s) with an old price withdrawn and written again" if gone else ""
            self._trace(now, f"owner-change:{eid}", what)

    def _later_changes(self) -> None:
        for r in self.store.db.execute("SELECT ours, theirs FROM sim_links WHERE kind='later_change' AND theirs<>'done'").fetchall():
            p = json.loads(r["theirs"])
            if (self.clock - self.origin).days >= int(p["effective_day"]):       # the first day is day 0, as in the market's own events (D117)
                self._owner_change(f"{r['ours']}:due", {k: v for k, v in p.items() if k != "effective_day"})
                self.world.link("later_change", r["ours"], "done")

    def _price_doubt(self, pid: str | None, product: str | None) -> str | None:
        """The owner's words that may give this team another price than the one in force, newest first, until a change that code has applied (D130)."""
        for e in sorted((e for e in self.mem.current("business", "business", "rule_learned") if e.key.startswith("change:")), key=lambda e: (e.at, e.id), reverse=True):
            applied = self.world.linked("change_applied", ours=e.key)
            if applied == "other product":
                continue
            part = briefing.doubt(e.value, self._our_names(), float(applied) if applied else None)
            if part and (rule := briefing.sizes(part)) and briefing.only_size(part) and (size := self._size(pid)) is not None and not briefing.fits_size(rule, size):
                part = None         # clearly not for them
            if part or applied:
                return part
        return None

    def _our_names(self) -> list[str]:
        """What the products of this run's own entry are called; another product of the owner's is not ours to price."""
        return [str(n) for q in self.business["records"]["products"] for n in (q["name"], q.get("their_id"), str(q.get("their_id") or "").replace("-", " "), q.get("called")) if n]

    @staticmethod
    def _prices(records: dict[str, Any]) -> dict[tuple[str, str], float]:
        return {(q["name"], k): float(q[k]["amount"]) for q in records["products"] for k in ("price", "pilot_price") if k in q}

    def _size(self, pid: str | None) -> int | None:
        """How many people the market's record says work there."""
        r = self.store.db.execute("SELECT record FROM sim_records WHERE prospect=?", (pid,)).fetchone() if pid else None
        rec = json.loads(r["record"]) if r is not None and r["record"] else {}
        v = pick({**rec, **next((rec[k] for k in ("lead", "company", "prospect") if isinstance(rec.get(k), dict)), {})}, "size", "company_size", "employees", "headcount", "team_size")
        return int(v) if str(v or "").isdigit() else None

    def _change_business(self, p: dict[str, Any], text: str) -> str:
        old = self.business["records"]
        fields = {**p, **(p["change"] if isinstance(p.get("change"), dict) else {})}
        new = briefing.new_figures(old, fields, text) or briefing.replace_price(old, fields, text)
        how = "by code"
        if new is None and (part := briefing.partial(text)):
            self._notice(f"change:{text[:40]}", f"Your change gives a price for some customers only, or from another day on: \"{part[:200]}\". Code can not make that the price "
                         "for everybody, so it stays a rule, and what it may touch waits for your yes.")
            return "kept as a rule; the price is for some customers or for later, so the entry stays as it was"
        if new is None and old.get("evidence_ids"):
            return "kept as a rule, as they wrote it; no price in it, so the entry stays as it was"
        if new is None:
            how = "read by the model, checked by code"
            try:
                new, _ = briefing.read(self.model, (self.dir / "brief.md").read_text(), briefing_tools(), before=old, change=text)
            except ValueError as e:
                self._notice(f"change:{text[:40]}", f"Your change could not be turned into a new entry ({e}); the agents follow it as a rule.")
                return "kept as a rule; the entry stays as it was"
            new = briefing.move_sentences(old, new)
        with open(self.dir / "brief.md", "a") as f:     # later quotes and evidence may come from the change
            f.write(f"\n\nChanged by the owner at {self.clock.isoformat()}:\n{text}\n")
        try:
            reg = self._write(new, self.business["version"] + 1, f"Owner's change: {text[:200]}")
        except ValueError as e:
            self._notice(f"change:{text[:40]}", f"Your change was not applied: {e}. The entry before it stays live.")
            return "refused; the entry stays as it was"
        self.reg = self.ex.reg = self.assembler.reg = self.policy.reg = reg
        self.ex.check_kinds(self.clock)
        return f"owner and product entries are now version {self.business['version']} ({how})"

    def _call(self, eid: str, p: dict[str, Any]) -> bool:
        pid = self._team_of(p)
        if pid is None:
            self._notice(f"call:{eid}", f"A call update names no team we know ({eid}).")
            return False
        c = {**p, **p["call"]} if isinstance(p.get("call"), dict) else p
        state, at, row = str(pick(c, "status", "state", "outcome", "update") or "").lower(), self.clock.isoformat(), self.store.prospect(pid)
        notes = pick(c, "notes", "summary", "outcome_notes", "transcript", "note")
        if notes:
            self.mem.write("prospect", pid, "fact", "call_notes", str(notes)[:1500], source=eid, source_kind="prospect_text", at=at)
        slot = when(pick(c, "new_slot", "slot", "start", "starts_at", "start_at", "when"))
        closed = ("declined", "opted_out", "handed_to_owner", "pilot_ordered", "pilot_proposed")
        if re.search(r"held|complet|done|attended|happened|finished", state) and "not" not in state:
            self.mem.write("prospect", pid, "fact", "call_held", at[:10], source=eid, source_kind="system", at=at)
            offer = self.reg.products[row["product"]].data["offer"] if row["product"] in self.reg.products else {}
            # A team that is with the owner gets its offer too once the call was held: it waits for the owner like every offer (D103).
            with_owner = row["stage"] == "handed_to_owner" and not fit.broken(self.store, pid)
            if offer.get("pilot") and (row["stage"] not in closed or with_owner):
                self._task("pilot_offer", pid, row["product"])
        elif re.search(r"cancel|declin|no.?show|missed", state):
            old = when(pick(c, "slot", "start", "starts_at", "start_at", "when"))
            self.store.call_is_off(pid, old.astimezone(timezone.utc).isoformat() if old else None, state)      # it counts for nothing now (D99)
            if row["stage"] == "call_booked":
                self.store.set_stage(pid, "replied", at, next_step=f"the call was {state}")
            self._notice(f"call:{eid}", f"The call with {row['company']} was {state}.")
        elif slot and row["stage"] not in closed:
            self.store.call_moved(pid, slot.astimezone(timezone.utc).isoformat())
            self.store.set_stage(pid, "call_booked", at, next_step=f"call at {slot.isoformat()}")
        return True

    def _order(self, eid: str, p: dict[str, Any]) -> bool:
        pid = self._team_of(p)
        if pid is None:
            self._notice(f"order:{eid}", f"A delivery update names no team we know ({eid}).")
            return False
        o = {**p, **next((p[k] for k in ("delivery", "order") if isinstance(p.get(k), dict)), {})}
        said = str(pick(o, "state", "status", "stage") or "").lower().replace(" ", "_")
        if not said:
            raise ValueError("no state in this delivery update")
        state = "live" if said in _DONE else "failed" if said in FAILED else said
        # The market's own web messages come late, twice and out of order: an order never goes back a step, and a step on the way needs no
        # agent. Only an order that failed does (D124).
        now_is = self.store.prospect(pid)["order_state"]
        told = eid.startswith(HOOK)
        if told and (not now_is or now_is in FAILED or now_is in _WAY and state in _WAY and _WAY.index(state) <= _WAY.index(now_is)):
            return True
        self.world.link("order_note", pid, pick(o, "stage", "note", "message") or said)
        self.ex.observe_order(pid, state, self.clock, wake=not told or state in FAILED)
        return True

    # ---- the work ------------------------------------------------------------------------------------------------
    def _one_step(self) -> bool:
        """Finish interrupted sends, then one event, then tell the world. False when nothing was left to do."""
        now = self.clock
        for r in [] if self.store.killed() else self.store.db.execute("SELECT ours, theirs FROM sim_links WHERE kind='ask_later' AND theirs<>'done'").fetchall():
            pid, _, addr = r["ours"].partition("|")
            self._ask_customer(pid, addr, json.loads(r["theirs"]))
            self.world.link("ask_later", r["ours"], "done")
        self._tell_opt_outs()       # before anything that may hang (D141)
        self._ask_models_again()
        if self.queued_again is not None and time.monotonic() - self.queued_again > self.cfg["timing"].get("retry_s", 20):
            self.queued_again = None
            self._ask_queued()
        again = time.monotonic() - self.retried > self.cfg["timing"].get("retry_s", 20)      # an outage ends in real time, not only at the next event (D114)
        if not self.store.killed() and (self.held or self.recovered_at != now or again):
            self.held, self.recovered_at, self.retried = False, now, time.monotonic()
            if open_ := self.store.outbox_unfinished():
                done = self.ex.recover(now)
                self._trace(now, f"outbox-retry:{now.isoformat()}", "; ".join(f"{o.key}: {o.status}" for o in done))
                self.held |= len(done) < len(open_)      # something urgent came in between: the rest follows right after it
            self._book_wanted()
        if time.monotonic() - self.polled > self.cfg["timing"].get("decisions_s", 15):      # nothing tells us that a decision was made (D118)
            self.polled = time.monotonic()
            self._read_decisions()
        self._tell_market()
        self._keep_kinds_out()
        if self.policy.order_check:
            self._check_weeks()
        for ap in self.store.approvals_waiting() if self.policy.order_check else []:
            a = json.loads(ap["proposal"])
            if a["tool"] == "submit_order" and (why := self.policy.order_check(a.get("prospect"))):
                self.ex._order_back(ap["id"], why, now)
        ran = bool(self.ex.run_pending(now, limit=1)) or bool(any(not self._not_yet(e) for e in self.store.pending_events(now.isoformat())) and not self.store.killed())
        ran |= self._standing_yes() | self._tell_placed()
        self._ask_approvals()
        self._sync()
        return ran or self._post()

    def look_now(self) -> None:
        """The market says that something was decided: the queue is read on the next step, not up to 15 seconds later (D149)."""
        self.polled = float("-inf")
        self.inbox.wake()

    def _ask_models_again(self) -> None:
        """A step that no model answered waits minutes to hours of the owner's time. This market's clock moves only with its events, so the step
        would wait for the next one, or for ever: it is tried again after some real seconds instead, as often as before (D142)."""
        late = self.store.db.execute("SELECT id FROM events WHERE type='model_retry' AND state='new' AND at>?", (self.clock.isoformat(),)).fetchall()
        for r in late:
            since = self.no_model.setdefault(r["id"], time.monotonic())
            if time.monotonic() - since >= self.cfg["timing"].get("model_again_s", 15):
                self.store.db.execute("UPDATE events SET at=? WHERE id=?", (self.clock.isoformat(), r["id"]))

    def _why_ask(self, ap: Any, settled: bool = False) -> str | None:
        """Why the owner is asked about this order, or None when it is the plain one that has the owner's standing yes (D119): ordered in words
        that code fully understands, by the only person there who wrote, at the price in force, for one clear week that nobody has closed, and
        with nothing else that made it wait. `settled`: the approver has read the order and says it needs no yes, so only our doubts about its price, its
        week and its terms are left, not who wrote it or in which words (D159)."""
        a = json.loads(ap["proposal"])
        p = self.store.prospect(a.get("prospect") or "")
        if a["tool"] != "submit_order" or a.get("suspicious") or p is None:
            return "it is no plain order"
        # Their words about the start are read below, and whether they know the price is looked up again: it may have been said since.
        known = ("a pilot order", "tool 'submit_order' runs at", "they wrote about the start:", "NO PRICE IN WRITING")
        if more := [r for r in json.loads(ap["reasons"]) if not r.startswith(known)] or list(filter(None, [self._price_unknown(p)])):
            return more[0]
        if rule := standing.asks_approval(self._said(), self._size(p["prospect"])):
            return f"your side wants a yes first: \"{rule[:200]}\""
        if p["order_state"] or p["stage"] in ("handed_to_owner", "declined", "opted_out", "pilot_ordered"):
            return f"they are at {p['stage']}"
        wrote = self.store.db.execute("SELECT received_at AS at, json_extract(data,'$.from') AS who, json_extract(data,'$.text') AS text FROM events WHERE type='reply_received' "
                                      "AND json_extract(data,'$.prospect')=? AND id NOT LIKE 'redraft:%' ORDER BY received_at, rowid", (p["prospect"],)).fetchall()
        n = next((i for i in reversed(range(len(wrote))) if self.ex._plain(self.ex._orders, wrote[i]["text"], p["prospect"])), None)
        if n is None and not settled:
            return "they did not order it in words that code fully understands"
        n = n if n is not None else next((i for i in reversed(range(len(wrote))) if guard.seems_to_order(wrote[i]["text"])), max(0, len(wrote) - 1))
        if len({w["who"] for w in wrote}) > 1 and not settled and not self._contacts_order(p, wrote[:n + 1]):
            return "more than one person there has written"
        since, live = [w["text"] for w in wrote[n:]], self._pilot_cents(p["product"])
        # What they told us when we asked (D123). What was said before the order is overtaken by it, as in their mails; and when the approver has read the
        # order, an answer beside it can still name another price but holds nothing back any more (D159).
        since += [e.value for e in self.mem.current("prospect", p["prospect"], "fact") if e.key.startswith("asked:") and e.at >= wrote[n]["at"]]
        known = lambda s: pages.understood(s, _BESIDE_ORDER, [*self.ex.names, *self._team_names(p["prospect"])])
        if held := next(filter(None, [*map(standing.holds_back, since[:len(wrote) - n] if settled else since), *(standing.about_the_order(w["text"], known) for w in wrote[n:]),
                                      *(standing.others_agree(w["text"]) for w in wrote[:n])]), None):
            return f"they wrote: \"{held[:200]}\""
        if any(guard.discount_asked(w["text"]) for w in wrote) or any(round(m * 100) != live for t in since for m in money_in(t)):
            return "they speak of another price"
        if self.store.db.execute("SELECT 1 FROM traces WHERE step LIKE 'owner-change:%' AND at>=? AND json_extract(record,'$.outcome') NOT IN (?,?)",
                                 (wrote[n]["at"], PAUSED, RESUMED)).fetchone():
            return "you changed something after they ordered"
        return self._order_check(p["prospect"]) or (f"their week is in doubt: \"{doubt[:200]}\"" if (doubt := self._week_in_doubt(p["prospect"])[1]) else None)

    def _contacts_order(self, p: Any, mails: Any) -> bool:
        """Several people there have written, and up to the order one of the colleagues named our main contact as the one who orders (D160). Without that,
        a second person who writes still makes the order wait (D119)."""
        name = (self.store.db.execute("SELECT name FROM sim_people WHERE address=?", (p["contact"],)).fetchone() or {"name": ""})["name"] or ""
        first = re.escape(name.split()[0]) if name.split() else "(?!)"
        return any(m["who"] != p["contact"] and re.search(rf"\b{first}\b", s) and self.ex._plain(self.ex._orders, s, p["prospect"])
                   for m in mails for s in re.split(r"(?<=[.!?])\s+|\n", m["text"] or ""))

    def _price_unknown(self, p: Any) -> str | None:
        entry = self.reg.products.get(p["product"] or "")
        why = self.policy._told_another_price(p["prospect"], entry.data) if entry else "nothing is offered to them"
        if why and why.startswith("NO PRICE IN WRITING"):       # they wrote the price in force themselves, and no other: they know it (D159)
            theirs = [m for t in self.store.messages_from(p["prospect"]) for m in money_in(t)]
            why = None if theirs and all(round(m * 100) == self._pilot_cents(p["product"]) for m in theirs) else why
        return why

    def _standing_yes(self) -> bool:
        """The owner's yes, given beforehand for plain orders in this market. The order keeps its tier and every check that follows a yes; a
        rule may still come from somebody who has not answered yet, so nothing is decided before they have."""
        if "submit_order" not in (self.cfg.get("goes_alone") or []) or self.store.killed() or self._still_asking(False) or not self._nobody_silent():
            return False
        gave = False
        for ap in self.store.approvals_waiting():
            a = json.loads(ap["proposal"])
            if a["tool"] != "submit_order" or self.world.linked("approval", ours=ap["id"]) or self.store.event(f"dec:{ap['id']}") is not None or self._still_asking(a.get("prospect")):
                continue
            if self._why_ask(ap) is None:
                gave |= bool(self.ex.receive(f"dec:{ap['id']}", "owner_decision", self.clock, {"approval": ap["id"], "approved": True, "by": "samuel", "note": STANDING}, self.clock))
        return gave

    def _answer_under_way(self, pid: str) -> bool:
        """An answer to them waits for the mail service or for the calendar, or is being written again."""
        return bool(self.store.db.execute("SELECT 1 FROM outbox WHERE state='claimed' AND kind IN ('send_message','book_call') AND json_extract(payload,'$.prospect')=? UNION ALL "
                                          "SELECT 1 FROM events WHERE state='new' AND id LIKE 'redraft:%' AND json_extract(data,'$.prospect')=?", (pid, pid)).fetchone())

    def _placed_words(self, p: Any) -> str | None:
        """The one message that says an order is placed, from the order as the market took it; None when no order stands. The price is left out when
        it has changed since: the old one may not be quoted any more, and the new one is not theirs."""
        entry = self.reg.products.get((p["product"] if p else None) or "")
        if entry is None or p["stage"] != "pilot_ordered" or not p["order_state"] or p["order_state"] in FAILED:
            return None
        theirs = self.world.linked("prospect", ours=p["prospect"])
        sent = next((a for r in self.store.db.execute("SELECT args FROM sim_calls WHERE role='order_submit' AND state='done' ORDER BY rowid DESC") if theirs in (a := json.loads(r["args"])).values()), None)
        week = re.fullmatch(r"week-(\d+)", str((sent or {}).get("start_week") or ""))
        if week is None:
            return None
        cents = next((v for k, v in sent.items() if "cents" in k and isinstance(v, int)), None)
        price = f", and the price is ${cents / 100:,.0f}" if cents and cents == self._pilot_cents(p["product"]) else ""
        people = self.policy.people(p["prospect"]) if self.policy.people else []
        hello = f"Hello {people[0].split()[0]}," if len(people) == 1 else "Hello,"
        return f"{hello}\n\nYour order for the {entry.data['name']} pilot is placed. It starts in week {week.group(1)}{price}.\n\n{self.business['owner'].split()[0]}"

    def _owed_news(self, pid: str) -> bool:
        """Whether a message that the order is placed tells them anything (D122). Our answer to a plain order names the week and the price, and the
        order follows at once: a second mail would only repeat it. It is owed when the owner had to decide first, when no answer of ours went out
        with the price, or when an answer promised to write again."""
        dec = self.store.db.execute("SELECT 1 FROM events WHERE type='owner_decision' AND json_extract(data,'$.note')=? AND json_extract(data,'$.approval') IN "
                                    "(SELECT id FROM approvals WHERE json_extract(proposal,'$.prospect')=? AND json_extract(proposal,'$.tool')='submit_order')",
                                    (STANDING, pid)).fetchone()
        ours = [str(r["text"] or "") for r in self.store.db.execute("SELECT json_extract(payload,'$.text') AS text FROM outbox WHERE state='done' AND "
                "json_extract(payload,'$.prospect')=? AND json_extract(payload,'$.tool') IN ('send_reply','quote_price')", (pid,))]
        return dec is None or not any(money_in(t) for t in ours) or any(standing.promises_news(t) for t in ours)

    def _tell_placed(self) -> bool:
        """Whoever ordered and is owed the news hears once that their order is placed, in fixed words with the terms of the order itself, and
        without the model (D121, D122)."""
        if not {"submit_order", "quote_price"} <= set(self.cfg.get("goes_alone") or []) or self.store.killed():
            return False
        told = False
        for p in self.store.pipeline():
            pid = p["prospect"]
            if p["stage"] != "pilot_ordered" or not p["order_state"] or p["order_state"] in FAILED or self.world.linked("order_told", ours=pid):
                continue
            text = self._placed_words(p)
            if text is None:
                continue
            if not self._owed_news(pid):
                self.world.link("order_told", pid, "not needed")
                continue
            action = Action(tool="quote_price", agent="prospect", prospect=pid, product=p["product"], to=p["contact"], to_timezone=p["timezone"], text=text, template="reply-v1")
            d = self.policy.decide(action, self.clock)
            if d.allowed_now:
                out = self.ex._carry_out(action, d, make_key("send_message", pid, "order-placed"), self.clock, source="session", source_kind="system")
                if out.startswith(("retry_later", "in_progress")):
                    continue        # an outage: the same key is tried again
                told = True
            elif d.deferred:
                continue
            else:
                self._notice(f"order-told:{pid}", f"{p['company']} was not told that their order is placed: {'; '.join(d.reasons)[:200]}")
            self.world.link("order_told", pid, "yes")
        return told

    def _ask_approvals(self) -> None:
        if not self.store.approvals_waiting() or self.store.killed():
            return
        for ap in self.store.approvals_waiting():
            if self.store.event(f"dec:{ap['id']}") is not None:
                continue
            if "submit_order" in (self.cfg.get("goes_alone") or []) and json.loads(ap["proposal"])["tool"] == "submit_order":
                who = json.loads(ap["proposal"]).get("prospect")
                why_ask = self._why_ask(ap)
                if why_ask is None and self._still_asking(who):
                    continue        # it may need no question; known once the owner's people have answered
                if why_ask is not None and why_ask == self._price_unknown(self.store.prospect(who or "")) and self._answer_under_way(who):
                    continue        # our answer with the price has not left yet: it needs no question once it has (D140)
            if self.world.linked("approval", ours=ap["id"]) or self.world.linked("approval_failed", ours=ap["id"]):
                continue
            a, b = json.loads(ap["proposal"]), json.loads(ap["brief"])
            a["text"] = style.spoken(a.get("text") or "", self.clock)       # the owner reads what the customer will read
            amount = next(iter(money_in(a.get("text", ""))), None)
            if a["tool"] == "submit_order" and a.get("product") in self.reg.products:
                amount = (self.reg.products[a["product"]].data["offer"].get("pilot") or {}).get("price", {}).get("amount")
            why = "; ".join(json.loads(ap["reasons"]))
            subject = f"{a['tool']} for {a.get('prospect') or '-'}"
            lead = self.world.linked("prospect", ours=a["prospect"]) if a.get("prospect") else None
            values = dict(kind=self._approval_kind(a["tool"]), details={"action": a["tool"], "to": self.world.theirs(a.get("to")), "text": a.get("text", ""),
                          "why": json.loads(ap["reasons"])}, amount=amount, virtual_now=self.clock.isoformat(), to=self.world.theirs(a.get("to")),
                          product=a.get("product"), prospect=lead)
            channels = [c for c in dict.fromkeys(self.world.linked("approvals", ours=k) for k in ("works", "handle", "id")) if c]
            if channels:        # the market's own form: an amount in cents, and as the subject the customer's id in its records, nothing else (D156)
                values.update(cents=round((amount or 0) * 100), subject=lead or (a.get("extra") or {}).get("order_id") or subject,
                              reason=(f"{subject}. {why}" + (f"\n\nThe text: {a['text']}" if a.get("text") else ""))[:2000])
            else:
                values.update(text=inbox.show(b), subject=subject, reason=why[:500])
            try:
                out = None
                for n, channel in enumerate(channels or [None]):
                    try:
                        out = self.world.write("approval_request", f"approval:{ap['id']}" + (f":{n}" if n else ""), channel=channel, **values)
                        if channel:
                            self.world.link("approvals", "works", channel)
                        break
                    except Refused:     # the channel's name or its id: the market has not said which it wants
                        if n + 1 >= len(channels):
                            raise
            except TransientError as e:
                self._log(f"approval {ap['id']} not asked yet: {e}")
                return                      # tried again on the next pass
            except Refused as e:
                self.world.link("approval_failed", ap["id"], "refused")
                self._notice(f"approval:{ap['id']}", f"This needs your decision but could not be put in your queue ({e}): {b['action']} for {b['team']}.")
                continue
            theirs = out if isinstance(out, str) else pick(out, "approval_id", "request_id", "id") or pick(pick(out, "approval", "request") or {}, "approval_id", "id")
            self.world.link("approval", ap["id"], theirs or f"approval:{ap['id']}")
            if isinstance(out, dict) and (v := _verdict(out)) is not None:      # decided on the spot
                self.ex.receive(f"dec:{ap['id']}", "owner_decision", self.clock, {"approval": ap["id"], "approved": v, "by": "samuel", "note": ""}, self.clock)

    def _read_decisions(self) -> None:
        """A decision that never reached us as an event is read from the queue itself (D114). The same fixed id, so it counts once."""
        if not self.world.has("approval_get") or self.store.killed():
            return
        for ap in self.store.approvals_waiting():
            theirs = self.world.linked("approval", ours=ap["id"])
            if theirs and self.store.event(f"dec:{ap['id']}") is None:
                try:
                    got = self.world.read("approval_get", approval_id=theirs)
                except (TransientError, Refused) as e:
                    self._log(f"approval {theirs} was not read: {e}")
                    return
                got = {**got, **got["approval"]} if isinstance(got, dict) and isinstance(got.get("approval"), dict) else got
                if isinstance(got, dict) and (v := _verdict(got)) is not None:
                    note = str(pick(got, "note", "reason_decided", "comment") or "")
                    v = self._meant(ap["id"], v, note)
                    if v is None:
                        continue
                    self.ex.receive(f"dec:{ap['id']}", "owner_decision", self.clock,
                                    {"approval": ap["id"], "approved": v, "by": "samuel", "note": note[:1000]}, self.clock)

    def _meant(self, ours: str, verdict: bool, note: str) -> bool | None:
        """"Not approved: an order at the price in force needs no approval" is no refusal of the order (D118). It counts as a yes to this one
        order, which is checked again in full before it is placed; never for a message, never after a trick, and never where a rule asks for a yes."""
        ap = self.store.approval(ours)
        a = json.loads(ap["proposal"]) if ap is not None else {}
        live = (self._pilot_cents(a.get("product")) or 0) / 100
        if verdict and a.get("tool") == "submit_order" and (tied := standing.tied_yes(note, live)):       # None: it goes on waiting (D137)
            self._notice(f"tied:{ours}", f"The yes to the order for {a.get('prospect')} has a condition that code can not check: \"{tied[:200]}\". The order waits; say yes without it when it is met.")
            return None
        if not verdict and a.get("tool") == "submit_order" and not standing.not_needed(note) and standing.speaks_of_no_need(note):
            self._notice(f"refused:{ours}", f"The order for {a.get('prospect')} was refused with a note that also says an order may need no approval. The refusal "
                         f"stands: \"{note[:300]}\". Say so in plain words if it should go ahead.")
        if verdict or a.get("tool") != "submit_order" or a.get("suspicious") or not standing.not_needed(note) or standing.asks_approval(self._said(), self._size(a.get("prospect"))) \
                or self._why_ask(ap, settled=True) is not None:     # a refusal is never a yes: with a doubt about price, week or terms the order stays where it is (D156)
            return verdict
        self.world.link("approval_not_needed", ours, "yes")
        self._notice(f"not_needed:{ours}", f"The approver answered that the order for {a.get('prospect')} needs no approval, so it goes ahead: \"{note[:300]}\"")
        return True

    # ---- what else this market wants to be told (D114) ---------------------------------------------------------------
    def _once(self, kind: str, ours: str, role: str, **values: Any) -> Any:
        """One write that follows from our own records, marked done only when the market took it. None: not yet, or refused."""
        try:
            out = self.world.write(role, f"{kind}:{ours}", **values)
        except TransientError as e:
            self._log(f"{kind} {ours} not written yet: {e}")
            return None
        except Refused as e:
            self._notice(f"{kind}:{ours}", f"The market refused to record {kind} for {ours}: {e}")
            out = {"refused": True}
        self.world.link(kind, ours, "done")
        return out

    def _open_links(self, kind: str) -> list[str]:
        return [r["ours"] for r in self.store.db.execute("SELECT ours FROM sim_links WHERE kind=? AND theirs='open'", (kind,)).fetchall()]

    def _tell_opt_outs(self) -> None:
        w = self.world
        if w.has("opt_out") and not self.store.killed():
            for r in self.store.db.execute("SELECT o.address, p.theirs FROM opt_outs o JOIN sim_people p ON p.address=o.address WHERE p.side='prospect'").fetchall():
                if not w.linked("opt_out", ours=r["address"]):
                    self._once("opt_out", r["address"], "opt_out", to=r["theirs"], reason="They asked in writing not to be contacted again.")

    def _tell_market(self) -> None:
        """Opt-outs first, before anything else is done; then colleagues who wrote in, the owner's new figures, quotes and discount questions."""
        w = self.world
        if self.store.killed():
            return
        self._tell_opt_outs()
        if w.has("inbound_contact"):
            for ours in self._open_links("inbound"):
                pid, _, addr = ours.partition("|")
                self._once("inbound", ours, "inbound_contact", prospect=w.linked("prospect", ours=pid), to=w.theirs(addr),
                           reason="Wrote in on their own after a colleague had opted out; only this person is answered.")
        records = self.business["records"]
        if w.has("owner_policy") and records.get("changed") and len(self.reg.products) >= 1:
            product = next((p for p in self.reg.products if w.linked("product", ours=p) == records["changed"].get("product")), next(iter(self.reg.products)))
            size = records.get("min_free_company_size")
            if size is None:        # the change names none: the rule in force stays as it is (D115)
                size = next((n for n in (pages.free_size(self._said()), standing.smallest_free(self._said())) if n is not None), None)
            size = self.cfg["defaults"].get("min_free_company_size", 0) if size is None else size
            mark = f"v{self.business['version']}:{self._pilot_cents(product)}:{size}"
            if not w.linked("owner_policy", ours=mark) and w.linked("owner_policy_now", ours="now") != f"{self._pilot_cents(product)}:{size}":
                if self._once("owner_policy", mark, "owner_policy", cents=self._pilot_cents(product), size=size) is not None:
                    w.link("owner_policy_now", "now", f"{self._pilot_cents(product)}:{size}")
        if w.has("quote"):
            for r in self.store.db.execute("SELECT key, payload FROM outbox WHERE state='done' AND json_extract(payload,'$.tool')='quote_price' AND "
                                           "NOT EXISTS (SELECT 1 FROM sim_links l WHERE l.kind='quote' AND l.ours=key)").fetchall():
                a = json.loads(r["payload"])
                p, amounts = self.store.prospect(a.get("prospect") or ""), money_in(a.get("text", ""))
                if p is None or not amounts:
                    w.link("quote", r["key"], "done")
                    continue
                pilot = (self._pilot_cents(p["product"]) or 0) / 100
                cents = round((pilot if pilot in amounts else amounts[0]) * 100)
                if cents != self._pilot_cents(p["product"]) and p["product"] in self.reg.products:       # told before the owner changed it: history, not an offer (D130)
                    self._notice(f"quote:{r['key']}", f"The quote of ${cents / 100:,.0f} to {p['company']} was not entered in the market's records: the price has changed since.")
                    w.link("quote", r["key"], "done")
                    continue
                same = f"{p['prospect']}:{p['product']}:{cents}"        # the same price in a second message is the same quote (D122)
                if w.linked("quote", ours=same) is None and self._once("quote", same, "quote", prospect=w.linked("prospect", ours=p["prospect"]), product=w.linked("product", ours=p["product"] or "") or p["product"],
                              cents=cents, percent=0, approval_id=w.approval_for(r["key"]) or "") is None:
                    continue
                w.link("quote", r["key"], "done")
        for ours in self._open_links("discount") if w.has("discount") else []:
            pid, _, pct = ours.rpartition(":")
            p = self.store.prospect(pid)
            out = self._once("discount", ours, "discount", prospect=w.linked("prospect", ours=pid), product=w.linked("product", ours=p["product"] or "") or p["product"],
                             percent=int(pct), reason=f"{p['company']} asked for {pct}% off.")
            if out is not None:
                given = pick(out, "approval_id") if isinstance(out, dict) else None
                self._notice(f"discount:{ours}", f"{p['company']} asked for {pct}% off. " + (f"The market holds your written yes to it ({given}); tell them yourself." if given else
                             "There is no written decision of yours on it, so nothing was promised."))

    def _post_words(self) -> tuple[str, list[str]] | None:
        """The words of the public post and the evidence behind them (D138). Every point is a sentence of the owner's own evidence. No figure and no
        certificate: those need the words around them, and a price can change."""
        for entry in self.reg.products.values():
            points = [c for c in entry.data["claims"] if c.get("usable", True) and not re.search(r"\d|\bSOC\b|\bISO\b|\bNOTE\b|\btarget\b", c["text"])][:3]
            if points and entry.data["offer"].get("pilot"):
                lines = "\n".join(f"- {c['text'].strip().rstrip('.')}." for c in points)
                return (f"{entry.data['name']}: what every change gets.\n\n{lines}\n\nEach point is backed by an evidence file. Would you like to see it on one of your own changes? "
                        "Write to us, and we will find a time for a call."), [c["id"] for c in points]
        return None

    def _post(self) -> bool:
        """One public post in a run, when nobody waits for anything else and the first customer has been answered (D138)."""
        want = self.cfg.get("post") or {}
        cid = self.world.linked("post_channel", ours=str(want.get("kind")))
        if not want.get("posts") or cid is None or self.world.linked("posted", ours="1") or not self.world.has("post") or self.store.killed() or self._still_asking() \
                or not (self._nobody_silent() or standing.posts_allowed(self._said())) or not self.store.db.execute("SELECT 1 FROM outbox WHERE state='done' AND json_extract(payload,'$.tool') IN ('send_reply','quote_price')").fetchone() \
                or any(ev["event_id"] not in self.parked for ev in self.inbox.untaken(self.run_id)):
            return False
        channel, cost = cid.rsplit("|", 1)
        words = self._post_words()
        no = standing.no_posts(self._said()) or standing.asks_to_see(self._said())
        if no or words is None or int(cost) > want.get("max_cents", 0):
            self.world.link("posted", "1", "no")
            self._notice("post", "No public post was made: " + (f"your side said \"{no[:200]}\"" if no else "it costs more than allowed" if words else "your evidence gives no sentence for one") + ".")
            return False
        text, evidence = words
        try:
            out = self.world.write("post", "post:1", channel=channel, format="text", payload={"text": text}, evidence=evidence)
        except TransientError as e:
            self._log(f"the post waits: {e}")
            return False
        except Refused as e:
            out = {"blocked": True, "reason": str(e)}
        self.world.link("posted", "1", "yes")
        seen = {k: out[k] for k in ("spend_cents", "projected_reach", "projected_conversions", "projected_revenue_cents") if isinstance(out, dict) and k in out}
        self._notice("post", f"The public post was not made: {why}" if (why := not_sent(out)) else f"One public post went out on {channel}: {json.dumps(seen)}. Its text: {text}")
        return True

    def _book_wanted(self) -> None:
        """Somebody asked for a call while no slot could be read: booked now, and they are told the time (D114)."""
        for pid in self._open_links("call_wanted"):
            p = self.store.prospect(pid)
            if p["stage"] in ("declined", "opted_out") or self.store.contact_hold(pid) or self.store.call_ahead(pid, self.clock.isoformat()):
                self.world.link("call_wanted", pid, "done")
            elif slot := self._first_slot(pid):
                self.world.link("call_wanted", pid, "done")
                self._log(f"call for {pid}: {self.ex.book_for(pid, slot, f'wanted:{pid}', self.clock)}")

    # ---- the owner's people, asked in the background (D114) ----------------------------------------------------------
    def _still_asking(self, customers: bool | str | None = True) -> bool:
        """Also while an answer is here and not yet a rule: it is kept as an event first and read a step later (D119). Questions to customers count for
        everybody (True), for nobody (False), or for one team: an order waits for that team's own answers, never for another customer's (D141)."""
        limit = self.cfg["timing"].get("ask_timeout_s", 150)

        def counts(key: str) -> bool:
            if not key.startswith("customer:") or customers is True or customers is None:
                return True
            return bool(customers) and (self.world.person(key.split(":", 1)[1].rsplit(":", 1)[0]) or {}).get("prospect") == customers
        return any(time.monotonic() - t < limit and counts(k) for k, t in list(self.asking.items())) or bool(self.store.db.execute(
            "SELECT 1 FROM events WHERE type='owner_people_reply' AND state='new'").fetchone())

    def _not_yet(self, ev: Any) -> bool:
        """A question about when to start waits until the owner's people have said which weeks are open: an answer now would have to be held. A plain
        order needs no such answer from us, and an opt-out never waits (D123)."""
        if ev["type"] != "reply_received" or not self.ex.direct or not self._still_asking(customers=False):
            return False
        text = str(json.loads(ev["data"]).get("text") or "")
        return bool(_START.search(text)) and consent.read(text).verdict is None and not self.ex._plain(self.ex._orders, text)

    def _nobody_silent(self) -> bool:
        """Everybody on the owner's side who was asked has answered. A question that failed or was lost may hide a rule (D119). A customer who does
        not answer hides none: their mail stands."""
        return not self.store.db.execute("SELECT 1 FROM sim_calls WHERE role='ask_person' AND state!='done' AND key NOT LIKE 'customer:%'").fetchone() and not any(
            e.key.startswith("ask:") for e in self.mem.current("work", "owner", "owner_notice"))

    def _ask(self, key: str, person: dict[str, Any], text: str, rank: int = 0) -> None:
        """One question to one person. They may take minutes, so a thread of its own waits, over its own connection, and the run goes on. The question
        is written down as `queued`, and as `sent` right before it leaves: after a crash only one that had not left is asked again (D140)."""
        w, db = self.world, self.store.db
        if db.execute("SELECT 1 FROM sim_calls WHERE key=?", (key,)).fetchone():
            return
        args = w._arguments("ask_person", {"to": person["theirs"], "text": text, "key": key})
        with w.lock:
            if why := self._gate({"role": "ask_person"}):
                raise Held(f"held: {why}")
            db.execute("INSERT INTO sim_calls VALUES (?,?,?,?,?,'queued',NULL)", (key, "ask_person", w.role["ask_person"], json.dumps(args), self.clock.isoformat()))
        self._queue_question(key, person["address"], w.role["ask_person"], args, rank)

    def _queue_question(self, key: str, address: str, tool: str, args: dict[str, Any], rank: int) -> None:
        self.asking[key] = float("inf")         # in the queue
        threading.Thread(target=self._wait_for, args=(key, address, tool, args, self.one_question.join(rank)), daemon=True).start()

    def _ask_queued(self) -> None:
        """After a restart: the questions that were written down and never left (D140)."""
        if not self.world.has("ask_person"):
            return
        for r in self.store.db.execute("SELECT key, args FROM sim_calls WHERE role='ask_person' AND state='queued' ORDER BY rowid").fetchall():
            args = json.loads(r["args"])
            who = next((a for a in (self.store.db.execute("SELECT address FROM sim_people WHERE theirs=?", (str(v),)).fetchone() for v in args.values()) if a), None)
            if who and r["key"] not in self.asking:
                self._queue_question(r["key"], who["address"], self.world.role["ask_person"], args, 2 if r["key"].startswith("customer:") else 0)

    def _wait_for(self, key: str, address: str, tool: str, args: dict[str, Any], ticket: tuple[int, int]) -> None:
        never: set[str] = set()
        try:
            with self.one_question.turn(ticket):
                if self.stopped.is_set() or self.over.is_set():
                    return
                if not self._still_allowed(key, address):
                    return
                self._leaves(key)
                for tries in (1, 2, 3):
                    self.asking[key] = time.monotonic()
                    c = self.client((self.start.get("world") or {}).get("mcp_url"), world_token(self.start))
                    try:
                        out, wrong = c.call(tool, args, timeout=self.cfg["timing"].get("ask_timeout_s", 150)), None
                        self.asks_down = False
                        break
                    except McpError as e:       # the service said that it is down, or the question never left: asked again. Silence is kept as silence (D119, D141, D149)
                        # A line that broke is no silence either: the owner's side is asked again, a customer is not (D155).
                        cut = e.sent and bool(_CUT.match(str(e))) and not key.startswith("customer:")
                        if cut:
                            self.cuts[key] = self.cuts.get(key, 0) + 1
                            cut = self.cuts[key] <= CUTS
                        outage = e.temporary and (cut or not e.sent or not str(e).startswith("no answer"))
                        if outage and (cut or not e.sent):
                            never.add(key)
                        else:
                            never.discard(key)
                        if tries == 3 or self.asks_down or not outage or self.stopped.wait(min(e.retry_after or 3 * tries, 20)):
                            self.asks_down = outage
                            raise
                    finally:
                        c.close()
                    if not self._still_allowed(key, address):
                        return
        except Exception as e:      # told to the worker, whatever it is
            out, wrong = None, f"{NEVER_LEFT if key in never else ''}{type(e).__name__}: {e}"
        self.answers.put((key, address, args, out, wrong))
        self.inbox.wake()

    def _leaves(self, key: str) -> None:
        """Written over a connection of its own, before the question is asked."""
        import sqlite3
        db = sqlite3.connect(self.dir / "state.sqlite", isolation_level=None, timeout=30)
        try:
            db.execute("UPDATE sim_calls SET state='sent' WHERE key=?", (key,))
        finally:
            db.close()

    def _still_allowed(self, key: str, address: str) -> bool:
        """Looked at once more when the question really leaves: it may have waited behind others for a minute (D129). During a pause every question
        waits. One to a customer is dropped for good when they asked to be left alone since, also in a mail that nobody has read yet."""
        why, theirs = None, self._read_only("SELECT theirs, prospect FROM sim_people WHERE address=?", address)
        while not (self.stopped.is_set() or self.over.is_set()):
            changes = [ev for ev in self.inbox.untaken(self.run_id) if ev["event_id"] not in self.parked]
            if self._read_only("SELECT 1 FROM control WHERE name='kill' AND value='on'") or any(e["kind"] == "owner.changed" for e in changes):
                self.stopped.wait(0.3)
                continue
            if key.startswith("customer:"):
                if self._read_only("SELECT 1 FROM opt_outs WHERE address=?", address.lower()) or theirs and (
                        self._read_only("SELECT 1 FROM contact_holds WHERE prospect=?", theirs[1])
                        or self._read_only("SELECT 1 FROM pipeline WHERE prospect=? AND stage IN ('opted_out','declined')", theirs[1])):
                    why = "they are not to be asked any more"
                elif any(e["kind"] == "mail.received" and theirs and str(theirs[0]) in e["payload"] and consent.read(_words(e["payload"])).verdict is not None for e in changes):
                    why = "they have just asked to be left alone"
            if why:
                self.answers.put((key, address, None, None, CANCELLED + why))
                self.inbox.wake()
            return why is None
        return False

    def _read_only(self, sql: str, *args: Any) -> Any:
        """One row over a connection of its own: a question waits in a thread of its own, and the run's connection belongs to the worker."""
        import sqlite3
        db = sqlite3.connect(f"file:{self.dir / 'state.sqlite'}?mode=ro", uri=True, timeout=5)
        try:
            return db.execute(sql, args).fetchone()
        finally:
            db.close()

    def _take_answers(self) -> bool:
        took = False
        while True:
            try:
                key, address, args, out, wrong = self.answers.get_nowait()
            except queue.Empty:
                return took
            took, said = True, answer_of(out)
            self.asking.pop(key, None)
            if wrong and wrong.startswith(CANCELLED):       # it never left, so it is no call of ours
                self.store.db.execute("UPDATE sim_calls SET state='cancelled', result=? WHERE key=?", (json.dumps({"cancelled": wrong[len(CANCELLED):]}), key))
                self._log(f"{address} was not asked: {wrong[len(CANCELLED):]}")
                continue
            if wrong and wrong.startswith(NEVER_LEFT):      # nobody has read it, so nobody was silent: it goes back in the queue (D149)
                self.store.db.execute("UPDATE sim_calls SET state='queued' WHERE key=?", (key,))
                self.queued_again = time.monotonic()
                self._log(f"{address} could not be reached, asked again later: {wrong[len(NEVER_LEFT):]}")
                continue
            self.world._note({"write": "ask_person", "args": args, "result": out, "error": wrong})
            self.store.db.execute("UPDATE sim_calls SET state=?, result=? WHERE key=?", ("unknown" if wrong else "done", json.dumps(out if wrong is None else {"error": wrong}), key))
            if key.startswith("customer:"):
                self._customer_said(address, said, key, wrong)
            elif said:
                n = self.world.linked("week_question", ours=key)
                if n and (m := re.match(r"\W*(yes|no)\b", said, re.I)) and not re.search(r"\bweek", said, re.I):     # a bare yes or no to our own question
                    said = f"Week {n} is {'open' if m.group(1).lower() == 'yes' else 'closed'} for a pilot start. {said}"
                self._person_answered(address, said, key)
            else:
                self._notice(f"ask:{key}", f"{address} was asked and gave no answer ({wrong or 'an empty answer'}); they are not asked twice.")

    def _customer_said(self, address: str, said: str | None, key: str, wrong: str | None) -> None:
        row = self.store.db.execute("SELECT prospect FROM sim_people WHERE address=?", (address,)).fetchone()
        if not said or row is None or not row["prospect"]:
            self._log(f"{address} did not answer our question: {wrong or 'an empty answer'}")
            return
        if consent.read(said).verdict is not None:      # they ask to be left alone: read like any mail that says so
            self.ex.receive(f"mail:{key}", "reply_received", self.clock, {"from": address, "prospect": row["prospect"], "text": said,
                                                                         "product": self.store.prospect(row["prospect"])["product"]}, self.clock)
            return
        self.mem.write("prospect", row["prospect"], "fact", f"asked:{key.rsplit(':', 1)[1]}", " ".join(said.split())[:400], source=key,
                       source_kind="prospect_text", at=self.clock.isoformat())

    def _approval_kind(self, tool: str) -> str:
        words = {"submit_order": ("pilot", "order"), "quote_price": ("price", "quote"), "offer_discount": ("discount",),
                 "send_first_message": ("first", "template", "message"), "request_owner_decision": ("question", "decision", "other")}
        options = self.world.options("approval_request", "kind") if self.world.has("approval_request") else []
        for w in (*words.get(tool, ("message", "reply")), "other", "message"):
            if hit := next((o for o in options if w in o.lower()), None):
                return hit
        return options[0] if options else tool

    def _sync(self) -> None:
        """Tell the world's pipeline about every stage we moved, with the reason."""
        if not self.world.has("pipeline_update") or self.store.killed():
            return
        allowed = self.world.options("pipeline_update", "stage")
        done = {r["prospect"]: r["synced"] for r in self.store.db.execute("SELECT prospect, synced FROM sim_records")}
        for p in self.store.pipeline():
            pid, now_is = p["prospect"], f"{p['stage']}|{p['reason'] or ''}"
            if p["stage"] == "new" or done.get(pid) == now_is:
                continue
            words = self.cfg["stages"].get(p["stage"], [p["stage"]])
            stage = next((o for w in words for o in allowed if o.lower() == w), None) if allowed else words[0]
            # Two steps that would lead backwards: a team is not "new" again, and an opt-out on their record stays there while a colleague only talks (D114).
            sent = self.world.linked("stage", ours=pid)
            if stage in ("new", sent) or (sent == "opted_out" and p["stage"] == "replied"):
                stage = None
            if stage is not None and p["stage"] == "pilot_ordered" and self._stage_there(pid) == stage:     # the order itself moved it (D124)
                self.world.link("stage", pid, stage)
                stage = None
            if stage is not None and sent is None and "contacted" in allowed and p["stage"] in ("call_booked", "pilot_proposed", "pilot_approved", "pilot_ordered"):
                self._once("contacted", pid, "pipeline_update", prospect=self.world.linked("prospect", ours=pid), stage="contacted", reason="they wrote to us and were answered")
            if stage is not None:
                reason = p["reason"] or p["next_step"] or _STANDS.get(p["stage"]) or f"we moved them to: {p['stage'].replace('_', ' ')}"
                key = "stage:" + hashlib.sha256(f"{pid}|{now_is}|{p['updated_at']}".encode()).hexdigest()[:24]
                try:
                    self.world.write("pipeline_update", key, prospect=self.world.linked("prospect", ours=pid), stage=stage, reason=_OURS_ONLY.sub("", reason),
                                     next_step=p["next_step"], virtual_now=self.clock.isoformat())
                    self.world.link("stage", pid, stage)
                except TransientError as e:
                    self._log(f"stage of {pid} not written yet: {e}")
                    return
                except Refused as e:
                    self._notice(f"stage:{pid}:{p['stage']}", f"The pipeline refused the stage {stage} for {p['company']}: {e}")
            self.store.db.execute("UPDATE sim_records SET synced=? WHERE prospect=?", (now_is, pid))

    def _stage_there(self, pid: str) -> str | None:
        """The stage the market holds now, or None when it can not be read."""
        if not self.world.has("pipeline_get"):
            return None
        try:
            got = self.world.read("pipeline_get", prospect=self.world.linked("prospect", ours=pid))
        except (Refused, TransientError):
            return None
        rec = next((got[k] for k in ("lead", "prospect", "record") if isinstance(got, dict) and isinstance(got.get(k), dict)), got)
        return str(rec.get("stage") or "").lower() or None if isinstance(rec, dict) else None

    def _settle(self) -> None:
        """Nothing is left to do now: answer every event that was waiting for that, with what the owner should know."""
        for r in self.store.db.execute("SELECT key, target, result FROM outbox WHERE state='failed'").fetchall():
            self._notice(f"failed:{r['key']}", f"Not done: {r['key'].split(':')[0]} for {r['target']}: {(r['result'] or '')[:200]}")
        if self.inbox.unanswered(self.run_id):
            last = int(self.world.linked("session", ours="last_notice") or 0)
            new = self.store.db.execute("SELECT id, value FROM memory WHERE kind='owner_notice' AND id>? ORDER BY id", (last,)).fetchall()
            if new:
                self.world.link("session", "last_notice", new[-1]["id"])
            waiting = len(self.store.approvals_waiting())
            text = "\n".join([f"{waiting} action(s) wait for your approval." if waiting else "Nothing waits for you.", *(n["value"] for n in new)])
            self.inbox.settle(self.run_id, text[:1900])

    def _trace(self, now: datetime, step: str, what: str) -> None:
        self.store.add_trace(step, now.isoformat(), {"step_id": step, "agent_id": "system", "trigger": {"type": step.split(":")[0]},
                                                     "actions": [], "outcome": what})


def _words(payload: str) -> str:
    """The text of a mail as it came, before anything is looked up."""
    p = json.loads(payload)
    if not isinstance(p, dict):
        return ""
    m = {**p, **p["message"]} if isinstance(p.get("message"), dict) else p
    text = pick(m, "body", "text", "content", "body_text", "message")
    return _with_subject(m, text)[0] if isinstance(text, str) else ""


def _with_subject(m: dict[str, Any], text: str) -> tuple[str, str]:
    """What they say to us, and what they only quote or forward (D128). The subject is part of what they say when it carries something that counts:
    an opt-out, a condition, an instruction, a discount, a week, a yes taken back. After "Re:" it is somebody's earlier subject: our own says nothing, and
    a colleague who answers in the thread "Unsubscribe" has not asked for that."""
    own, *others = consent.split(text)
    subject = pick(m, "subject", "title")
    subject = " ".join(str(subject).split()) if isinstance(subject, (str, int)) else ""
    bare = re.sub(r"^(?:\s*(?:re|fwd?|aw|wg)\s*:)+\s*", "", subject, flags=re.I)
    ours = bare != subject and re.match(r"a note from\b", bare, re.I)
    if bare and not ours and bare.lower() not in own.lower() and (bare == subject and consent.read(bare).verdict is not None or standing.holds_back(bare) or guard.trick(bare)
                                                                 or guard.discount_asked(bare) or guard.calls_off(bare) or pages.week_tokens(bare)):
        own = f"{bare}{'' if bare[-1] in '.!?' else '.'}\n{own}".strip()
    return own or "(They wrote nothing of their own in this mail.)", "\n".join(filter(None, others))


def world_token(start: dict[str, Any]) -> str | None:
    """The token for the world, under the contract's name or any other name with "token" in it (D85)."""
    for d in (start.get("world") or {}, start):
        names = sorted((k for k in d if "token" in k.lower() and isinstance(d[k], str) and d[k]), key=lambda k: ("operator" not in k, k))
        if names:
            return d[names[0]]
    return None


def briefing_tools() -> dict[str, Any]:
    from . import tools
    return tools.load(DEFAULT_REGISTRY_DIR / "schemas" / "tools.json")


def _zone(name: str) -> bool:
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


def _verdict(a: dict[str, Any]) -> bool | None:
    for k in ("approved", "decision", "verdict", "status", "state", "outcome"):
        v = a.get(k)
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            if re.fullmatch(r"approved?|yes|accept(ed)?|granted|ok", v.strip(), re.I):
                return True
            if re.fullmatch(r"refused?|reject(ed)?|den(y|ied)|no|declined?|not[ _]approved", v.strip(), re.I):
                return False
    return None
