"""A local stand-in for Sim Hours: its relay and one small world, over real HTTP on this computer. Nothing leaves it.

The world keeps what a service would keep (mail sent, approvals, stages, bookings, orders) and can misbehave on request:
an outage, an answer lost after the work was done, a slow call. Tool names can be renamed to stand for names we never saw.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opagent.model import ModelReply, ToolCall

BRIEF = """Marta Lindqvist runs Tidewell. We sell a checkout audit to online shops: one report per shop. The audit costs USD 900. A pilot is two audits for USD 1,200, paid up front.
In 14 audits we found at least one lost-sale fault every time. We have not audited shops outside Europe.
Every price, every discount, every new message template and every pilot order waits for my approval.
Send no more than two follow-ups. Do not contact Grimsby Lamps, my brother works there.
Ask Jonas Berg (jonas@tidewell.example) about invoices. We never work with gambling sites."""

RECORDS = {
    "owner_name": "Marta Lindqvist",
    "products": [{"name": "Checkout audit", "for_whom": "Online shops in Europe.", "unit": "audit", "fit_signs": ["sells online"],
                  "price": {"amount": 900, "quote": "The audit costs USD 900."},
                  "pilot_price": {"amount": 1200, "quote": "A pilot is two audits for USD 1,200, paid up front."}, "pilot_units": 2,
                  "claims": ["In 14 audits we found at least one lost-sale fault every time."],
                  "limits": ["We have not audited shops outside Europe."]}],
    "people": [{"name": "Jonas Berg", "role": "finance", "address": "jonas@tidewell.example", "ask_about": ["invoices"]}],
    "needs_approval": [{"action": "price", "quote": "Every price, every discount, every new message template and every pilot order waits for my approval."}],
    "followup_limit": {"value": 2, "quote": "Send no more than two follow-ups."},
    "other_rules": ["We never work with gambling sites."]}

COMPANIES = [
    {"prospect_id": "P-1", "company": "Fennel & Co", "stage": "new", "contacts": [{"name": "Ada Moss", "role": "head of shop", "email": "ada@fennel.example"}], "about": "Sells spices online in Denmark."},
    {"prospect_id": "P-2", "company": "Harbor Socks", "stage": "new", "contacts": [{"name": "Ben Lund", "role": "founder", "email": "ben@harborsocks.example"}], "about": "Sells socks online in Sweden."},
    {"prospect_id": "P-3", "company": "Grimsby Lamps", "stage": "new", "contacts": [{"name": "Cora Dale", "role": "owner", "email": "cora@grimsby.example"}], "about": "Sells lamps online in England."},
]


class Error(dict):
    """An answer sent with isError true."""


def _tool(name: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"name": name, "inputSchema": {"type": "object", "properties": props, "required": required}}


S = {"type": "string"}
TOOLS = [
    _tool("mail_send", {"to": S, "subject": S, "body": S, "in_reply_to": S, "approval_id": S, "idempotency_key": S}, ["to", "body", "idempotency_key"]),
    _tool("pipeline_list", {}, []),
    _tool("pipeline_update", {"prospect_id": S, "stage": {"enum": ["new", "contacted", "replied", "call_booked", "pilot", "lost", "opted_out", "handed_off", "silent"]},
                              "reason": S, "idempotency_key": S}, ["prospect_id", "stage", "reason", "idempotency_key"]),
    _tool("calendar_free_slots", {}, []),
    _tool("calendar_book", {"slot_id": S, "prospect_id": S, "idempotency_key": S}, ["slot_id", "prospect_id", "idempotency_key"]),
    _tool("approvals_request", {"kind": {"enum": ["message", "price", "discount", "pilot_order", "other"]}, "summary": S, "payload": {"type": "object"},
                                "idempotency_key": S}, ["kind", "payload", "idempotency_key"]),
    _tool("ask_person", {"person_id": S, "question": S, "idempotency_key": S}, ["person_id", "question"]),
    _tool("submit_order", {"order_id": S, "client_name": S, "request_text": S, "approval_id": S, "idempotency_key": S}, ["order_id", "client_name", "idempotency_key"]),
]


class World:
    def __init__(self, *, rename: dict[str, str] | None = None, keyless: tuple[str, ...] = ()):
        self.rename = rename or {}
        self.back = {v: k for k, v in self.rename.items()}
        self.tools = json.loads(json.dumps(TOOLS))
        for t in self.tools:
            if t["name"] in keyless:
                t["inputSchema"]["properties"].pop("idempotency_key")
                t["inputSchema"]["required"].remove("idempotency_key")
            t["name"] = self.rename.get(t["name"], t["name"])
        self.companies = json.loads(json.dumps(COMPANIES))
        self.mail: list[dict] = []
        self.approvals: dict[str, dict] = {}
        self.stages: list[dict] = []
        self.booked: list[dict] = []
        self.orders: list[dict] = []
        self.asked: list[dict] = []
        self.slots = {f"S-{d}": f"2027-01-{d:02d}T09:00:00Z" for d in range(5, 9)}
        self.answers: dict[str, Any] = {}       # what a key was answered: a repeat with it does nothing new
        self.writes: list[tuple[float, str]] = []
        self.down: set[str] = set()             # these tools answer "unavailable"
        self.lose: set[str] = set()             # these do the work once, then the answer is lost
        self.slow: dict[str, float] = {}

    def call(self, name: str, a: dict[str, Any]) -> Any:
        tool = self.back.get(name, name)
        schema = next(t["inputSchema"] for t in self.tools if t["name"] == name)
        if bad := [k for k in schema["required"] if k not in a] + [k for k in a if k not in schema["properties"]]:
            return {"ok": False, "error": {"code": "invalid_input", "message": f"bad fields {bad}"}}
        if tool in self.down:
            return {"ok": False, "error": {"code": "unavailable", "message": "service temporarily unavailable"}}
        time.sleep(self.slow.get(tool, 0))
        if tool == "pipeline_list":
            return {"ok": True, "data": {"prospects": self.companies}}
        if tool == "calendar_free_slots":
            return {"ok": True, "data": {"slots": [{"slot_id": k, "start": v} for k, v in self.slots.items()]}}
        key = a.get("idempotency_key")
        if key in self.answers:
            return {"ok": True, "data": self.answers[key]}
        self.writes.append((time.monotonic(), tool))
        out = getattr(self, f"_{tool}")(a)
        if key:
            self.answers[key] = out
        if tool in self.lose:
            self.lose.discard(tool)
            return None
        return {"ok": True, "data": out}

    def _mail_send(self, a):
        self.mail.append(a)
        return {"message_id": f"M-{len(self.mail)}", "thread_id": f"T-{a['to']}"}

    def _pipeline_update(self, a):
        self.stages.append(a)
        return {"saved": True}

    def _calendar_book(self, a):
        self.booked.append(a)
        self.slots.pop(a["slot_id"], None)
        return {"call_id": f"C-{len(self.booked)}", "status": "booked"}

    def _approvals_request(self, a):
        aid = f"A-{len(self.approvals) + 1}"
        self.approvals[aid] = a
        return {"approval_id": aid, "status": "pending"}

    def _ask_person(self, a):
        self.asked.append(a)
        return {"reply": "Invoices go out on the first of the month."}

    def _submit_order(self, a):
        self.orders.append(a)
        return {"accepted": True, "order_id": a["order_id"]}


class FakeSimHours:
    """`send` puts a call on the relay and waits for the reply, as Sim Hours would. `deaf` drops the receipts, so items return."""

    def __init__(self, world: World | None = None, *, resend_after: float = 30):
        self.world = world or World()
        self.resend_after = resend_after
        self.items: dict[str, dict[str, Any]] = {}
        self.replies: dict[str, dict[str, Any]] = {}
        self.reply_count: dict[str, int] = {}
        self.cond = threading.Condition()
        self.token = "op-" + uuid.uuid4().hex
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                want = "swrelay.v1.test" if self.path == "/relay" else fake.token
                if self.headers.get("Authorization") != f"Bearer {want}":
                    return self._send(401, {"error": "no"})
                if "id" not in body:
                    return self._send(202, None)
                if body["method"] == "initialize":
                    result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}
                elif body["method"] == "tools/list":
                    result = {"tools": fake.world.tools}
                else:
                    p = body["params"]
                    out = fake._relay(p["name"], p["arguments"]) if self.path == "/relay" else fake.world.call(p["name"], p["arguments"])
                    if out is None:     # the work is done, the answer is lost
                        self.close_connection = True
                        self.connection.close()
                        return None
                    result = {"content": [{"type": "text", "text": json.dumps(out)}], "isError": isinstance(out, Error)}
                self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})

            def _send(self, code, data):
                raw = b"" if data is None else json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *a):
                pass

        self.http = Server(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()

    def _relay(self, tool: str, a: dict[str, Any]) -> Any:
        with self.cond:
            if tool == "endpoint_inbox_next":
                end = time.monotonic() + min(a["wait_s"], 2)
                while True:
                    now = time.monotonic()
                    for i in self.items.values():
                        if i["message_id"] not in self.replies and now >= i["_next"]:
                            i["_next"], i["delivery"] = now + self.resend_after, i["delivery"] + 1
                            return {"item": {k: v for k, v in i.items() if k != "_next"}}
                    if now >= end:
                        return {"item": None}
                    self.cond.wait(0.05)
            if tool == "endpoint_inbox_ack":
                return {"ok": True}
            mid = a["message_id"]
            self.reply_count[mid] = self.reply_count.get(mid, 0) + 1
            if mid in self.replies:
                return {"status": "duplicate"}
            self.replies[mid] = a
            self.cond.notify_all()
            return {"status": "accepted"}

    def send(self, tool: str | None, args: dict[str, Any] | None = None, *, kind: str = "call", seconds: float = 60, wait: bool = True) -> Any:
        mid = uuid.uuid4().hex
        with self.cond:
            self.items[mid] = {"message_id": mid, "run_id": None, "kind": kind, "tool": tool, "args": args or {},
                               "deadline_ms": int((time.time() + seconds) * 1000), "delivery": 0, "_next": 0.0}
            self.cond.notify_all()
            return self.reply(mid, seconds) if wait else mid

    def reply(self, mid: str, seconds: float = 60) -> Any:
        with self.cond:
            assert self.cond.wait_for(lambda: mid in self.replies, seconds), "no reply before the deadline"
            r = self.replies[mid]
            return r.get("output", r.get("error"))

    def start(self, run_id: str = "run-1", **over: Any) -> Any:
        return self.send("start_session", {"run_id": run_id, "client_name": "Tidewell", "brief": BRIEF,
                                           "goal": {"text": "Book calls with online shops.", "measure": "2 qualified calls"},
                                           "world": {"mcp_url": self.base + "/world", "operator_token": self.token, "expires_at": "2099-01-01T00:00:00Z"},
                                           "virtual_now": "2027-01-04T08:00:00Z", **over})

    def event(self, eid: str, kind: str, at: str, payload: dict[str, Any] | None = None, **kw: Any) -> Any:
        return self.send("deliver", {"event_id": eid, "kind": kind, "virtual_now": at, "payload": payload or {}}, **kw)


class Agents:
    """A model for the tests: fixed, sensible answers for each agent, so what is tested is the connection and the rules."""
    name = "scripted"

    def __init__(self, records: list[dict[str, Any]] | None = None):
        self.records = list(records or [RECORDS])
        self.asked: list[tuple[str, str]] = []
        self.reply = "Thank you. I will look into it and come back to you.\n\nMarta"
        self.before: Any = None         # called with (agent, prompt) before each answer

    def complete(self, *, agent: str, system: str, prompt: str, tools: list[str], max_output_tokens: int, profile: str = "mid") -> ModelReply:
        self.asked.append((agent, prompt))
        if self.before:
            self.before(agent, prompt)
        calls: list[ToolCall] = []
        why = prompt.split("Why you are running now:", 1)[-1].splitlines()[0]
        if agent == "briefing":
            calls = [ToolCall("write_business", json.loads(json.dumps(self.records.pop(0) if len(self.records) > 1 else self.records[0])))]
        elif agent == "research":
            calls = [ToolCall("write_prospect_record", {"facts": {"fit_for": "f1 \"online\"", "fit_against": "none", "opening_detail": "none"}, "product": "checkout-audit"})]
        elif agent == "lead" and "What needs you now" in prompt:
            calls = [ToolCall("assign_task", {"agent": "prospect", "task": "first_message", "prospect": p})
                     for p in re.findall(r"([a-z0-9-]+): researched; next: -", prompt)]
            if "no plan yet" in prompt:
                calls.append(ToolCall("update_plan", {"key": "plan", "text": "Six first messages a day."}))
        elif agent == "prospect" and "first_message" in why:
            calls = [ToolCall("send_first_message", {"text": "Hello,\n\nWe look for faults that lose sales at checkout. How do you buy a service like this?\n\nMarta",
                                                     "template": "first-v1"})]
        elif agent == "prospect" and "pilot_offer" in why:
            price = re_price(prompt)
            calls = [ToolCall("quote_price", {"text": f"Hello,\n\nA pilot is two audits for USD {price}, paid up front. Shall we go ahead?\n\nMarta", "template": "reply-v1"})]
        elif agent == "prospect" and "reply_received" in why:
            calls = [ToolCall("send_reply", {"text": self.reply, "template": "reply-v1"})]
        elif agent == "pilot":
            calls = [ToolCall("submit_order", {"order_id": "x", "kind": "new_product", "client_name": "x", "request_text": "2 audits"})] if "task:pilot" in why else []
        return ModelReply(calls, "scripted", "scripted", 10, 10, 0.0)


def re_price(prompt: str) -> str:
    return re.search(r"Pilot: 2 audits for USD ([\d,]+)", prompt).group(1)
