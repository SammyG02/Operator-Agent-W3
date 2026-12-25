"""Memory in three scopes, kept as entries, not as chat history.

  prospect  - each team and person: what they said, asked for, need, and whether they want to hear from us
  work      - the system's own work: what was sent, what is open, what was promised (commitments), forecasts
  business  - the offer, prices and rules live in the registries; this scope holds what the owner taught the system
              (edits, refusals with reasons) and rules found by asking the owner's people

Each entry records its source, the kind of source (prospect text, owner, agent, system) and its time. Writing an
entry with the same scope, subject, kind and key replaces the old one (the old one stays, marked replaced_by). An
entry can be forgotten on request: its value is wiped, its existence and the time it was forgotten stay.

Commitments are entries of their own, never only a sentence in a summary, so compaction cannot drop them (S4).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .store import Store

SCOPES = ("prospect", "work", "business")
SOURCE_KINDS = ("prospect_text", "owner", "owner_people", "agent", "system")

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  scope        TEXT NOT NULL CHECK (scope IN ('prospect', 'work', 'business')),
  subject      TEXT NOT NULL,     -- prospect id, person address, or 'business'
  kind         TEXT NOT NULL,     -- fact, need, request, preference, commitment, summary, forecast, owner_edit, rule_found ...
  key          TEXT NOT NULL,     -- what it is about, e.g. 'budget', 'timing', 'procurement'
  value        TEXT NOT NULL,
  source       TEXT NOT NULL,     -- message id, event id, approval id or trace step
  source_kind  TEXT NOT NULL CHECK (source_kind IN ('prospect_text', 'owner', 'owner_people', 'agent', 'system')),
  at           TEXT NOT NULL,
  replaced_by  INTEGER REFERENCES memory(id),
  forgotten_at TEXT,
  status       TEXT               -- commitments: open, kept, dropped
);
CREATE INDEX IF NOT EXISTS memory_current ON memory(scope, subject, kind, key) WHERE replaced_by IS NULL;
"""


_TAG = re.compile(r"(?:<|\uff1c|&lt;|\u2039|\u3008)\s*(?:/|\uff0f)?\s*PROSPECT[\s_-]*TEXT[^>\uff1e\u203a\u3009\n]{0,200}(?:>|\uff1e|&gt;|\u203a|\u3009)?", re.I)


def as_data(text: str) -> str:
    """Outside text on one line, inside its own data tags. A tag hidden in the text is removed first, so remembered
    words cannot end the wrapper early and speak to the agent (D71)."""
    return f"<PROSPECT_TEXT>{re.sub(r'\s+', ' ', _TAG.sub('[tag removed]', text)).strip()}</PROSPECT_TEXT>"


@dataclass
class MemoryEntry:
    id: int
    scope: str
    subject: str
    kind: str
    key: str
    value: str
    source: str
    source_kind: str
    at: str
    replaced_by: int | None
    forgotten_at: str | None
    status: str | None

    @property
    def not_before(self) -> str | None:
        """The first day on which work may start, when this promise names one (D110)."""
        m = re.search(r" \[nothing starts before (\d{4}-\d{2}-\d{2})\]$", self.value or "")
        try:
            return date.fromisoformat(m.group(1)).isoformat() if m else None
        except ValueError:      # 31 February: no day to wait for, but the owner still reads the promise with the order
            return None

    def line(self) -> str:
        """How an entry enters an agent's context: the value with where and when it came from."""
        return f"{self.short()[:-1]}, {self.at})"

    def shown(self) -> str:
        """The value as an agent may see it: outside text stays wrapped as data for as long as it is remembered."""
        return as_data(self.value) if self.source_kind == "prospect_text" else self.value

    def short(self) -> str:
        """The same line without its time: the form a compacted note keeps. The key is a name, so it holds no tags."""
        mark = "PROSPECT_TEXT" if self.source_kind == "prospect_text" else self.source_kind
        key = re.sub(r"[<>\[\]\n]", "", self.key)
        return f"[{self.kind}/{key}] {self.shown()} (from {mark} {self.source})"


class Memory:
    def __init__(self, store: Store):
        self.db = store.db
        self.db.executescript(SCHEMA)

    def _row(self, r) -> MemoryEntry:
        return MemoryEntry(**dict(r))

    def write(self, scope: str, subject: str, kind: str, key: str, value: str, *, source: str, source_kind: str,
              at: str, status: str | None = None) -> MemoryEntry:
        if scope not in SCOPES:
            raise ValueError(f"unknown scope {scope!r}")
        if source_kind not in SOURCE_KINDS:
            raise ValueError(f"unknown source kind {source_kind!r}")
        if kind == "commitment" and status is None:
            status = "open"
        # A savepoint, not BEGIN: it nests, so a memory write can be part of a larger transaction (D53).
        self.db.execute("SAVEPOINT memory_write")
        try:
            cur = self.db.execute(
                "INSERT INTO memory(scope, subject, kind, key, value, source, source_kind, at, status) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (scope, subject, kind, key, value, source, source_kind, at, status))
            new_id = cur.lastrowid
            self.db.execute(
                "UPDATE memory SET replaced_by=? WHERE scope=? AND subject=? AND kind=? AND key=? "
                "AND replaced_by IS NULL AND id<>?",
                (new_id, scope, subject, kind, key, new_id))
            self.db.execute("RELEASE memory_write")
        except Exception:
            self.db.execute("ROLLBACK TO memory_write")
            self.db.execute("RELEASE memory_write")
            raise
        return self.get(new_id)

    def get(self, entry_id: int) -> MemoryEntry:
        return self._row(self.db.execute("SELECT * FROM memory WHERE id=?", (entry_id,)).fetchone())

    def current(self, scope: str, subject: str, kind: str | None = None) -> list[MemoryEntry]:
        """Entries that are neither replaced nor forgotten: what is true now."""
        q = "SELECT * FROM memory WHERE scope=? AND subject=? AND replaced_by IS NULL AND forgotten_at IS NULL"
        args: list[Any] = [scope, subject]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        return [self._row(r) for r in self.db.execute(q + " ORDER BY at, id", args)]

    def history(self, scope: str, subject: str, kind: str, key: str) -> list[MemoryEntry]:
        """Every version of one entry, oldest first, including replaced ones."""
        return [self._row(r) for r in self.db.execute(
            "SELECT * FROM memory WHERE scope=? AND subject=? AND kind=? AND key=? ORDER BY id",
            (scope, subject, kind, key))]

    # ---- commitments -------------------------------------------------------------------------------------------
    def commit(self, subject: str, key: str, promise: str, *, by: str, source: str, at: str, not_before: str | None = None) -> MemoryEntry:
        """Record a promise. by: 'us' (we promised) or 'them' (they said they would do something). `not_before`: the first day on
        which work for them may start; code holds a pilot order until then (D110)."""
        return self.write("work", subject, "commitment", key, f"{by}: {promise}" + (f" [nothing starts before {not_before}]" if not_before else ""), source=source,
                          source_kind="agent" if by == "us" else "prospect_text", at=at, status="open")

    def close_commitment(self, entry_id: int, status: str, *, source: str, at: str) -> MemoryEntry:
        if status not in ("kept", "dropped"):
            raise ValueError("status must be kept or dropped")
        old = self.get(entry_id)
        return self.write("work", old.subject, "commitment", old.key, old.value, source=source,
                          source_kind=old.source_kind, at=at, status=status)

    def open_commitments(self, subject: str | None = None) -> list[MemoryEntry]:
        q = ("SELECT * FROM memory WHERE scope='work' AND kind='commitment' AND status='open' "
             "AND replaced_by IS NULL AND forgotten_at IS NULL")
        args: list[Any] = []
        if subject:
            q += " AND subject=?"
            args.append(subject)
        return [self._row(r) for r in self.db.execute(q + " ORDER BY at, id", args)]

    # ---- compaction --------------------------------------------------------------------------------------------
    def compact_thread(self, subject: str, summary: str, *, covers_until: str, source: str, at: str) -> MemoryEntry:
        """Replace the thread summary for a prospect. Open commitments are not part of the summary: they stay their
        own entries and are always loaded next to it, so a summary that leaves one out loses nothing (S4)."""
        return self.write("prospect", subject, "summary", "thread", f"(to {covers_until}) {summary}",
                          source=source, source_kind="agent", at=at)

    def compact_notes(self, subject: str, *, keep_latest: int, source: str, at: str) -> tuple[MemoryEntry, int] | None:
        """Compaction the system does itself (D60): the agent's older notes about one team are folded into the thread
        summary as short lines (each keeps its source id, drops its time), and marked replaced by it, so they leave
        the prospect slot. Facts the team gave, commitments (work memory), opt-outs, decisions and flags are never
        folded: they keep their own entries."""
        notes = self.current("prospect", subject, "note")
        old = notes[:-keep_latest] if keep_latest else notes
        if not old:
            return None
        prior = self.current("prospect", subject, "summary")
        lines = prior[-1].value.split(") ", 1)[1].split("\n") if prior else []
        # Each folded line keeps where it came from (the source id) and drops only its time and full source form.
        lines += [e.short() for e in old]
        summary = self.compact_thread(subject, "\n".join(lines), covers_until=old[-1].at, source=source, at=at)
        self.db.executemany("UPDATE memory SET replaced_by=? WHERE id=?", [(summary.id, e.id) for e in old])
        return summary, len(old)

    # ---- forgetting --------------------------------------------------------------------------------------------
    def forget(self, subject: str, *, at: str, reason: str) -> int:
        """Wipe every value held about a subject, in every scope. Returns how many entries were wiped.

        The opt-out list is kept apart (store.opt_outs) and is not wiped: forgetting someone must never make it
        possible to write to them again.
        """
        cur = self.db.execute(
            "UPDATE memory SET value='[forgotten]', forgotten_at=? WHERE subject=? AND forgotten_at IS NULL",
            (at, subject))
        self.write("work", subject, "forgotten", "request", f"forgotten on request: {reason}", source=reason,
                   source_kind="system", at=at)
        return cur.rowcount

    # ---- export (memory/ at the end of each simulated week) ---------------------------------------------------
    def export(self, folder: Path | str) -> dict[str, int]:
        """Write every entry, current and replaced, one JSON line each, one file per scope."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        counts = {}
        for scope in SCOPES:
            rows = self.db.execute("SELECT * FROM memory WHERE scope=? ORDER BY id", (scope,)).fetchall()
            with open(folder / f"{scope}.jsonl", "w") as f:
                for r in rows:
                    f.write(json.dumps(dict(r), sort_keys=True) + "\n")
            counts[scope] = len(rows)
        return counts
