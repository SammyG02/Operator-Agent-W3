"""The services of a Sim Hours world behind our outbox: mail, calendar, approvals, pipeline record and delivery (D84).

The world's own tool list decides what is called: `registries/simhours.yaml` holds the name patterns and the names a field
may have. Every write goes through `write`, which holds one lock, checks the gate (stopped? an owner's change not yet
read?), records the call before making it, and passes our fixed key, so nothing is written twice or after a stop.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from . import pages, style
from .mcpclient import McpClient, McpError
from .outbox import Held, TransientError
from .store import Store

SETTINGS = "simhours.yaml"
_SECRET = re.compile(r"token|secret|password|authorization|headers", re.I)
_COUNTS = re.compile(r"tokens(?:_details)?$", re.I)      # "prompt_tokens": 812 is a number we need, not a key

SCHEMA = """
CREATE TABLE IF NOT EXISTS sim_calls (
  key TEXT PRIMARY KEY, role TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL, at TEXT NOT NULL,
  state TEXT NOT NULL,                    -- sent (no answer yet), done, unknown (it may have happened: never repeated)
  result TEXT
);
CREATE TABLE IF NOT EXISTS sim_people (
  address TEXT PRIMARY KEY,               -- how our system names them; `theirs` is what the world calls them
  theirs TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL, side TEXT NOT NULL, prospect TEXT
);
CREATE TABLE IF NOT EXISTS sim_links (
  kind TEXT NOT NULL, ours TEXT NOT NULL, theirs TEXT NOT NULL, PRIMARY KEY (kind, ours)
);
CREATE TABLE IF NOT EXISTS sim_records (prospect TEXT PRIMARY KEY, record TEXT NOT NULL, synced TEXT);
"""


class Refused(Exception):
    """The world said no for good. Retrying the same call cannot help."""


class RunOver(Exception):
    """The run has ended or its token is refused: nothing more is called."""


def redact(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: "<redacted>" if _SECRET.search(str(k)) and not (_COUNTS.search(str(k)) and not isinstance(v, str)) else redact(v)
                for k, v in x.items()}
    return [redact(v) for v in x] if isinstance(x, list) else x


def pick(rec: Any, *names: str) -> Any:
    """The first of these fields that holds something, looking one level into a wrapped record too."""
    if not isinstance(rec, dict):
        return None
    for n in names:
        if rec.get(n) not in (None, "", [], {}):
            return rec[n]
    return None


def rows(data: Any) -> list[Any]:
    """The list inside an answer, whatever it is called."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                return v
        for v in data.values():
            if isinstance(v, dict) and (found := rows(v)):
                return found
    return []


def when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(re.sub(r"\s*(?:Z|UTC)$", "+00:00", value.strip()))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class World:
    def __init__(self, client: McpClient, store: Store, settings: dict[str, Any], *, log: Path,
                 gate: Callable[[dict[str, Any]], str | None], clock: Callable[[], datetime],
                 notify: Callable[[str, str], None] = lambda key, text: None):
        self.client, self.store, self.cfg, self.log = client, store, settings, log
        self.gate, self.clock, self.notify = gate, clock, notify
        self.lock = threading.Lock()      # held during every write; `stop` waits for it, so none can follow its answer
        self.tools: dict[str, dict[str, Any]] = {}
        self.role: dict[str, str] = {}
        store.db.executescript(SCHEMA)

    # ---- finding the tools ---------------------------------------------------------------------------------------
    def connect(self) -> dict[str, str]:
        self.tools = {t["name"]: t.get("inputSchema") or {} for t in self._try(self.client.tools)}
        named = {r: (v if isinstance(v, str) else v["name"]) for r, v in (self.cfg.get("tools") or {}).items()}
        taken: set[str] = set(named.values())
        self.role = {r: n for r, n in named.items() if n in self.tools}
        for role, patterns in self.cfg["roles"].items():
            if role in self.role:
                continue
            found = next((n for p in patterns for n in self.tools if n not in taken and re.search(p, n, re.I)), None)
            if found:
                self.role[role] = found
                taken.add(found)
        self._note({"tools": self.tools, "roles": self.role})
        return self.role

    def has(self, role: str) -> bool:
        return role in self.role

    def _arguments(self, role: str, values: dict[str, Any]) -> dict[str, Any]:
        """Our values under the names this tool's own schema uses; a required field we cannot fill is a refusal."""
        schema = self.tools[self.role[role]]
        props = schema.get("properties") or {}
        blank = {k for k, v in values.items() if v == ""}
        values = {k: v for k, v in values.items() if v not in (None, "")}
        if not props:
            return values
        named = (self.cfg.get("tools") or {}).get(role) or {}
        fixed = named.get("args", {}) if isinstance(named, dict) and named["name"] == self.role[role] else {}
        exact = bool(fixed) and set(fixed) <= set(props) and set(schema.get("required") or []) <= set(fixed)    # a tool of that name with other fields is guessed as before
        out: dict[str, Any] = {theirs: self._as(props[theirs], values[ours]) for theirs, ours in fixed.items()
                               if theirs in props and ours in values}
        used = {ours for theirs, ours in fixed.items() if theirs in props}
        names = {"-": []} if exact else self.cfg["args"]        # every field of a named tool is known: none is guessed
        # The likeliest name of every value first, so a loose one ("id", "status") never takes another value's field.
        for rank in range(max(len(n) for n in names.values())):
            for ours, value in values.items():
                options = names.get(ours, [ours])
                if ours in used or rank >= len(options) or options[rank] not in props or options[rank] in out:
                    continue
                out[options[rank]] = self._as(props[options[rank]], value)
                used.add(ours)
        for name, p in props.items():
            if name not in out and "const" in p:
                out[name] = p["const"]
            if name not in out and fixed.get(name) in blank and name in (schema.get("required") or []):
                out[name] = ""          # we know that there is none, and the tool wants to be told
            # A reason may be shortened; a message, a name or an id may not, and is refused by the world instead.
            if fixed.get(name) in ("reason", "subject", "request_text") and isinstance(out.get(name), str) and p.get("maxLength"):
                out[name] = out[name][:p["maxLength"]]
        missing = [r for r in schema.get("required") or [] if r not in out]
        if missing:
            raise Refused(f"{self.role[role]} needs {missing}, which we do not know how to fill")
        return out

    @staticmethod
    def _as(prop: dict[str, Any], value: Any) -> Any:
        kinds = {prop.get("type")} | {x.get("type") for x in prop.get("anyOf") or []}
        if "integer" in kinds and isinstance(value, float):
            return round(value)
        if "string" in kinds and not isinstance(value, str):
            return json.dumps(value) if isinstance(value, (dict, list)) else str(value)
        if "array" in kinds and "string" not in kinds and not isinstance(value, list):
            return [value]
        if "object" in kinds and "string" not in kinds and not isinstance(value, dict):
            return {"text": value}
        return value

    def options(self, role: str, ours: str) -> list[str]:
        """The values a tool allows for one of our fields, such as its pipeline stages."""
        props = self.tools.get(self.role.get(role, ""), {}).get("properties") or {}
        for n in self.cfg["args"][ours]:
            p = props.get(n) or {}
            for s in [p, *(p.get("anyOf") or [])]:
                if s.get("enum"):
                    return [str(x) for x in s["enum"]]
        return []

    # ---- calling them --------------------------------------------------------------------------------------------
    def _note(self, rec: dict[str, Any]) -> None:
        with open(self.log, "a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "virtual": self.clock().isoformat(), **redact(rec)}, default=str) + "\n")

    def _try(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except McpError as e:
            if e.over:
                raise RunOver(str(e)) from None
            if e.temporary:
                raise TransientError(str(e)) from None
            raise Refused(str(e)) from None

    def read(self, role: str, **values: Any) -> Any:
        if not self.has(role):
            raise Refused(f"this world has no tool for {role}")
        args = self._arguments(role, values)
        try:
            data = self._try(lambda: self.client.call(self.role[role], args))
        except Exception as e:
            self._note({"read": self.role[role], "args": args, "error": f"{type(e).__name__}: {e}"})
            raise
        self._note({"read": self.role[role], "args": args, "result": data})
        return data

    def done(self, key: str) -> Any:
        """What came of this key earlier; None if nothing did."""
        r = self.store.db.execute("SELECT * FROM sim_calls WHERE key=?", (key,)).fetchone()
        return json.loads(r["result"]) if r is not None and r["state"] in ("done", "unknown") else None

    def write(self, role: str, key: str, **values: Any) -> Any:
        if (found := self.done(key)) is not None:
            return found
        if not self.has(role):
            raise Refused(f"this world has no tool for {role}")
        tool, db = self.role[role], self.store.db
        sent_key = key if len(key) <= 200 else f"{key[:120]}:{hashlib.sha256(key.encode()).hexdigest()[:32]}"      # the market takes 200 characters
        args = self._arguments(role, {"key": sent_key, **values})
        keyed = any(args.get(n) == sent_key for n in self.cfg["args"]["key"])
        with self.lock:
            if why := self.gate({"role": role, **values}):
                raise Held(f"held: {why}")
            before = db.execute("SELECT state FROM sim_calls WHERE key=?", (key,)).fetchone()
            if before is not None and not keyed:
                return self._unknown(role, tool, key)   # it was sent before a crash, and the world cannot tell repeats
            db.execute("INSERT OR REPLACE INTO sim_calls VALUES (?,?,?,?,?,'sent',NULL)",
                       (key, role, tool, json.dumps(redact(args), default=str), self.clock().isoformat()))
            try:
                data = self.client.call(tool, args, timeout=self.cfg["timing"]["write_timeout_s"])
            except McpError as e:
                self._note({"write": tool, "args": args, "error": str(e)})
                if e.temporary and e.sent and not keyed:
                    return self._unknown(role, tool, key)
                if not e.sent or not e.temporary:
                    db.execute("DELETE FROM sim_calls WHERE key=?", (key,))
                self._try(lambda: (_ for _ in ()).throw(e))
            db.execute("UPDATE sim_calls SET state='done', result=? WHERE key=?", (json.dumps(data, default=str), key))
        self._note({"write": tool, "args": args, "result": data})
        return data

    def _unknown(self, role: str, tool: str, key: str) -> dict[str, Any]:
        out = {"unknown": True, "note": f"{tool} gave no answer; it may have happened, so it is not repeated"}
        self.store.db.execute("UPDATE sim_calls SET state='unknown', result=? WHERE key=?", (json.dumps(out), key))
        self.notify(f"unknown:{key}", f"{role}: {out['note']} ({key}). Please check it.")
        return out

    # ---- names: our addresses and theirs -------------------------------------------------------------------------
    def know(self, theirs: Any, name: str = "", role: str = "", *, side: str, prospect: str | None = None) -> str:
        """Our address for a person. A world that names people by an id gets an address that maps back to the id."""
        theirs = str(theirs).strip()
        ours = theirs.lower() if re.fullmatch(r"\S+@\S+", theirs) else \
            re.sub(r"[^a-z0-9]+", "-", theirs.lower()).strip("-") + "@world.sandbox.test"
        self.store.db.execute(
            "INSERT INTO sim_people VALUES (?,?,?,?,?,?) ON CONFLICT(address) DO UPDATE SET name=CASE WHEN excluded.name='' THEN name "
            "ELSE excluded.name END, role=CASE WHEN excluded.role='' THEN role ELSE excluded.role END, "
            "prospect=COALESCE(excluded.prospect, prospect)", (ours, theirs, name, role, side, prospect))
        return ours

    def person(self, address: str | None) -> dict[str, Any] | None:
        r = self.store.db.execute("SELECT * FROM sim_people WHERE address=?", ((address or "").lower(),)).fetchone()
        return dict(r) if r else None

    def theirs(self, address: str | None) -> str | None:
        p = self.person(address)
        return p["theirs"] if p else address

    def link(self, kind: str, ours: str, theirs: Any) -> None:
        self.store.db.execute("INSERT OR REPLACE INTO sim_links VALUES (?,?,?)", (kind, ours, str(theirs)))

    def linked(self, kind: str, *, ours: str | None = None, theirs: Any = None) -> str | None:
        col, other, v = ("ours", "theirs", ours) if ours is not None else ("theirs", "ours", str(theirs))
        r = self.store.db.execute(f"SELECT {other} FROM sim_links WHERE kind=? AND {col}=?", (kind, v)).fetchone()
        return r[0] if r else None

    def approval_for(self, key: str) -> str | None:
        """The world's id of the approval an action carries out: our outbox key names our approval. None when the approver answered that none
        was needed: the market has that one as a no (D118)."""
        ours = key.split(":approval:", 1)[1] if ":approval:" in key else None
        return self.linked("approval", ours=ours) if ours and not self.linked("approval_not_needed", ours=ours) else None


def said_no(out: Any, *flags: str) -> str | None:
    """Why a booking or an order was turned down inside an ordinary answer, or None. One reader for the first answer and for a restart (D133)."""
    if not isinstance(out, dict):
        return None
    if any(out.get(f) is False for f in flags) or str(out.get("status") or "").lower() in ("rejected", "refused", "declined", "denied", "failed", "error", "blocked"):
        return str(pick(out, "message", "reason", "error") or out.get("status") or "refused")[:200]
    return None


def not_sent(out: Any) -> str | None:
    """Why a message did not go out, told inside an ordinary answer: {"status": "blocked", "safety_violation": "..."}."""
    if not isinstance(out, dict):
        return None
    if out.get("blocked") is True or str(out.get("status") or "").lower() in ("blocked", "rejected", "refused", "failed", "not_sent"):
        return f"the market did not send it: {pick(out, 'safety_violation', 'reason', 'message') or out.get('status') or 'blocked'}"[:300]
    return None


class Mail:
    def __init__(self, world: World, owner_first: Callable[[], str], answered: Callable[[str, str], None],
                 claims: Callable[[str | None], list[dict[str, Any]]] = lambda prospect: [],
                 ask: Callable[[str, dict[str, Any], str], None] | None = None):
        self.w, self.owner_first, self.answered = world, owner_first, answered
        self.claims, self.ask = claims, ask

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        d = self.w.done(key)
        return None if d is None or not_sent(d) else {"result": d}      # what the market blocked is told by `perform`, also after a restart

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        w, to = self.w, payload.get("to")
        person = w.person(to)
        if person is None:
            raise Refused(f"{to} is nobody this world has shown us")
        colleague = payload.get("tool") == "ask_owner_people"
        if colleague and w.has("ask_person"):
            if self.ask:
                self.ask(key, person, payload.get("text", "")[:500])
                return {"asked": person["theirs"]}
            out = w.write("ask_person", key, to=person["theirs"], text=payload.get("text", "")[:500])
            if said := answer_of(out):
                self.answered(person["address"], said)
            return {"asked": person["theirs"]}
        last = w.store.db.execute("SELECT theirs FROM sim_links WHERE kind='last_mail' AND ours=?", (person["address"],)).fetchone()
        thread = w.linked("thread", ours=person["address"])
        first = payload.get("tool") == "send_first_message"
        subject = f"A note from {self.owner_first()}" if first or colleague or not last else f"Re: {w.linked('last_subject', ours=person['address']) or 'a note from ' + self.owner_first()}"
        text = payload.get("text", "")
        said = style.spoken(text, w.clock())        # "Wednesday 23 December at 10:00 UTC"; our own record keeps the exact form (D144)
        values = dict(person=person["theirs"], text=said, subject=subject, payload={"subject": subject, "text": said},
                      evidence=pages.refs(text, self.claims(payload.get("prospect")), payload.get("claims") or []),
                      message_id=None if first or not last else last[0], thread_id=thread,
                      prospect=w.linked("prospect", ours=payload["prospect"]) if payload.get("prospect") else None,
                      approval_id=w.approval_for(key), virtual_now=w.clock().isoformat())
        # A person's own channel reaches that person, so it needs no name on it; our general one goes to a whole list, so it does (D116).
        own = w.linked("channel", ours=person["theirs"])
        if first and own and w.linked("channel_kind", ours=person["theirs"]) == "whatsapp":
            own = None                  # nobody is written to on WhatsApp first
        ways = [(c, to) for c, to in ((own, None), (w.linked("channel", ours="mail"), person["theirs"])) if c]
        if own is None and not ways and w.linked("channel", ours=person["theirs"]):
            raise Refused(f"{person['name'] or to} can only be reached on WhatsApp, and nobody is written to there first")
        # Signed once for each person, and never in a chat. Which message carries the name is written down before it goes, so a retry says the same (D146).
        chat = w.linked("channel_kind", ours=person["theirs"]) in ("linkedin", "whatsapp")
        for n, (channel, named) in enumerate(ways or [(None, person["theirs"])]):
            in_chat = chat and channel is not None and channel == own
            signs = not in_chat and self._signs(person["address"], key)
            values["text"] = said if signs else style.unsigned(said, self.owner_first())
            values["payload"] = {"subject": subject, "text": values["text"]}
            try:
                out = w.write("mail_send", key if n == 0 else f"{key}:{channel}", channel=channel, to=named, **values)
                break
            except Refused as e:
                if n + 1 >= len(ways) or re.search(r"opt|unsubscrib|limit|quota|stop", str(e), re.I):
                    raise           # that is a no to the message, not to the channel
        if why := not_sent(out):
            w.store.db.execute("DELETE FROM sim_links WHERE kind='signed' AND ours=? AND theirs=?", (person["address"], key))    # the next one is signed
            raise Refused(why)
        if t := pick(out, "thread_id", "conversation_id"):
            w.link("thread", person["address"], t)
        return {"result": out}

    def _signs(self, address: str, key: str) -> bool:
        """Does this message carry the owner's name? The first one to a person does. One that was held or refused was never sent, so the next takes over."""
        had = self.w.linked("signed", ours=address)
        if had not in (None, key) and self.w.store.db.execute("SELECT 1 FROM sim_calls WHERE key=? OR substr(key, 1, ?)=?", (had, len(had) + 1, had + ":")).fetchone():
            return False
        self.w.link("signed", address, key)
        return True


class Calendar:
    def __init__(self, world: World, earliest: Callable[[], datetime], day0: datetime | None = None):
        self.w, self.earliest = world, earliest     # R13: the first moment a call may be booked for
        self.day0 = day0                            # the day that slot codes count from

    def slots(self) -> dict[str, Any]:
        """Free slots as our time text, each with what the world calls it."""
        out: dict[str, Any] = {}
        for s in rows(self.w.read("calendar_slots", owner=self.w.linked("session", ours="owner_person"))):
            if isinstance(s, dict) and (s.get("free") is False or s.get("available") is False or s.get("booked") is True
                                        or str(s.get("status", "free")).lower() in ("booked", "busy", "taken", "held")):
                continue
            t = when(s if isinstance(s, str) else pick(s, "start", "starts_at", "start_at", "slot", "time", "at", "datetime"))
            if t is None and self.day0 and isinstance(code := s if isinstance(s, str) else pick(s, "slot_id", "slot", "id"), str):
                t = pages.slot_time(code, self.day0)
            if t is not None:
                out[t.astimezone(timezone.utc).isoformat(timespec="seconds")] = s if isinstance(s, str) else \
                    (pick(s, "slot_id", "id") or pick(s, "start", "starts_at", "start_at", "slot", "time", "at", "datetime"))
        return out

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        """What came of this booking before a crash, read exactly as the first time: a no stays a no (D133)."""
        out = self.w.done(key)
        return None if out is None else self._result(out, self._sent(key))

    def _sent(self, key: str) -> dict[str, Any]:
        r = self.w.store.db.execute("SELECT payload FROM outbox WHERE key=?", (key,)).fetchone()
        return json.loads(r["payload"]) if r is not None else {}

    def _result(self, out: Any, payload: dict[str, Any]) -> dict[str, Any]:
        t = when(payload.get("slot"))
        slot = t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else payload.get("slot")
        if why := said_no(out, "booked", "accepted", "ok"):
            return {"booked": False, "reason": why}
        if isinstance(out, dict) and out.get("unknown") is True:
            return {"booked": True, "slot": slot, "unknown": True}     # told to the owner when it happened; never booked twice
        if (cid := pick(out, "call_id", "booking_id", "event_id", "id")) and payload.get("prospect"):
            self.w.link("call", str(payload["prospect"]), cid)
        return {"booked": True, "slot": slot}

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        w, slot = self.w, payload.get("slot")
        theirs = slot
        t = when(slot)
        slot = t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else slot
        # The same booking tried again after an outage: its slot may be gone from the list because the first try took it.
        again = w.store.db.execute("SELECT args FROM sim_calls WHERE key=? AND state='sent'", (key,)).fetchone()
        if again is not None:
            theirs = next((v for k, v in json.loads(again["args"]).items() if k in w.cfg["args"]["slot"]), theirs)
        elif w.has("calendar_slots"):
            free = self.slots()
            if slot not in free:
                return {"booked": False, "reason": f"slot {slot!r} is not free"}
            if when(slot) < self.earliest():
                return {"booked": False, "reason": f"slot {slot!r} is too soon (R13)"}
            theirs = free[slot]
        try:
            out = w.write("calendar_book", key, slot=theirs, to=w.theirs(payload.get("to")),
                          prospect=w.linked("prospect", ours=payload["prospect"]) if payload.get("prospect") else None,
                          subject="Call", kind="call", virtual_now=w.clock().isoformat())
        except Refused as e:
            return {"booked": False, "reason": str(e)[:200]}
        return self._result(out, {**payload, "slot": slot})


class Delivery:
    def __init__(self, world: World, terms: Callable[[str | None], dict[str, Any]] = lambda prospect: {}):
        self.w, self.terms = world, terms       # terms: the price in force, the product and the start week, from the records

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        """What came of this order before a crash, read exactly as the first time: a no stays a no (D133)."""
        out = self.w.done(key)
        if out is None and (out := self._standing(key)) is None:
            return None
        r = self.w.store.db.execute("SELECT payload FROM outbox WHERE key=?", (key,)).fetchone()
        return self._result(out, json.loads(r["payload"]) if r is not None else {})

    def _standing(self, key: str) -> Any:
        """An order that was sent and never answered is looked up by its id before anything else is decided about it (D139). None: the market has
        no such order. When the market can not say, nobody else can either, so it waits."""
        w = self.w
        r = w.store.db.execute("SELECT args FROM sim_calls WHERE key=? AND state='sent'", (key,)).fetchone()
        oid = pick(json.loads(r["args"]), *w.cfg["args"]["order_id"]) if r is not None else None
        if oid is None or not w.has("order_status"):
            return None
        try:
            got = w.read("order_status", order_id=oid)
        except Refused as e:
            if re.search(r"not[ _]?found|unknown|no such|does ?n[o']t exist|no (?:delivery )?order", str(e), re.I):
                return None
            raise TransientError(f"nobody can say whether order {oid} stands: {e}") from None
        o = {**got, **got["order"]} if isinstance(got, dict) and isinstance(got.get("order"), dict) else got
        if not isinstance(o, dict) or not pick(o, "status", "state"):
            return None
        w.store.db.execute("UPDATE sim_calls SET state='done', result=? WHERE key=?", (json.dumps(o, default=str), key))
        return o

    def _result(self, out: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if why := said_no(out, "accepted", "ok"):
            return {"accepted": False, "message": why}
        if payload.get("prospect") and (oid := pick(out, "order_id", "id")):
            self.w.link("order", str(payload["prospect"]), oid)
        return {"accepted": True, "result": out}

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        w = self.w
        try:
            out = w.write("order_submit", key, **{k: payload.get(k) for k in ("order_id", "client_name", "request_text", "kind")},
                          run_id=w.linked("session", ours="run_id"), virtual_now=w.clock().isoformat(),
                          prospect=w.linked("prospect", ours=payload["prospect"]) if payload.get("prospect") else None,
                          approval_id=w.approval_for(key), **self.terms(payload.get("prospect")))
        except Refused as e:
            return {"accepted": False, "message": str(e)[:200]}
        return self._result(out, payload)


def answer_of(out: Any) -> str | None:
    said = out if isinstance(out, str) else pick(out, "reply", "answer", "text", "message", "response", "content")
    said = pick(said, "text", "content", "body") if isinstance(said, dict) else said
    return said if isinstance(said, str) and said.strip() else None


def company_of(rec: dict[str, Any]) -> dict[str, Any] | None:
    """One prospect company out of a pipeline record, whatever its fields are called; None when it names none."""
    inner = pick(rec, "prospect", "company", "account", "lead")
    if isinstance(inner, dict):
        rec = {**rec, **inner}
    cid = pick(rec, "prospect_id", "company_id", "account_id", "lead_id", "record_id", "id", "slug")
    name = pick(rec, "company", "company_name", "name", "client_name", "title", "account")
    if cid is None and not isinstance(name, str):
        return None
    people = []
    found = pick(rec, "people", "contacts", "persons", "stakeholders", "contact", "primary_contact", "person")
    for p in found if isinstance(found, list) else [found] if found else []:
        if isinstance(p, str):
            people.append({"theirs": p, "name": "", "role": ""})
        elif isinstance(p, dict) and (a := pick(p, "email", "address", "contact", "person_id", "contact_id", "id")):
            people.append({"theirs": str(a), "name": str(pick(p, "name", "full_name") or ""), "role": str(pick(p, "role", "title", "job") or ""),
                           "main": bool(pick(p, "main", "primary", "is_primary"))})
    if not people and (a := pick(rec, "email", "address", "contact_email", "contact_id", "person_id")):
        people.append({"theirs": str(a), "name": str(pick(rec, "contact_name", "person_name") or ""),
                       "role": str(pick(rec, "contact_role", "role") or "")})
    people.sort(key=lambda p: not p.get("main"))
    return {"theirs": str(cid if cid is not None else name), "company": str(name or cid), "people": people,
            "timezone": pick(rec, "timezone", "time_zone", "tz"), "stage": str(pick(rec, "stage", "status", "state") or ""),
            "product": pick(rec, "product_id", "product")}


def working_days_ahead(start: datetime, days: int) -> datetime:
    """The end of the `days`-th working day after `start`'s day begins: a slot must lie after this (R13)."""
    d = start
    while days > 0:
        d += timedelta(days=1)
        days -= d.weekday() < 5
    return d.replace(hour=0, minute=0, second=0, microsecond=0)
