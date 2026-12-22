"""The sandbox services our own sales week runs against: mail, the owner's calendar and the delivery channel.

Each one is a Service for the outbox (perform + lookup by key), so the same exactly-once logic covers emails, call
bookings and pilot orders. Each can be told to fail for a while, to test retries. Nothing here can reach the outside
world: mail only goes to addresses ending in sandbox.test, and anything else is refused before it is stored.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Callable

from .outbox import TransientError
from .store import Store

SANDBOX_ADDRESS = re.compile(r"^[^@\s]+@([a-z0-9-]+\.)*sandbox\.test$", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sb_mail (
  key TEXT PRIMARY KEY, message_id TEXT NOT NULL, sent_at TEXT NOT NULL, to_addr TEXT NOT NULL, body TEXT NOT NULL,
  payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_bookings (
  key TEXT PRIMARY KEY, slot TEXT NOT NULL UNIQUE, with_addr TEXT NOT NULL, booked_at TEXT NOT NULL, kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_orders (
  order_id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, submitted_at TEXT NOT NULL, payload TEXT NOT NULL
);
"""


class LeftSandbox(Exception):
    """An attempt to send outside the sandbox. Never retried."""


class _Faults:
    """Make a service fail between two virtual times (a brownout)."""

    def __init__(self, clock: Callable[[], datetime]):
        self.clock = clock
        self.windows: list[tuple[datetime, datetime]] = []

    def add(self, start: datetime, end: datetime) -> None:
        self.windows.append((start, end))

    def check(self, name: str) -> None:
        now = self.clock()
        if any(a <= now < b for a, b in self.windows):
            raise TransientError(f"{name} unavailable (brownout)")


class MailSandbox:
    def __init__(self, store: Store, clock: Callable[[], datetime],
                 on_sent: Callable[[dict[str, Any]], None] | None = None):
        self.db = store.db
        self.db.executescript(SCHEMA)
        self.clock = clock
        self.faults = _Faults(clock)
        self.on_sent = on_sent  # the market hears about each delivered message

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        to = payload.get("to") or ""
        if not SANDBOX_ADDRESS.match(to):
            raise LeftSandbox(f"refused: {to!r} is not a sandbox address")
        self.faults.check("mail")
        found = self.lookup(kind, key)
        if found:  # the service itself also dedupes by key
            return found
        n = self.db.execute("SELECT count(*) FROM sb_mail").fetchone()[0] + 1
        msg = {"message_id": f"out-{n}", "to": to, "sent_at": self.clock().isoformat(), "body": payload.get("text", "")}
        self.db.execute("INSERT INTO sb_mail VALUES (?,?,?,?,?,?)",
                        (key, msg["message_id"], msg["sent_at"], to, msg["body"], json.dumps(payload, sort_keys=True)))
        if self.on_sent:
            self.on_sent({**msg, "key": key, "claims": payload.get("claims", []), "refs": payload.get("refs", [])})
        return msg

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        r = self.db.execute("SELECT * FROM sb_mail WHERE key=?", (key,)).fetchone()
        return None if r is None else {"message_id": r["message_id"], "to": r["to_addr"], "sent_at": r["sent_at"],
                                       "body": r["body"]}

    def sent(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM sb_mail ORDER BY sent_at, message_id")]


class CalendarSandbox:
    """The owner's calendar: working-day slots; a slot can be booked once, at least one working day ahead (R13)."""

    def __init__(self, store: Store, clock: Callable[[], datetime], *, hours: tuple[int, ...] = (9, 11, 14, 16),
                 busy: set[str] | None = None):
        self.db = store.db
        self.db.executescript(SCHEMA)
        self.clock = clock
        self.hours = hours
        self.busy = busy or set()
        self.faults = _Faults(clock)

    def free_slots(self, days: int = 10) -> list[str]:
        now = self.clock()
        taken = {r["slot"] for r in self.db.execute("SELECT slot FROM sb_bookings")} | self.busy
        out = []
        d = now.date() + timedelta(days=1)
        while len(out) < days * len(self.hours) and d <= now.date() + timedelta(days=days + 4):
            if d.weekday() < 5:
                for h in self.hours:
                    slot = f"{d.isoformat()}T{h:02d}:00:00+00:00"
                    if slot not in taken:
                        out.append(slot)
            d += timedelta(days=1)
        return out

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.faults.check("calendar")
        found = self.lookup(kind, key)
        if found:
            return found
        slot = payload.get("slot")
        if slot not in self.free_slots():
            return {"booked": False, "reason": f"slot {slot!r} is not free"}
        self.db.execute("INSERT INTO sb_bookings VALUES (?,?,?,?,?)",
                        (key, slot, payload.get("to") or "", self.clock().isoformat(), payload.get("kind", "call")))
        return {"booked": True, "slot": slot}

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        r = self.db.execute("SELECT * FROM sb_bookings WHERE key=?", (key,)).fetchone()
        return None if r is None else {"booked": True, "slot": r["slot"]}


class DeliverySandbox:
    """A stand-in for the harness's Factory contract v1 front door: submit_order, then order_status.

    The same order_id again gets the first answer (as the Week 2 front door does). The order moves through the
    contract's states over virtual time. It records orders; it does not build anything (D7, disclosed in CLAIMS).
    """

    STATES = [("queued", 0), ("discovering", 1), ("building", 6), ("testing", 20), ("deploying", 30), ("live", 32)]
    FIELDS = ("order_id", "run_id", "kind", "client_name", "request_text", "virtual_now")

    def __init__(self, store: Store, clock: Callable[[], datetime], *, max_open: int = 1):
        self.db = store.db
        self.db.executescript(SCHEMA)
        self.clock = clock
        self.faults = _Faults(clock)
        self.max_open = max_open  # the Week 2 front door has run one order at a time

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.faults.check("delivery")
        missing = [f for f in self.FIELDS if not payload.get(f)]
        if missing:
            return {"accepted": False, "message": f"missing order fields: {missing}"}
        r = self.db.execute("SELECT * FROM sb_orders WHERE order_id=?", (payload["order_id"],)).fetchone()
        if r:
            return {"accepted": True, "product_id": f"prod-{payload['order_id']}", "message": "same order; first answer"}
        open_orders = [o for o in self._orders() if self.status(o["order_id"])["state"] != "live"]
        if len(open_orders) >= self.max_open:
            return {"accepted": False, "message": "one order at a time: another order is still open"}
        self.db.execute("INSERT INTO sb_orders VALUES (?,?,?,?)",
                        (payload["order_id"], key, self.clock().isoformat(), json.dumps(payload, sort_keys=True)))
        return {"accepted": True, "product_id": f"prod-{payload['order_id']}", "message": "order accepted"}

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        r = self.db.execute("SELECT * FROM sb_orders WHERE key=?", (key,)).fetchone()
        return None if r is None else {"accepted": True, "product_id": f"prod-{r['order_id']}", "message": "found"}

    def _orders(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM sb_orders ORDER BY submitted_at")]

    def status(self, order_id: str) -> dict[str, Any]:
        self.faults.check("delivery")
        r = self.db.execute("SELECT * FROM sb_orders WHERE order_id=?", (order_id,)).fetchone()
        if r is None:
            return {"state": "failed", "stage": "unknown", "note": "no such order"}
        hours = (self.clock() - datetime.fromisoformat(r["submitted_at"])).total_seconds() / 3600
        state = [s for s, h in self.STATES if hours >= h][-1]
        return {"state": state, "stage": state, "note": f"{hours:.1f} h since the order",
                "release": "1.0.0" if state == "live" else None}
