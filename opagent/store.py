"""The system's durable state in one SQLite file: outbox, opt-outs, approvals, sent messages and the kill switch.

Every write that matters is one transaction, so a crash leaves either the old state or the new one, never half.
Times are passed in (virtual time in the sales week), never read from the clock here.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  key         TEXT PRIMARY KEY,           -- fixed per action, written before the action runs (exactly once)
  kind        TEXT NOT NULL,              -- send_message, submit_order, book_call ...
  target      TEXT NOT NULL,              -- address, order id or slot
  payload     TEXT NOT NULL,              -- JSON
  state       TEXT NOT NULL CHECK (state IN ('claimed', 'done', 'failed')),
  attempts    INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  done_at     TEXT,
  result      TEXT,                       -- JSON answer of the service
  effects_at  TEXT                        -- when the action's effects (message log, stage) were applied (D53)
);
CREATE TABLE IF NOT EXISTS opt_outs (
  address     TEXT PRIMARY KEY,
  at          TEXT NOT NULL,
  source      TEXT NOT NULL               -- the message or event it came from
);
CREATE TABLE IF NOT EXISTS contact_holds (
  prospect    TEXT PRIMARY KEY,           -- the whole team, whoever we would write to there
  kind        TEXT NOT NULL CHECK (kind IN ('opted_out', 'paused')),
  at          TEXT NOT NULL,
  source      TEXT NOT NULL               -- the message or decision it came from
);
CREATE TABLE IF NOT EXISTS messages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  direction   TEXT NOT NULL CHECK (direction IN ('out', 'in')),
  address     TEXT NOT NULL,              -- the prospect's address
  prospect_id TEXT,
  at          TEXT NOT NULL,
  outbox_key  TEXT,
  body        TEXT NOT NULL,
  refs        TEXT                        -- JSON: registry entry refs used (product@version ...)
);
CREATE INDEX IF NOT EXISTS messages_addr ON messages(address, at);
CREATE TABLE IF NOT EXISTS approvals (
  id          TEXT PRIMARY KEY,
  action      TEXT NOT NULL,              -- JSON fingerprint of the proposed action (what the approval covers)
  proposal    TEXT,                       -- JSON of the whole action, so it can be carried out once approved
  refs        TEXT NOT NULL,              -- JSON: registry refs the action was checked against
  reasons     TEXT NOT NULL,              -- JSON: why it waits
  state       TEXT NOT NULL CHECK (state IN ('waiting', 'approved', 'refused', 'stale')),
  created_at  TEXT NOT NULL,
  decided_at  TEXT,
  decided_by  TEXT,
  note        TEXT,
  brief       TEXT,                       -- JSON: what the owner is shown before deciding (inbox.py, D75)
  decided_event TEXT                      -- the event that brought the decision: after a crash it finishes its own work (D99)
);
CREATE TABLE IF NOT EXISTS answers (
  step        TEXT PRIMARY KEY,           -- the model's answer, saved before any of it is acted on (D72)
  at          TEXT NOT NULL,
  reply       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pipeline (
  prospect    TEXT PRIMARY KEY,           -- prospect (company) id
  company     TEXT NOT NULL,
  product     TEXT,                       -- product being offered
  contact     TEXT,                       -- main person's address
  timezone    TEXT NOT NULL DEFAULT 'UTC',
  stage       TEXT NOT NULL,              -- new, researched, contacted, replied, call_booked, pilot_proposed,
                                          -- pilot_approved, pilot_ordered, declined, opted_out, handed_to_owner, quiet
  next_step   TEXT,
  due_at      TEXT,
  last_contact TEXT,
  reason      TEXT,                       -- why it is in this stage (required for handed_to_owner, declined)
  order_state TEXT,                       -- the delivery channel's state of this prospect's pilot order (D53)
  updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id          TEXT PRIMARY KEY,           -- the event's own id: a duplicate event is recognised and skipped
  type        TEXT NOT NULL,              -- reply_received, owner_decision, due, task, heartbeat, pilot_status_changed ...
  at          TEXT NOT NULL,
  data        TEXT NOT NULL,              -- JSON
  state       TEXT NOT NULL CHECK (state IN ('new', 'done')),
  received_at TEXT NOT NULL,
  duplicates  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steps (
  id          TEXT PRIMARY KEY,           -- event id + agent + prospect: a step re-run after a crash keeps its id
  event       TEXT NOT NULL,
  agent       TEXT NOT NULL,
  prospect    TEXT,
  state       TEXT NOT NULL CHECK (state IN ('started', 'done', 'stopped', 'waiting')),
  started_at  TEXT NOT NULL,
  ended_at    TEXT,
  runs        INTEGER NOT NULL DEFAULT 1  -- more than 1 means it was resumed after a crash
);
CREATE TABLE IF NOT EXISTS traces (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  step        TEXT NOT NULL,
  at          TEXT NOT NULL,
  record      TEXT NOT NULL               -- JSON: trigger, agent, context, model, cost, actions, reason
);
CREATE TABLE IF NOT EXISTS control (
  name        TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  at          TEXT NOT NULL,
  by          TEXT NOT NULL
);
"""

# Mail domains anybody can have: sharing one says nothing about working together.
PUBLIC_MAIL = ("gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "proton.me")


def _hours(text: str | None) -> set[str]:
    return set(re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", re.sub(r"(\d)T(\d)", r"\1 \2", text or "")))


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        # Columns added after the first schema: add them to a database made before (no data is changed).
        for table, col in (("outbox", "effects_at"), ("pipeline", "order_state"),
                           ("approvals", "brief"), ("approvals", "decided_event")):
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")

    @contextmanager
    def tx(self, name: str = "tx") -> Iterator[None]:
        """One transaction that nests (a savepoint): everything inside is written together or not at all."""
        self.db.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self.db.execute(f"ROLLBACK TO {name}")
            self.db.execute(f"RELEASE {name}")
            raise
        self.db.execute(f"RELEASE {name}")

    # ---- kill switch -------------------------------------------------------------------------------------------
    def set_kill(self, on: bool, at: str, by: str) -> None:
        self.db.execute(
            "INSERT INTO control(name, value, at, by) VALUES ('kill', ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
            ("on" if on else "off", at, by),
        )

    def killed(self) -> bool:
        row = self.db.execute("SELECT value FROM control WHERE name='kill'").fetchone()
        return bool(row and row["value"] == "on")

    # ---- opt-outs ----------------------------------------------------------------------------------------------
    def add_opt_out(self, address: str, at: str, source: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO opt_outs(address, at, source) VALUES (?, ?, ?)", (address.lower(), at, source))

    def opted_out(self, address: str) -> bool:
        return self.db.execute("SELECT 1 FROM opt_outs WHERE address=?", (address.lower(),)).fetchone() is not None

    def hold_contact(self, prospect: str, kind: str, at: str, source: str) -> None:
        """Stop all contact with a team: 'opted_out' for good, 'paused' until the owner decides. A pause never
        replaces an opt-out (D69)."""
        self.db.execute("INSERT INTO contact_holds(prospect, kind, at, source) VALUES (?,?,?,?) ON CONFLICT(prospect) DO "
                        "UPDATE SET kind=excluded.kind, at=excluded.at, source=excluded.source "
                        "WHERE contact_holds.kind='paused' AND excluded.kind='opted_out'", (prospect, kind, at, source))

    def contact_hold(self, prospect: str | None) -> str | None:
        row = self.db.execute("SELECT kind FROM contact_holds WHERE prospect=?", (prospect,)).fetchone()
        return row["kind"] if row else None

    def release_pause(self, prospect: str) -> None:
        self.db.execute("DELETE FROM contact_holds WHERE prospect=? AND kind='paused'", (prospect,))

    # ---- messages ----------------------------------------------------------------------------------------------
    def record_message(self, direction: str, address: str, at: str, body: str, *, prospect_id: str | None = None,
                       outbox_key: str | None = None, refs: list[str] | None = None) -> None:
        self.db.execute(
            "INSERT INTO messages(direction, address, prospect_id, at, outbox_key, body, refs) VALUES (?,?,?,?,?,?,?)",
            (direction, address.lower(), prospect_id, at, outbox_key, body, json.dumps(refs or [])),
        )

    def messages_from(self, prospect: str, since: str = "") -> list[str]:
        """The texts this team has written to us."""
        return [r["body"] for r in self.db.execute("SELECT body FROM messages WHERE direction='in' AND prospect_id=? AND at>=? ORDER BY at, rowid", (prospect, since))]

    def message_days(self, prospect: str) -> list[str]:
        """When each of `messages_from` came, in the same order."""
        return [r["at"] for r in self.db.execute("SELECT at FROM messages WHERE direction='in' AND prospect_id=? ORDER BY at, rowid", (prospect,))]

    def messages_to_team(self, prospect: str) -> list[str]:
        """The texts we have sent to this team, oldest first."""
        return [r["body"] for r in self.db.execute("SELECT body FROM messages WHERE direction='out' AND prospect_id=? ORDER BY at, rowid", (prospect,))]

    def was_told(self, prospect: str, sentence: str) -> bool:
        """Has a message with this sentence gone out to the team (D97)?"""
        return any(sentence in r["body"] for r in self.db.execute("SELECT body FROM messages WHERE direction='out' AND prospect_id=?", (prospect,)))

    def addresses(self, prospect: str) -> list[str]:
        """Everybody at this team we wrote to or heard from, the main contact first."""
        p = self.prospect(prospect)
        seen = [r["address"] for r in self.db.execute("SELECT DISTINCT address FROM messages WHERE prospect_id=?", (prospect,))]
        return list(dict.fromkeys([a.lower() for a in [(p["contact"] if p else None), *seen] if a]))

    def booked_calls(self, prospect: str | None = None) -> list[tuple[str, str]]:
        """(team, time) of every call that is booked and was not cancelled or missed (D99)."""
        out = []
        for r in self.db.execute("SELECT payload, result FROM outbox WHERE kind='book_call' AND state='done' ORDER BY rowid"):
            p, res = json.loads(r["payload"]), json.loads(r["result"] or "{}")
            if res.get("booked", True) and not res.get("off") and p.get("prospect") and prospect in (None, p["prospect"]):
                out.append((p["prospect"], str(res.get("slot") or p.get("slot") or "")))
        return out

    def call_is_off(self, prospect: str, slot: str | None, why: str) -> None:
        """A booked call was cancelled or missed. With a time that we know, only that call; else every call of the team."""
        rows = [(r["key"], json.loads(r["payload"]), json.loads(r["result"] or "{}")) for r in self.db.execute(
            "SELECT key, payload, result FROM outbox WHERE kind='book_call' AND state='done' AND json_extract(payload,'$.prospect')=?", (prospect,))]
        same = [r for r in rows if slot and str(r[2].get("slot") or r[1].get("slot") or "")[:16].replace(" ", "T") == slot[:16]]
        for key, _, res in same or rows:
            if res.get("booked", True) and not res.get("off"):
                self.db.execute("UPDATE outbox SET result=? WHERE key=?", (json.dumps({**res, "off": why}), key))

    def call_moved(self, prospect: str, slot: str) -> None:
        """The team's latest call has a new time, and it is on again if it was off."""
        r = self.db.execute("SELECT key, result FROM outbox WHERE kind='book_call' AND state='done' AND json_extract(payload,'$.prospect')=? "
                            "AND COALESCE(json_extract(result,'$.booked'), 1) ORDER BY rowid DESC LIMIT 1", (prospect,)).fetchone()
        if r is not None:
            res = {k: v for k, v in json.loads(r["result"] or "{}").items() if k != "off"}
            self.db.execute("UPDATE outbox SET result=? WHERE key=?", (json.dumps({**res, "slot": slot}), r["key"]))

    def call_ahead(self, prospect: str, now: str) -> str | None:
        """The time of a call this team has booked and not had yet."""
        return next((slot for _, slot in self.booked_calls(prospect) if slot[:16].replace(" ", "T") > now[:16]), None)

    def messages_with(self, address: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM messages WHERE address=? ORDER BY at, id", (address.lower(),)).fetchall()

    def knows_address(self, prospect: str, address: str) -> bool:
        """The team's contact, someone there we have written to before, or a colleague who wrote to us from the company's
        own mail domain. A stranger who only says they work there is not known (D92)."""
        p, address = self.prospect(prospect), address.lower()
        contact = ((p["contact"] if p else None) or "").lower()
        if contact == address:
            return True
        ways = {r["direction"] for r in self.db.execute("SELECT direction FROM messages WHERE prospect_id=? AND address=?", (prospect, address))}
        domain = address.partition("@")[2]
        return "out" in ways or ("in" in ways and domain == contact.partition("@")[2] and domain not in PUBLIC_MAIL)

    # ---- approvals ---------------------------------------------------------------------------------------------
    def add_approval(self, approval_id: str, action: dict[str, Any], refs: list[str], reasons: list[str], at: str,
                     proposal: dict[str, Any] | None = None, brief: dict[str, Any] | None = None) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO approvals(id, action, proposal, refs, reasons, state, created_at, brief) "
            "VALUES (?,?,?,?,?, 'waiting', ?, ?)",
            (approval_id, json.dumps(action, sort_keys=True), json.dumps(proposal, sort_keys=True) if proposal else None,
             json.dumps(refs), json.dumps(reasons), at, json.dumps(brief) if brief else None),
        )
        return cur.rowcount == 1

    def offered_slots(self, but_not: str | None, since: str) -> set[str]:
        """Call times other open teams were offered lately, read from our own drafts and messages: the latest offer of each
        team holds its slot (D95). A real model often leaves out the note this used to rest on, and four teams were
        offered the same hour. `since` lets an offer nobody answered go."""
        latest: dict[str, tuple[str, set[str]]] = {}
        for pr, at, text in self._times_named(since):
            slots = _hours(text)
            if pr != but_not and slots and at >= latest.get(pr, ("", set()))[0]:
                latest[pr] = (at, slots)
        gone = {r["prospect"] for r in self.pipeline() if r["stage"] in ("declined", "opted_out")}
        return {s for pr, (_, slots) in latest.items() if pr not in gone for s in slots}

    def offered_first(self, prospect: str | None, since: str) -> set[str]:
        """Hours we named to this team before we named them to anybody else: theirs while they are free. When every hour was
        on offer, one was offered twice and then hidden from both teams, also from the one that had just said yes (D143)."""
        first: dict[str, str] = {}
        latest: set[str] = set()        # a newer offer to them lets the older hours go
        for pr, _, text in sorted(self._times_named(since), key=lambda r: r[1]):
            for s in _hours(text):
                first.setdefault(s, pr)
            if pr == prospect and _hours(text):
                latest = _hours(text)
        return {s for s in latest if first[s] == prospect}

    def _times_named(self, since: str) -> list[tuple[str, str, str]]:
        """What we wrote or drafted to each team since then: (team, when, text)."""
        rows = [(r["prospect_id"], r["at"], r["body"]) for r in self.db.execute(
            "SELECT prospect_id, at, body FROM messages WHERE direction='out' AND at>=? AND prospect_id IS NOT NULL", (since,))]
        rows += [(r["pr"], r["created_at"], r["text"]) for r in self.db.execute(
            "SELECT json_extract(proposal,'$.prospect') pr, created_at, json_extract(proposal,'$.text') text FROM approvals "
            "WHERE state IN ('waiting','approved') AND created_at>=?", (since,))]
        rows += [(r["pr"], r["received_at"], r["text"]) for r in self.db.execute(
            "SELECT json_extract(data,'$.action.prospect') pr, received_at, json_extract(data,'$.action.text') text FROM events "
            "WHERE type='action_retry' AND state='new' AND received_at>=?", (since,))]
        return [r for r in rows if r[0]]

    def approvals_waiting(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM approvals WHERE state='waiting' ORDER BY created_at").fetchall()

    def decide_approval(self, approval_id: str, approved: bool, at: str, by: str, note: str = "", event: str | None = None) -> None:
        cur = self.db.execute(
            "UPDATE approvals SET state=?, decided_at=?, decided_by=?, note=?, decided_event=? WHERE id=? AND state='waiting'",
            ("approved" if approved else "refused", at, by, note, event, approval_id),
        )
        if cur.rowcount != 1:
            raise ValueError(f"approval {approval_id} is not waiting")

    def mark_approval_stale(self, approval_id: str, at: str, note: str) -> None:
        self.db.execute("UPDATE approvals SET state='stale', decided_at=?, note=? WHERE id=?", (at, note, approval_id))

    def approval(self, approval_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()

    # ---- pipeline ----------------------------------------------------------------------------------------------
    STAGES = ("new", "researched", "contacted", "replied", "call_booked", "pilot_proposed", "pilot_approved",
              "pilot_ordered", "declined", "opted_out", "handed_to_owner", "quiet")
    NEEDS_REASON = ("declined", "handed_to_owner", "opted_out")

    def upsert_prospect(self, prospect: str, company: str, at: str, **fields: Any) -> None:
        fields.setdefault("stage", "new")
        self._check_stage(fields["stage"], fields.get("reason"))
        cols = ["prospect", "company", "updated_at", *fields]
        vals = [prospect, company, at, *fields.values()]
        sets = ", ".join(f"{c}=excluded.{c}" for c in cols[1:])
        self.db.execute(
            f"INSERT INTO pipeline({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(prospect) DO UPDATE SET {sets}", vals)

    def set_stage(self, prospect: str, stage: str, at: str, *, reason: str | None = None,
                  next_step: str | None = None, due_at: str | None = None) -> None:
        self._check_stage(stage, reason)
        cur = self.db.execute(
            "UPDATE pipeline SET stage=?, reason=?, next_step=?, due_at=?, updated_at=? WHERE prospect=?",
            (stage, reason, next_step, due_at, at, prospect))
        if cur.rowcount != 1:
            raise KeyError(prospect)

    def forget_reason(self, prospect: str, at: str) -> None:
        """Forgetting a team (D60): the pipeline keeps its stage, but the reason (often their own words) is wiped."""
        self.db.execute("UPDATE pipeline SET reason=CASE WHEN reason IS NULL THEN NULL ELSE '[forgotten on request]' END, "
                        "next_step=NULL, updated_at=? WHERE prospect=?", (at, prospect))

    def set_next_step(self, prospect: str, next_step: str, at: str) -> None:
        self.db.execute("UPDATE pipeline SET next_step=?, updated_at=? WHERE prospect=?", (next_step, at, prospect))

    def set_product(self, prospect: str, product: str, at: str) -> None:
        self.db.execute("UPDATE pipeline SET product=?, updated_at=? WHERE prospect=?", (product, at, prospect))

    def _check_stage(self, stage: str, reason: str | None) -> None:
        if stage not in self.STAGES:
            raise ValueError(f"unknown stage {stage!r}")
        if stage in self.NEEDS_REASON and not reason:
            raise ValueError(f"stage {stage!r} needs a reason")

    def prospect(self, prospect: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM pipeline WHERE prospect=?", (prospect,)).fetchone()

    def pipeline(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM pipeline ORDER BY prospect").fetchall()

    def approvals_decided_since(self, since: str | None) -> list[sqlite3.Row]:
        q = "SELECT * FROM approvals WHERE state IN ('approved', 'refused')"
        args: list[Any] = []
        if since:
            q += " AND decided_at > ?"
            args.append(since)
        return self.db.execute(q + " ORDER BY decided_at", args).fetchall()

    # ---- events, steps, traces -----------------------------------------------------------------------------------
    def add_event(self, event_id: str, type_: str, at: str, data: dict[str, Any], received_at: str) -> bool:
        """True if new; False for a duplicate (counted, not processed again)."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO events(id, type, at, data, state, received_at) VALUES (?,?,?,?, 'new', ?)",
            (event_id, type_, at, json.dumps(data, sort_keys=True), received_at))
        if cur.rowcount == 0:
            self.db.execute("UPDATE events SET duplicates = duplicates + 1 WHERE id=?", (event_id,))
            return False
        return True

    def pending_events(self, until: str) -> list[sqlite3.Row]:
        """Oldest first. At the same moment the owner's word goes first, then the order in which things came, so that the best fits,
        given out first, are also written to first (D98)."""
        return self.db.execute("SELECT * FROM events WHERE state='new' AND at <= ? ORDER BY at, type NOT IN ('owner_decision', 'owner_people_reply'), rowid",
                               (until,)).fetchall()

    def event(self, event_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()

    def set_event_data(self, event_id: str, data: dict[str, Any]) -> None:
        self.db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data, sort_keys=True), event_id))

    def asked_already(self, event_id: str) -> bool:
        """A model already answered a step of this event: after a crash that step carries on with the same answer."""
        return self.db.execute("SELECT 1 FROM answers a JOIN steps s ON s.id=a.step WHERE s.event=?", (event_id,)).fetchone() is not None

    def event_done(self, event_id: str) -> None:
        self.db.execute("UPDATE events SET state='done' WHERE id=?", (event_id,))

    def step_start(self, step_id: str, event_id: str, agent: str, prospect: str | None, at: str) -> sqlite3.Row:
        self.db.execute(
            "INSERT INTO steps(id, event, agent, prospect, state, started_at) VALUES (?,?,?,?, 'started', ?) "
            "ON CONFLICT(id) DO UPDATE SET runs = runs + 1, state = CASE WHEN state='done' THEN 'done' ELSE 'started' END",
            (step_id, event_id, agent, prospect, at))
        return self.db.execute("SELECT * FROM steps WHERE id=?", (step_id,)).fetchone()

    def step_end(self, step_id: str, at: str, state: str = "done") -> None:
        self.db.execute("UPDATE steps SET state=?, ended_at=? WHERE id=?", (state, at, step_id))

    def save_answer(self, step_id: str, at: str, reply: dict[str, Any]) -> None:
        self.db.execute("INSERT OR IGNORE INTO answers(step, at, reply) VALUES (?,?,?)", (step_id, at, json.dumps(reply)))

    def saved_answer(self, step_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT reply FROM answers WHERE step=?", (step_id,)).fetchone()
        return json.loads(row["reply"]) if row else None

    def last_step_at(self, agent: str) -> str | None:
        row = self.db.execute("SELECT max(ended_at) AS t FROM steps WHERE agent=? AND state='done'", (agent,)).fetchone()
        return row["t"] if row else None

    def add_trace(self, step_id: str, at: str, record: dict[str, Any]) -> None:
        self.db.execute("INSERT INTO traces(step, at, record) VALUES (?,?,?)", (step_id, at, json.dumps(record, sort_keys=True)))

    def traces(self) -> list[dict[str, Any]]:
        return [{"seq": r["seq"], "step": r["step"], "at": r["at"], **json.loads(r["record"])}
                for r in self.db.execute("SELECT * FROM traces ORDER BY seq")]

    def spend_today(self, agent: str, day: str) -> float:
        total = 0.0
        for r in self.db.execute("SELECT record FROM traces WHERE at LIKE ?", (day + "%",)):
            rec = json.loads(r["record"])
            if rec.get("agent_id") == agent:
                total += float((rec.get("model") or {}).get("cost_usd", 0))
        return total

    # ---- outbox ------------------------------------------------------------------------------------------------
    def outbox_get(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM outbox WHERE key=?", (key,)).fetchone()

    def outbox_claim(self, key: str, kind: str, target: str, payload: dict[str, Any], at: str) -> bool:
        """Record the action before it runs. True if this call claimed it; False if the key was already there."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO outbox(key, kind, target, payload, state, attempts, created_at) "
            "VALUES (?,?,?,?, 'claimed', 0, ?)",
            (key, kind, target, json.dumps(payload, sort_keys=True), at),
        )
        return cur.rowcount == 1

    def outbox_attempt(self, key: str) -> None:
        self.db.execute("UPDATE outbox SET attempts = attempts + 1 WHERE key=?", (key,))

    def outbox_not_tried(self, key: str) -> None:
        self.db.execute("UPDATE outbox SET attempts = attempts - 1 WHERE key=? AND attempts > 0", (key,))

    def outbox_done(self, key: str, at: str, result: dict[str, Any]) -> None:
        self.db.execute("UPDATE outbox SET state='done', done_at=?, result=? WHERE key=?", (at, json.dumps(result), key))

    def outbox_failed(self, key: str, at: str, result: dict[str, Any]) -> None:
        self.db.execute("UPDATE outbox SET state='failed', done_at=?, result=? WHERE key=?", (at, json.dumps(result), key))

    def outbox_release(self, key: str) -> None:
        """Drop a claim whose action was never performed (the service confirmed it has no record of the key)."""
        self.db.execute("DELETE FROM outbox WHERE key=? AND state='claimed'", (key,))

    def outbox_effects_pending(self) -> list[sqlite3.Row]:
        """Done actions whose effects were never applied (the process died in between)."""
        return self.db.execute("SELECT * FROM outbox WHERE state='done' AND effects_at IS NULL "
                               "ORDER BY created_at").fetchall()

    def outbox_effects_done(self, key: str, at: str) -> None:
        self.db.execute("UPDATE outbox SET effects_at=? WHERE key=?", (at, key))

    def set_order_state(self, prospect: str, state: str, at: str) -> None:
        self.db.execute("UPDATE pipeline SET order_state=?, updated_at=? WHERE prospect=?", (state, at, prospect))

    def outbox_unfinished(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM outbox WHERE state='claimed' ORDER BY created_at").fetchall()

    def close(self) -> None:
        self.db.close()
