"""The front door for Sim Hours: the five tools of operator contract v1, and the relay that brings the calls to us (D84).

    python -m opagent.simhours          # connects OUT to the relay and serves; needs SIMHOURS_OPERATOR_RELAY_KEY in .env
    python -m opagent.simhours --graded # the same for the graded run, without our own request caps (D94)

Every call is written down before it is answered, and a repeat gets the first answer. The work happens in the run's own
thread (session.py). `deliver` waits for it only until shortly before the deadline, then says "accepted".
The relay loop follows our own Week 2 client (harness/relay.py), rewritten for threads and the standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from . import version
from .mcpclient import McpClient, McpError
from .model import Model
from .openrouter import OpenRouter, read_key
from .registry import DEFAULT_REGISTRY_DIR
from .session import Session, world_token
from .world import SETTINGS, redact

ROOT = Path(__file__).resolve().parent.parent
RELAY = "https://simhours.10academy.org/api/mcp/relay"
KEY = "SIMHOURS_OPERATOR_RELAY_KEY"
KINDS = {"tick", "mail.received", "approval.decided", "owner.changed", "call.updated", "delivery.updated"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (run_id TEXT PRIMARY KEY, n INTEGER, start TEXT NOT NULL, answer TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stops (stop_id TEXT PRIMARY KEY, answer TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS inbox (
  n INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL, virtual_now TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'new',      -- new, taken (read into the run), done (nothing left to do for it)
  status TEXT, summary TEXT,
  first TEXT,                             -- the first answer given; every repeat gets exactly this
  UNIQUE (run_id, event_id)
);
"""


class Inbox:
    """What Sim Hours sent us and what we answered, in one file that outlives a restart. Safe from any thread."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        os.chmod(path, 0o600)                    # it holds the world's token
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.cond = threading.Condition(threading.RLock())

    def q(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self.cond:
            return self.db.execute(sql, args).fetchall()

    def _set(self, sql: str, *args: Any) -> int:
        with self.cond:
            n = self.db.execute(sql, args).rowcount
            self.cond.notify_all()
            return n

    def wake(self) -> None:
        with self.cond:
            self.cond.notify_all()

    def wait(self, run: str, seconds: float, stopped: threading.Event) -> None:
        with self.cond:     # asked under the lock, so a stop or an event just before the sleep is never missed
            if not stopped.is_set() and not self.db.execute("SELECT 1 FROM inbox WHERE run_id=? AND state='new' AND status IS NULL", (run,)).fetchone():
                self.cond.wait(seconds)

    def add(self, run: str, eid: str, kind: str, virtual_now: str, payload: Any) -> None:
        self._set("INSERT OR IGNORE INTO inbox(run_id, event_id, kind, virtual_now, payload) VALUES (?,?,?,?,?)",
                  run, eid, kind, virtual_now, json.dumps(payload, ensure_ascii=False))

    def get(self, run: str, eid: str) -> sqlite3.Row | None:
        return next(iter(self.q("SELECT * FROM inbox WHERE run_id=? AND event_id=?", run, eid)), None)

    def untaken(self, run: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM inbox WHERE run_id=? AND state='new' ORDER BY n", run)

    def unanswered(self, run: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM inbox WHERE run_id=? AND state='taken' ORDER BY n", run)

    def count(self, run: str) -> int:
        return self.q("SELECT count(*) AS c FROM inbox WHERE run_id=?", run)[0]["c"]

    def taken(self, run: str, eid: str, known: bool) -> None:
        self._set("UPDATE inbox SET state='taken', status=? WHERE run_id=? AND event_id=?", "handled" if known else "ignored", run, eid)

    def answer(self, run: str, eid: str, status: str, summary: str) -> None:
        self._set("UPDATE inbox SET status=?, summary=? WHERE run_id=? AND event_id=?", status, summary, run, eid)

    def settle(self, run: str, summary: str) -> None:
        self._set("UPDATE inbox SET state='done', summary=? WHERE run_id=? AND state='taken'", summary, run)


class FrontDoor:
    def __init__(self, var: Path = ROOT / "var" / "simhours", *, model: Callable[[], Model] = OpenRouter,
                 settings: dict[str, Any] | None = None):
        self.var, self.make_model = var, model
        self.cfg = settings or yaml.safe_load((DEFAULT_REGISTRY_DIR / SETTINGS).read_text())
        self.inbox = Inbox(var / "front.sqlite")
        self.lock = threading.RLock()
        self.sessions: dict[str, Session] = {}
        for r in self.inbox.q("SELECT * FROM sessions WHERE state='open' ORDER BY n"):  # after a restart: carry on
            self._run(json.loads(r["start"]))   # `expires_at` may be virtual time; a dead token ends the run by itself

    def _run(self, start: dict[str, Any]) -> None:
        folder = self.var / "".join(c if c.isalnum() or c in "-_" else "_" for c in start["run_id"])[:80]
        s = Session(start, folder, self.inbox, self.make_model(), settings=self.cfg)
        self.sessions[start["run_id"]] = s
        s.thread.start()

    def _current(self, run_id: str | None = None) -> str | None:
        if run_id and self.inbox.q("SELECT 1 FROM sessions WHERE run_id=?", run_id):
            return run_id
        r = self.inbox.q("SELECT run_id FROM sessions ORDER BY n DESC LIMIT 1")
        return r[0]["run_id"] if r else None

    # ---- the five tools ------------------------------------------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        models = yaml.safe_load((DEFAULT_REGISTRY_DIR / "models.yaml").read_text())["profiles"]
        return {"contract": "operator", "contract_version": "1", "name": "operator-agent", "version": version.fingerprint()[:12],
                "models": sorted({m for ms in models.values() for m in ms}), "capabilities": sorted(KINDS)}

    def start_session(self, a: dict[str, Any]) -> dict[str, Any]:
        run_id, world = a.get("run_id"), a.get("world") or {}
        if not isinstance(run_id, str) or not run_id:
            return {"accepted": False, "message": "run_id is missing"}
        with self.lock:
            if first := self.inbox.q("SELECT answer FROM sessions WHERE run_id=?", run_id):
                return json.loads(first[0]["answer"])
            # A "no" ends the run at once, so a field we do not find is never a reason for one (D85): the run opens, waits, and
            # says in its log what is missing.
            missing = [k for k, v in (("world.mcp_url", world.get("mcp_url")), ("a world token", world_token(a)),
                                      ("brief", a.get("brief")), ("virtual_now", a.get("virtual_now"))) if not v]
            answer = {"accepted": True, "message": f"Started; not found: {', '.join(missing)}." if missing else "Started."}
            n = len(self.inbox.q("SELECT 1 FROM sessions")) + 1
            for s in self.sessions.values():    # one open run per person: a new one means the one before it has ended
                s.stop(wait=2)
            self.inbox._set("UPDATE sessions SET state='replaced' WHERE state='open'")
            self.inbox._set("INSERT INTO sessions VALUES (?,?,?,?,?)", run_id, n, json.dumps(a), json.dumps(answer), "open")
            self._run(a)
            return answer

    def deliver(self, a: dict[str, Any], *, run_id: str | None = None, wait: float | None = None) -> dict[str, Any]:
        eid = str(a.get("event_id") or "")
        run = self._current(run_id)
        if not eid or run is None:
            return {"event_id": eid, "status": "ignored", "summary": "No run is open." if eid else "event_id is missing."}
        with self.lock:
            session = self.sessions.get(run)
            if self.inbox.get(run, eid) is None and (session is None or session.stopped.is_set() or session.over.is_set()):
                return {"event_id": eid, "status": "ignored", "summary": "This run has been stopped."}
            self.inbox.add(run, eid, str(a.get("kind")), str(a.get("virtual_now") or ""), a.get("payload") or {})
        end = time.monotonic() + (self.cfg["timing"]["deliver_wait_s"] if wait is None else wait)
        with self.inbox.cond:
            while True:
                r = self.inbox.get(run, eid)
                if r["first"]:
                    return json.loads(r["first"])
                left = end - time.monotonic()
                gone = session is None or session.stopped.is_set() or session.over.is_set() or session.stuck
                if r["state"] == "done" or r["status"] == "deferred" or left <= 0 or gone:
                    break
                self.inbox.cond.wait(min(left, 1))
            out = {"event_id": eid, "status": r["status"] if r["state"] == "done" or r["status"] == "deferred" else "accepted",
                   "summary": r["summary"] or "Stored; the agents are working on it."}
            self.inbox._set("UPDATE inbox SET first=? WHERE run_id=? AND event_id=?", json.dumps(out), run, eid)
            return out

    def status(self, *, run_id: str | None = None) -> dict[str, Any]:
        run = self._current(run_id)
        s = self.sessions.get(run) if run else None
        if s is None:
            return {"state": "idle", "in_flight": []}
        open_ = [r["event_id"] for r in self.inbox.q("SELECT event_id FROM inbox WHERE run_id=? AND state!='done' ORDER BY n", run)]
        state = "stopped" if s.stopped.is_set() or s.over.is_set() else "working" if open_ or not s.ready else "idle"
        return {"state": state, "in_flight": [] if state == "stopped" else open_[:100],
                "memory_version": str(getattr(s, "business", {}).get("version", 0))}

    def stop(self, a: dict[str, Any], *, run_id: str | None = None) -> dict[str, Any]:
        sid = str(a.get("stop_id") or "")
        run = self._current(run_id)
        sid = f"{run}|{sid}"        # a stop belongs to one run: the same id in a later run must stop that one too
        if first := self.inbox.q("SELECT answer FROM stops WHERE stop_id=?", sid):
            return json.loads(first[0]["answer"])
        s = self.sessions.get(run) if run else None
        ok, left = True, 0
        if s is not None:
            s.stopped.set()                 # first of all: from here no new write can begin
            self.inbox._set("UPDATE sessions SET state='stopped' WHERE run_id=?", run)   # a restart does not wake it again
            ok = s.stop()
            try:
                left = s.open_actions()
            except sqlite3.Error:
                left = 0
        answer = {"stopped": ok, "open_actions": left}
        if ok:      # a "no" is not kept: the next try may find the last write finished
            self.inbox._set("INSERT OR IGNORE INTO stops VALUES (?,?)", sid, json.dumps(answer))
        return answer

    def hook(self, item: dict[str, Any]) -> dict[str, Any]:
        """The market tells how an order goes on in a web message of its own, beside `deliver` (practice run 2, D124). It is stored and answered at once;
        the same message again changes nothing. Any other kind is left alone."""
        body = item.get("body") if isinstance(item.get("body"), dict) else {}
        run, kind = item.get("run_id"), str(item.get("type") or body.get("type") or "")
        with self.lock:
            session = self.sessions.get(run) if run else None
            if kind != "delivery.updated" or session is None or session.stopped.is_set() or session.over.is_set() or not isinstance(body.get("data"), dict):
                return {"status": "ignored"}
            self.inbox.add(run, f"hook:{item.get('webhook_id') or item.get('message_id')}", kind, "", body["data"])
        session.inbox.wake()
        return {"status": "accepted"}

    def call(self, tool: str, args: dict[str, Any], *, run_id: str | None = None, seconds: float | None = None) -> dict[str, Any]:
        if tool == "describe":
            return self.describe()
        if tool == "start_session":
            return self.start_session(args)
        if tool == "deliver":
            limit = self.cfg["timing"]["deliver_wait_s"]
            left = limit if seconds is None else max(0.0, min(seconds - self.cfg["timing"]["deliver_margin_s"], 110))
            return self.deliver(args, run_id=run_id, wait=left)
        if tool == "status":
            return self.status(run_id=run_id)
        if tool == "stop":
            return self.stop(args, run_id=run_id)
        raise KeyError(tool)

    def close(self) -> None:
        for s in self.sessions.values():
            s.stop(wait=2)
            s.thread.join(timeout=5)


class Relay:
    """Two pollers take items, answer the receipt at once and hand the work to a pool; the first reply counts."""
    POLLERS, WAIT_S = 2, 20

    def __init__(self, door: FrontDoor, key: str, url: str = RELAY, *, client: Callable[..., McpClient] = McpClient):
        self.door, self.url, self.key, self.client = door, url, key, client
        self.halt = threading.Event()
        self.refused: str | None = None
        self.pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="relay")
        self.local = threading.local()      # one connection per thread: a slow call never holds up a health check
        self.busy: set[str] = set()
        self.lock = threading.Lock()
        self.log = door.var / "relay.jsonl"

    def _c(self) -> McpClient:
        if not hasattr(self.local, "c"):
            self.local.c = self.client(self.url, self.key, timeout=self.WAIT_S + 15)
        return self.local.c

    def _note(self, rec: dict[str, Any]) -> None:
        with self.lock, open(self.log, "a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **redact(rec)}, default=str) + "\n")

    def run(self) -> None:
        pollers = [threading.Thread(target=self._poll, args=(i,), daemon=True) for i in range(self.POLLERS)]
        for t in pollers:
            t.start()
        for t in pollers:
            t.join()
        if self.refused:
            raise SystemExit(f"the relay refused the key: {self.refused}")

    def _poll(self, n: int) -> None:
        fails = 0
        while not self.halt.is_set():
            try:
                got = self._c().call("endpoint_inbox_next", {"wait_s": self.WAIT_S})
                fails = 0
            except McpError as e:
                self._note({"poller": n, "error": str(e)[:300]})
                if "relay_too_many_polls" in str(e):
                    self.halt.wait(5 + 3 * n)       # an old poll is still counted: wait, do not reconnect
                    continue
                if e.over:
                    self.refused = str(e)[:200]
                    self.halt.set()
                    return
                fails += 1
                self.halt.wait(e.retry_after or min(2 ** fails, 30) * random.uniform(0.5, 1))
                continue
            item = got.get("item") if isinstance(got, dict) else None
            if not isinstance(item, dict) or not item.get("message_id"):
                continue
            with self.lock:
                if item["message_id"] in self.busy:
                    continue        # sent again while we are still working on it
                self.busy.add(item["message_id"])
            self.pool.submit(self._ack, item["message_id"])
            self.pool.submit(self._one, item)

    def _ack(self, mid: str) -> None:
        try:
            self._c().call("endpoint_inbox_ack", {"message_id": mid}, timeout=10)
        except McpError:
            pass        # it comes back after 30 s with the same id, and gets the same answer

    def _one(self, item: dict[str, Any]) -> None:
        mid, t0 = item["message_id"], time.monotonic()
        try:
            try:
                body = {"output": self._handle(item)}
            except KeyError as e:
                body = {"error": {"code": "unknown_tool", "message": f"no tool {e}"}}
            except Exception as e:
                body = {"error": {"code": "internal", "message": type(e).__name__}}
            for i in range(4):
                try:
                    res = self._c().call("endpoint_reply", {"message_id": mid, **body}, timeout=10)
                    break
                except McpError as e:
                    res = f"not sent: {e}"[:200]
                    if not e.temporary:
                        break
                    time.sleep(0.5 * 2 ** i)
            self._note({"item": item, "reply": body, "result": res, "seconds": round(time.monotonic() - t0, 2)})
        finally:
            with self.lock:
                self.busy.discard(mid)

    def _handle(self, item: dict[str, Any]) -> dict[str, Any]:
        kind = item.get("kind")
        if kind in ("health", "probe"):
            return self.door.describe()
        if kind == "webhook":
            return self.door.hook(item)
        args = item.get("args") or {}
        args = json.loads(args) if isinstance(args, str) else args
        ms = item.get("deadline_ms")
        left = None
        if isinstance(ms, (int, float)):        # a moment in time, or a length of time; both have been seen in documents
            left = ms / 1000 - time.time() if ms > 1e11 else ms / 1000
        return self.door.call(str(item.get("tool")), args, run_id=item.get("run_id"), seconds=left)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=RELAY)
    ap.add_argument("--graded", action="store_true", help="for the graded run only: no request is kept back and our own caps are out of the way (D94)")
    a = ap.parse_args()
    key = read_key(KEY)
    read_key(yaml.safe_load((DEFAULT_REGISTRY_DIR / "models.yaml").read_text())["key_env"])     # fail now, not in the middle of a run
    door = FrontDoor(model=lambda: OpenRouter(graded=a.graded))
    m = OpenRouter(graded=a.graded)
    left = m.quota()
    print(f"{'GRADED RUN' if a.graded else 'Practice'} limits: {m.limits['requests_per_run']} tries a run, {m.limits['keep_for_later']} kept back; "
          f"{'unknown' if left is None else left} free requests left today.", flush=True)
    print("Serving the operator contract through the relay. Stop with Ctrl-C.", flush=True)
    try:
        Relay(door, key, a.url).run()
    except KeyboardInterrupt:
        pass        # the runs are left open on purpose: the next start carries on with them


if __name__ == "__main__":
    main()
