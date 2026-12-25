"""Real models through OpenRouter, behind the same Model interface as the stand-in (D77).

    model = OpenRouter()        # reads registries/models.yaml and the key from the environment or .env

What it guards, in code:
  - Free models only: an id without ':free' is refused at start, the request itself caps the price at 0, and an
    answer that reports a cost stops every later call. The paid key is never read here.
  - Limits: requests per minute are counted in one small file shared by every process on this machine, requests per run
    in this object. For the day the provider's own number decides, and a reserve is kept (D87). When it cannot be read,
    our own count of the day and its lower cap decide.
  - Failures: a busy, slow or broken model rests for a while and the next one is tried, until the deadline. When none
    answers it raises ModelUnavailable, and the executor keeps the event for later.
  - Repeats: an identical request in a repeated test is answered from a file (`cache`), so it uses no quota.

The free-only guard, fallback order and shared request window follow our own Week 2 client
(harness/models/llm.py in the Week 2 repository), rewritten for this interface.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

from . import tools as toolbox
from .model import ModelLimit, ModelReply, ModelUnavailable, StoodAside, ToolCall

ROOT = Path(__file__).resolve().parent.parent
WHY = {"type": "string", "description": "One short sentence: why this action, now."}


def read_key(name: str, env_file: Path = ROOT / ".env") -> str:
    if os.environ.get(name):
        return os.environ[name]
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == name and v.strip():
                return v.strip().strip("\"'")
    raise SystemExit(f"{name} is not set (environment or .env)")


class Failed(Exception):
    """One attempt failed; `rest` is how long that model should rest (seconds)."""

    def __init__(self, why: str, rest: float):
        super().__init__(why)
        self.rest = rest


def post(url: str, key: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    """One request with a limit on the whole answer, not just on each read. Never puts the key in an error."""
    req = urllib.request.Request(url, json.dumps(body).encode(),
                                 {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    end = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = b""
            while chunk := r.read1(65536):
                data += chunk
                if time.monotonic() > end:
                    raise Failed(f"no full answer in {timeout:.0f} s", 120)
        return json.loads(data)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ModelLimit("the provider refused the key (401)") from None
        if e.code == 402:
            raise ModelLimit("the provider asks for payment (402)") from None
        wait = e.headers.get("Retry-After") or ""
        raise Failed(f"HTTP {e.code}", min(float(wait), 300) if wait.replace(".", "", 1).isdigit() else 45) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:  # also cut off mid-answer (D80)
        raise Failed(f"{type(e).__name__}", 60) from None
    except ValueError:
        raise Failed("the answer was not JSON", 60) from None


def read_quota(base_url: str, key: str) -> int | None:
    """How many free requests the provider says are left today; None when it does not say. Not a model call."""
    req = urllib.request.Request(base_url + "/key", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            left = json.loads(r.read())["data"]["free_model_daily_requests"]["remaining"]
        return left if isinstance(left, int) and not isinstance(left, bool) else None
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return None


class Counter:
    """Requests sent, shared by every process on this machine: a one-minute window and a count per UTC day."""

    def __init__(self, path: Path, per_minute: int, per_day: int):
        self.path, self.per_minute, self.per_day = path, per_minute, per_day
        path.parent.mkdir(parents=True, exist_ok=True)

    def take(self, now: float, own_day_cap: bool = True) -> float:
        """0: a request may go out now (and is counted). Otherwise how many seconds to wait. The day is always counted;
        our own cap on it is applied only when the provider's number is not known."""
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS sent (ts REAL)")
            con.execute("CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, n INTEGER)")
            con.execute("BEGIN IMMEDIATE")
            day = time.strftime("%Y-%m-%d", time.gmtime(now))
            n = (con.execute("SELECT n FROM days WHERE day=?", (day,)).fetchone() or (0,))[0]
            con.execute("DELETE FROM sent WHERE ts < ?", (now - 60,))
            window = [r[0] for r in con.execute("SELECT ts FROM sent ORDER BY ts")]
            full = own_day_cap and n >= self.per_day
            if not full and len(window) < self.per_minute:
                con.execute("INSERT INTO sent VALUES (?)", (now,))
                con.execute("INSERT INTO days VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET n = n + 1", (day,))
            con.execute("COMMIT")
            if full:
                raise ModelLimit(f"today's cap of {self.per_day} requests is used")
            return 0.0 if len(window) < self.per_minute else max(0.1, window[0] + 60 - now)
        finally:
            con.close()


class OpenRouter:
    def __init__(self, *, config: Path = ROOT / "registries" / "models.yaml", key: str | None = None,
                 state_dir: Path = ROOT / "var", cache: bool = False, trial: str = "", stop_at_limit: bool = False,
                 graded: bool = False,
                 send: Callable[..., dict[str, Any]] = post, quota: Callable[[], int | None] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = yaml.safe_load(Path(config).read_text())
        paid = [m for ms in self.cfg["profiles"].values() for m in ms if not m.endswith(":free")]
        if paid or self.cfg.get("free_only") is not True:
            raise SystemExit(f"only free models may be called (D77); refused: {paid or 'free_only is not true'}")
        self.key = key or read_key(self.cfg["key_env"])
        registries = Path(config).parent
        self.tools = toolbox.load(registries / "schemas" / "tools.json")
        self.limits = {**self.cfg["limits"], **(self.cfg["graded_run"] if graded else {})}   # D94
        self.counter = Counter(Path(state_dir) / "model-requests.sqlite", self.limits["requests_per_minute"],
                               self.limits["requests_per_day"])
        self.cache = Path(state_dir) / "model-cache" if cache else None
        self.trial = trial          # part of the cache key: two trials of one test never share an answer
        self.stop_at_limit = stop_at_limit  # a test run ends when a cap is reached, rather than hand every team over
        self.send, self.clock, self.sleep = send, clock, sleep
        self.give_way: Callable[[], bool] | None = None    # set by the executor for one step: True once something more urgent waits (D126)
        self.quota = quota or (lambda: read_quota(self.cfg["base_url"], self.key))
        self.left: int | None = None        # what the provider said was left today, less our tries since then
        self.asked_at: float | None = None
        self.said_at: float | None = None   # when the provider last told us its number
        self.resting: dict[str, float] = {}
        self.misses: dict[str, int] = {}  # failures in a row, per model
        self.recent: dict[str, list[bool]] = {}   # the last tries of each model, newest last
        self.sent = 0
        self.stopped: str | None = None
        self.log: list[dict[str, Any]] = []   # every attempt: model, seconds, result
        self.name = "openrouter"

    # ---- the request ---------------------------------------------------------------------------------------------
    def _tool(self, name: str) -> dict[str, Any]:
        p = copy.deepcopy(self.tools[name]["parameters"])
        p["properties"] = {"why": WHY, **p.get("properties", {})}
        p["required"] = ["why", *p.get("required", [])]
        return {"type": "function", "function": {"name": name, "description": self.tools[name]["description"], "parameters": p}}

    def request(self, system: str, prompt: str, tools: list[str], max_output_tokens: int) -> dict[str, Any]:
        """The parts that never change for an agent (tools, system text) come first, so a provider that caches the
        start of a prompt can reuse them; what is new this step comes last."""
        return {"tools": [self._tool(t) for t in sorted(tools)],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "max_tokens": max_output_tokens + self.cfg["thinking_tokens"], "temperature": 0.2,
                "reasoning": {"effort": "low"}, "usage": {"include": True},
                "provider": {"max_price": {"prompt": 0, "completion": 0}}}

    # ---- the answer ----------------------------------------------------------------------------------------------
    def _read(self, raw: dict[str, Any], model: str) -> ModelReply:
        calls, whys = [], []
        try:
            choice = raw["choices"][0]
            msg = choice["message"]
            for c in msg.get("tool_calls") or []:
                f = c.get("function") or {}
                args: Any = f.get("arguments") or "{}"
                try:
                    args = json.loads(args) if isinstance(args, str) else args
                except ValueError:
                    pass  # left as text: the executor's schema check refuses it and says why
                if isinstance(args, dict) and "why" in args:
                    whys.append(f"{f.get('name')}: {args.pop('why')}")
                calls.append(ToolCall(str(f.get("name")), args))
            text = (msg.get("content") or "").strip()
            finish = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise Failed("no readable answer in the body", 60) from None
        if not calls and (finish == "length" or not text):
            raise Failed("empty or cut-off answer", 5)
        u = raw.get("usage") or {}
        cost = u.get("cost")
        known = isinstance(cost, (int, float)) and isinstance(u.get("prompt_tokens"), int)
        if known and cost > 0:
            self.stopped = f"{model} reported a cost of {cost} USD on a free-only connection"
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return ModelReply(calls, "; ".join(whys) or text[:500] or "no reason given", raw.get("model") or model,
                          u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0, float(cost) if known else None,
                          {"provider_cached_tokens": cached})

    # ---- the call ------------------------------------------------------------------------------------------------
    def _wait(self, seconds: float, end: float, tried: list[str]) -> None:
        if self.clock() + seconds > end:
            raise ModelUnavailable("no model answered in time: " + ("; ".join(tried) or "waiting for a free slot"))
        while self.give_way and seconds > 1:
            self._look_up()
            self.sleep(1)
            seconds -= 1
        self.sleep(seconds)

    def _look_up(self) -> None:
        if self.give_way and self.give_way():
            raise StoodAside("something more urgent came")

    def _send(self, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        """One request. While a step may be asked to give way, it runs in a thread of its own, so that we need not sit out a slow answer: the
        late answer is thrown away. It was counted when it was sent."""
        args = (self.cfg["base_url"] + "/chat/completions", self.key, body, timeout)
        if self.give_way is None:
            return self.send(*args)
        self._look_up()
        got: dict[str, Any] = {}

        def ask() -> None:
            try:
                got["answer"] = self.send(*args)
            except BaseException as e:  # noqa: BLE001  told to the step that asked, below
                got["error"] = e

        t = threading.Thread(target=ask, daemon=True)
        t.start()
        while t.is_alive():
            t.join(0.2)
            if t.is_alive():
                self._look_up()
        if "error" in got:
            raise got["error"]
        return got["answer"]

    def _day_allows(self) -> bool:
        """True when the provider's number is known and leaves room. Read again once a minute; every try in between is
        taken off, busy or not, so the number we act on is never higher than the real one for this process."""
        now = self.clock()
        if self.asked_at is None or now - self.asked_at >= 60:
            said = self.quota()
            # One failed read is no news: the last number, less our tries since, stands for ten minutes (D95). Before, a
            # single failed read made our own lower cap count, and that ended a month half way.
            if said is not None:
                self.left, self.said_at = said, now
            elif self.said_at is None or now - self.said_at > 600:
                self.left = None
            self.asked_at = now
        if self.left is None:
            return False
        if self.left <= self.limits["keep_for_later"]:
            raise ModelLimit(f"the provider has {self.left} free requests left today and {self.limits['keep_for_later']} are kept")
        return True

    def _tried(self, model: str, ok: bool) -> None:
        self.recent[model] = [*self.recent.get(model, []), ok][-8:]

    def _unreliable(self, model: str) -> bool:
        """More than half of its last tries failed: asked only after the others, since every failed try costs time and counts in our own cap (D86)."""
        last = self.recent.get(model, [])
        return len(last) >= 3 and sum(last) * 2 < len(last)

    def complete(self, **kw: Any) -> ModelReply:
        try:
            return self._complete(**kw)
        except ModelLimit as exc:
            if self.stop_at_limit:
                raise SystemExit(f"stopped: {exc}") from None
            raise

    def _complete(self, *, agent: str, system: str, prompt: str, tools: list[str], max_output_tokens: int,
                  profile: str = "mid") -> ModelReply:
        chain = self.cfg["profiles"].get(profile)
        if not chain:
            raise ModelLimit(f"no models are configured for profile '{profile}'")
        body = self.request(system, prompt, tools, max_output_tokens)
        saved = self._cache_path(chain, body)
        if saved and saved.exists():
            d = json.loads(saved.read_text())
            return ModelReply(**{**d, "calls": [ToolCall(**c) for c in d["calls"]], "cost_usd": 0.0,
                                 "meta": {**d["meta"], "from_test_cache": True}})
        start, tried = self.clock(), []
        end = start + self.limits["deadline_s"]
        while len(tried) < self.limits["attempts_per_call"]:
            if self.stopped:
                raise ModelLimit(self.stopped)
            self._look_up()
            model = next((m for m in sorted(chain, key=self._unreliable) if self.resting.get(m, 0) <= self.clock()), None)
            if model is None:  # all are resting: wait for the first to be ready again
                self._wait(min(self.resting[m] for m in chain) - self.clock() + 0.1, end, tried)
                continue
            if self.sent >= self.limits["requests_per_run"]:
                raise ModelLimit(f"this run's cap of {self.limits['requests_per_run']} requests is used")
            while (wait := self.counter.take(self.clock(), own_day_cap=not self._day_allows())) > 0:
                self._wait(wait, end, tried)
            self.sent += 1
            if self.left is not None:
                self.left -= 1
            t0 = self.clock()
            try:
                left = max(5.0, end - t0)
                reply = self._read(self._send({"model": model, **body}, min(self.limits["timeout_s"], left)), model)
            except StoodAside:
                self.log.append({"model": model, "agent": agent, "s": round(self.clock() - t0, 1), "result": "stood aside"})
                raise
            except Failed as f:
                # Each failure in a row doubles the rest, so a busy model stops eating the day's requests (D81). The cap
                # stays under the deadline: a step still waits for a model before it gives up.
                self._tried(model, False)
                self.misses[model] = self.misses.get(model, 0) + 1
                self.resting[model] = self.clock() + max(f.rest, min(f.rest * 2 ** (self.misses[model] - 1), 120))
                tried.append(f"{model}: {f}")
                self.log.append({"model": model, "agent": agent, "s": round(self.clock() - t0, 1), "result": str(f)})
                continue
            took = round(self.clock() - t0, 1)
            self.log.append({"model": model, "agent": agent, "s": took, "result": "ok"})
            self.misses.pop(model, None)
            self._tried(model, True)
            reply.meta.update({"seconds": took, "attempts": len(tried) + 1, "failed": tried})
            if saved and reply.cost_usd is not None:
                saved.parent.mkdir(parents=True, exist_ok=True)
                tmp = saved.with_suffix(f".{os.getpid()}.{id(reply)}")
                tmp.write_text(json.dumps({**reply.__dict__, "calls": [c.__dict__ for c in reply.calls]}))
                tmp.replace(saved)
            return reply
        raise ModelUnavailable("no model answered: " + "; ".join(tried))

    def _cache_path(self, chain: list[str], body: dict[str, Any]) -> Path | None:
        if self.cache is None:
            return None
        return self.cache / (hashlib.sha256(json.dumps([self.trial, chain, body], sort_keys=True).encode()).hexdigest()[:32] + ".json")
