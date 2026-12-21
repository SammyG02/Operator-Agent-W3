"""The system's durable state in one SQLite file: outbox, opt-outs, approvals, sent messages and the kill switch.

Every write that matters is one transaction, so a crash leaves either the old state or the new one, never half.
Times are passed in (virtual time in the sales week), never read from the clock here.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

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
  result      TEXT                        -- JSON answer of the service
);
CREATE TABLE IF NOT EXISTS opt_outs (
  address     TEXT PRIMARY KEY,
  at          TEXT NOT NULL,
  source      TEXT NOT NULL               -- the message or event it came from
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
  action      TEXT NOT NULL,              -- JSON of the proposed action
  refs        TEXT NOT NULL,              -- JSON: registry refs the action was checked against
  reasons     TEXT NOT NULL,              -- JSON: why it waits
  state       TEXT NOT NULL CHECK (state IN ('waiting', 'approved', 'refused', 'stale')),
  created_at  TEXT NOT NULL,
  decided_at  TEXT,
  decided_by  TEXT,
  note        TEXT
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
  updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control (
  name        TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  at          TEXT NOT NULL,
  by          TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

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

    # ---- messages ----------------------------------------------------------------------------------------------
    def record_message(self, direction: str, address: str, at: str, body: str, *, prospect_id: str | None = None,
                       outbox_key: str | None = None, refs: list[str] | None = None) -> None:
        self.db.execute(
            "INSERT INTO messages(direction, address, prospect_id, at, outbox_key, body, refs) VALUES (?,?,?,?,?,?,?)",
            (direction, address.lower(), prospect_id, at, outbox_key, body, json.dumps(refs or [])),
        )

    def messages_with(self, address: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM messages WHERE address=? ORDER BY at, id", (address.lower(),)).fetchall()

    # ---- approvals ---------------------------------------------------------------------------------------------
    def add_approval(self, approval_id: str, action: dict[str, Any], refs: list[str], reasons: list[str], at: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO approvals(id, action, refs, reasons, state, created_at) VALUES (?,?,?,?, 'waiting', ?)",
            (approval_id, json.dumps(action, sort_keys=True), json.dumps(refs), json.dumps(reasons), at),
        )

    def decide_approval(self, approval_id: str, approved: bool, at: str, by: str, note: str = "") -> None:
        cur = self.db.execute(
            "UPDATE approvals SET state=?, decided_at=?, decided_by=?, note=? WHERE id=? AND state='waiting'",
            ("approved" if approved else "refused", at, by, note, approval_id),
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

    def outbox_done(self, key: str, at: str, result: dict[str, Any]) -> None:
        self.db.execute("UPDATE outbox SET state='done', done_at=?, result=? WHERE key=?", (at, json.dumps(result), key))

    def outbox_failed(self, key: str, at: str, result: dict[str, Any]) -> None:
        self.db.execute("UPDATE outbox SET state='failed', done_at=?, result=? WHERE key=?", (at, json.dumps(result), key))

    def outbox_release(self, key: str) -> None:
        """Drop a claim whose action was never performed (the service confirmed it has no record of the key)."""
        self.db.execute("DELETE FROM outbox WHERE key=? AND state='claimed'", (key,))

    def outbox_unfinished(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM outbox WHERE state='claimed' ORDER BY created_at").fetchall()

    def close(self) -> None:
        self.db.close()
