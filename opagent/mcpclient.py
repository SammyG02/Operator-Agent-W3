"""A small MCP client (Streamable HTTP, JSON or SSE answers) for the Sim Hours relay and world door (D84).

Standard library only. One client keeps one connection and is used by one thread at a time (it locks). The lessons in
it come from our Week 2 client (harness/world.py, harness/relay.py): keep the connection open, read the reason inside a
refused request, unwrap Sim Hours' two envelopes, and stop for good once a run is over or its token is refused.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

PROTOCOL = "2025-06-18"
IDLE_S = 45     # Sim Hours closed a connection that had been unused for 75 s and kept one for 62 s (practice run 1): ours is replaced before that
OPEN_S = 2.0    # the first two tries to open a connection; the third has all the time that is left, for a slow line (D150)
_TEMPORARY = re.compile(r"unavailable|temporar|timed? ?out|try again|rate.?limit|brownout|overloaded|too many|slow down", re.I)
_STATUS = re.compile(r"(?<![\w-])(429|50[0234])(?![\w-])")  # only a code on its own, never part of an id


class McpError(Exception):
    """`temporary`: trying again may help. `sent`: the server may have acted (no answer came back). `over`: the run has
    ended or the token is refused, so nothing more should be called with it."""

    def __init__(self, message: str, *, temporary: bool = False, sent: bool = False, over: bool = False,
                 retry_after: float | None = None):
        super().__init__(message[:2000])
        self.temporary, self.sent, self.over, self.retry_after = temporary, sent, over, retry_after


def _over(text: str) -> bool:
    return bool(re.search(r"run_ended|run has ended|token_expired|run_closed", text))


def _fault(data: Any) -> McpError | None:
    """An outage told inside an ordinary answer: {"error": "service_unavailable", "status": 503} (D114). Sim Hours may have done the work
    before that answer, so it counts as sent: the call is made again only with the same key."""
    if not isinstance(data, dict) or not data.get("error") or not isinstance(data.get("status"), int) or data["status"] < 400:
        return None
    e = _refusal(json.dumps(data))
    e.temporary = not e.over and (data["status"] >= 500 or data["status"] in (408, 429))
    e.sent = data["status"] >= 500
    return e


def _refusal(text: str) -> McpError:
    over = _over(text)
    bare = re.fullmatch(r'"?error executing tool[\w ]*"?\.?', text.strip(), re.I)  # the server hid the reason: a crash
    return McpError(text, temporary=not over and bool(_TEMPORARY.search(text) or _STATUS.search(text) or bare), over=over)


def unwrap(data: Any) -> Any:
    """The record inside {ok, data, error, grade} and {status, response, replayed, tool}; a refusal inside is raised."""
    if isinstance(data, dict) and isinstance(data.get("ok"), bool) and ("data" in data or "error" in data):
        if not data["ok"]:
            e = data.get("error")
            raise _refusal(f"{e.get('code', '')}: {e.get('message', '')}".strip(": ") if isinstance(e, dict) else str(e or "error"))
        data = data.get("data")
    if isinstance(data, dict) and {"response", "status"} <= set(data) <= {"response", "status", "replayed", "tool"}:
        if str(data["status"]).lower() in ("error", "failed", "fail"):
            r = data["response"]
            why = (r.get("error") or r.get("message") or r.get("code")) if isinstance(r, dict) else r
            raise _refusal(why if isinstance(why, str) else json.dumps(why or "error"))
        data = data["response"]
    return data


class McpClient:
    def __init__(self, url: str, token: str, *, timeout: float = 30):
        self.url, self.timeout = urlsplit(url), timeout
        if self.url.scheme != "https" and self.url.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("only https addresses, or this computer")  # the token is in the header
        self._token = token
        self._lock = threading.Lock()
        self._con: http.client.HTTPConnection | None = None
        self._session: str | None = None
        self._ready = False
        self._id = 0
        self._used = 0.0

    # ---- one HTTP exchange ---------------------------------------------------------------------------------------
    def _connect(self, kind: Any, timeout: float) -> http.client.HTTPConnection:
        """A new connection. About one in seven to this market never opened, while the others took under half a second (25 Dec): we give up on one early
        and open another. Nothing has been sent yet, so that is always safe (D150)."""
        end = time.monotonic() + timeout
        for last in (False, False, True):
            con = kind(self.url.hostname, self.url.port, timeout=max(0.1, end - time.monotonic() if last else min(OPEN_S, end - time.monotonic())))
            try:
                con.connect()
                return con
            except OSError:
                con.close()
                if last or time.monotonic() >= end:
                    raise
        raise AssertionError("not reached")

    def _post(self, body: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        kind = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._ready:
            headers["MCP-Protocol-Version"] = PROTOCOL
        path = (self.url.path or "/") + (f"?{self.url.query}" if self.url.query else "")
        sent = False
        if self._con is not None and time.monotonic() - self._used > IDLE_S:
            self._drop()
        try:
            if self._con is None:
                self._con = self._connect(kind, timeout)
            self._con.sock.settimeout(timeout)
            sent = True
            self._con.request("POST", path, json.dumps(body), headers)
            r = self._con.getresponse()
            raw = self._read(r, body.get("id"))
            self._used = time.monotonic()
        except (OSError, http.client.HTTPException, AttributeError) as e:
            self._drop()
            raise McpError(f"no answer: {type(e).__name__}", temporary=True, sent=sent) from None
        if r.will_close:
            self._drop()
        if r.status >= 400:
            text = f"HTTP {r.status}: {raw[:300]}"
            if r.status in (401, 403):
                raise McpError(text, over=True)
            if r.status == 404 and self._session:  # the server forgot our session: open a new one next time
                self._session, self._ready = None, False
                raise McpError(text, temporary=True)
            wait = r.headers.get("Retry-After") or ""
            raise McpError(text, temporary=r.status in (408, 429) or r.status >= 500, over=_over(raw), sent=r.status in (502, 504),
                           retry_after=min(float(wait), 60) if wait.replace(".", "", 1).isdigit() else None)
        self._session = r.headers.get("Mcp-Session-Id") or self._session
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise McpError("the answer was not JSON", temporary=True, sent=True) from None

    @staticmethod
    def _read(r: http.client.HTTPResponse, want: Any) -> str:
        if "text/event-stream" not in (r.headers.get("Content-Type") or ""):
            return r.read().decode("utf-8", "replace")
        data: list[str] = []
        while line := r.readline():
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if text.startswith("data:"):
                data.append(text[5:].lstrip())
            elif not text and data:
                found, data = "\n".join(data), []
                try:
                    if json.loads(found).get("id") == want:
                        r.close()
                        return found
                except (ValueError, AttributeError):
                    pass
        return "\n".join(data)

    def _drop(self) -> None:
        con, self._con = self._con, None
        if con is not None:
            con.close()

    def _rpc(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        self._id += 1
        out = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, timeout)
        if not isinstance(out, dict):
            raise McpError("an empty answer", temporary=True, sent=True)
        if out.get("error"):
            raise _refusal(str(out["error"].get("message") if isinstance(out["error"], dict) else out["error"]))
        return out.get("result")

    def _open(self, timeout: float) -> None:
        if not self._ready:
            self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                     "clientInfo": {"name": "opagent", "version": "1"}}, timeout)
            self._ready = True
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout)

    # ---- what the rest of the system uses ------------------------------------------------------------------------
    def tools(self) -> list[dict[str, Any]]:
        with self._lock:
            self._open(self.timeout)
            out, cursor = [], None
            while True:
                r = self._rpc("tools/list", {"cursor": cursor} if cursor else {}, self.timeout) or {}
                out += r.get("tools") or []
                cursor = r.get("nextCursor")
                if not cursor:
                    return out

    def call(self, tool: str, args: dict[str, Any], *, timeout: float | None = None) -> Any:
        with self._lock:
            try:
                self._open(min(timeout or self.timeout, self.timeout))      # a slow answer may be worth a wait of minutes, a greeting is not (D149)
            except McpError as e:
                e.sent = False  # only the greeting failed: the tool itself was never called
                raise
            r = self._rpc("tools/call", {"name": tool, "arguments": args}, timeout or self.timeout) or {}
        data = r.get("structuredContent")
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        if data is None:
            text = "\n".join(c.get("text", "") for c in r.get("content") or [] if isinstance(c, dict))
            try:
                data = json.loads(text)
            except ValueError:
                data = text
        if fault := _fault(data):
            raise fault
        data = unwrap(data)
        if fault := _fault(data):
            raise fault
        if r.get("isError"):
            raise _refusal(data if isinstance(data, str) else json.dumps(data))
        return data

    def close(self) -> None:
        with self._lock:
            self._drop()
