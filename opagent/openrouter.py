"""Real models through OpenRouter, behind the same Model interface as the stand-in (D77).

    model = OpenRouter()        # reads registries/models.yaml and the keys from the environment or .env

What it guards, in code:
  - Money: the highest possible price of a request is set aside in one shared file before it is sent, and the real price is written there
    afterwards. A request that could pass the cap of the run or of all runs is not sent (D142).
  - Keys: a key that is refused or has no money left is replaced by the next key inside the same request, so nothing is lost, and every
    process sees it. In Week 2 the switch knew one form of the refusal and lived in one process, and 1,709 calls failed.
  - Failures: a busy, slow or broken model rests for a while and is asked again, then the free models are asked, until the deadline. When none
    answers it raises ModelUnavailable, and the executor keeps the event for later.
  - Free models: an id must end in ':free', the request caps the price at 0, and with `free=True` an answer that reports a cost stops every later
    call. Requests per minute are counted in one small file, and the provider's own number decides for the day (D77, D87).
  - Repeats: an identical request in a repeated test is answered from a file (`cache`), so it costs nothing.

The backup order and the shared request window follow our own Week 2 client
(harness/models/llm.py in the Week 2 repository), rewritten for this interface.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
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


def read_keys(names: list[str], env_file: Path = ROOT / ".env") -> list[tuple[str, str]]:
    """Every key that is there, in this order. One is enough to start; none is an error."""
    found: dict[str, str] = {}
    for name in names:
        try:
            found.setdefault(read_key(name, env_file), name)
        except SystemExit:
            continue
    if not found:
        raise SystemExit(f"none of {', '.join(names)} is set (environment or .env)")
    return [(name, key) for key, name in found.items()]


class Failed(Exception):
    """One attempt failed; `rest` is how long that model should rest (seconds), `asked` that the provider named that time itself, and `unpaid` that
    the provider answered with an error, so nothing was charged."""

    def __init__(self, why: str, rest: float, *, asked: bool = False, unpaid: bool = False):
        super().__init__(why)
        self.rest, self.asked, self.unpaid = rest, asked, unpaid


class KeyRefused(Exception):
    """The provider did not take this key for this request. `spent`: it will not take it for the next one either."""

    def __init__(self, code: int, said: str):
        why = {401: "the provider refused the key", 402: "the provider asks for payment"}.get(code, "the provider refused the request with this key")
        super().__init__(f"{why} ({code})")
        self.spent = code in (401, 402) or bool(_NO_MONEY.search(said))


class NoMoney(Exception):
    """One of our own caps does not allow this request."""


_NO_MONEY = re.compile(r"key limit|limit exceeded|spend|credit|insufficient|budget|balance|afford|payment|disabled|expired", re.I)


def key_trouble(code: Any, said: str) -> KeyRefused | None:
    """Whether another key may help: money and key errors come as 401, 402 or 403, and could come as a 429 that speaks of money."""
    if code in (401, 402, 403) or (code == 429 and re.search(r"key limit|credit|insufficient|budget|balance", said, re.I)):
        return KeyRefused(code, said)
    return None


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
        try:
            said = e.read().decode("utf-8", "replace")[:2000]
        except (OSError, http.client.HTTPException, ValueError):
            said = ""
        if refused := key_trouble(e.code, said):
            raise refused from None
        wait = e.headers.get("Retry-After") or ""
        told = wait.replace(".", "", 1).isdigit()
        raise Failed(f"HTTP {e.code}", min(float(wait), 300) if told else 45, asked=told, unpaid=True) from None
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


def money_left(base_url: str, key: str) -> float | None:
    """What this key can still spend, in USD: its own limit, or else what the account holds. None when the provider does not say. Not a model call."""
    def get(what: str) -> dict[str, Any]:
        with urllib.request.urlopen(urllib.request.Request(base_url + what, headers={"Authorization": f"Bearer {key}"}), timeout=10) as r:
            return json.loads(r.read())["data"]
    try:
        left = get("/key").get("limit_remaining")
        if left is None:
            d = get("/credits")
            left = d["total_credits"] - d["total_usage"]
        return round(float(left), 4)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return None


class Purse:
    """What was spent, and which keys have no money, in one file shared by every process on this machine."""

    def __init__(self, path: Path, run_usd: float, total_usd: float):
        self.path, self.run_usd, self.total_usd = path, run_usd, total_usd
        path.parent.mkdir(parents=True, exist_ok=True)

    def _do(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS spent (id INTEGER PRIMARY KEY, ts REAL, run TEXT, model TEXT, usd REAL, known INTEGER)")
            con.execute("CREATE TABLE IF NOT EXISTS empty_keys (name TEXT PRIMARY KEY, ts REAL, why TEXT)")
            out = work(con)
            con.execute("COMMIT")
            return out
        finally:
            con.close()     # without a COMMIT nothing of it stays

    def set_aside(self, now: float, run: str, model: str, usd: float) -> int:
        def work(con: sqlite3.Connection) -> int:
            for cap, what, where, args in ((self.run_usd, "this run", " WHERE run=?", (run,)), (self.total_usd, "all runs", "", ())):
                have = con.execute("SELECT COALESCE(SUM(usd), 0) FROM spent" + where, args).fetchone()[0]
                if have + usd > cap:
                    raise NoMoney(f"the cap of ${cap:.2f} for {what} is reached (${have:.4f} spent or set aside)")
            return con.execute("INSERT INTO spent(ts, run, model, usd, known) VALUES (?,?,?,?,0)", (now, run, model, usd)).lastrowid
        return self._do(work)

    def settle(self, n: int, usd: float) -> None:
        self._do(lambda con: con.execute("UPDATE spent SET usd=?, known=1 WHERE id=?", (usd, n)))

    def total(self, run: str | None = None) -> float:
        return self._do(lambda con: con.execute("SELECT COALESCE(SUM(usd), 0) FROM spent" + (" WHERE run=?" if run else ""), (run,) if run else ()).fetchone()[0])

    def key_is_empty(self, name: str, now: float, why: str) -> None:
        self._do(lambda con: con.execute("INSERT OR REPLACE INTO empty_keys VALUES (?,?,?)", (name, now, why)))

    def empty_keys(self, since: float) -> set[str]:
        return {r[0] for r in self._do(lambda con: con.execute("SELECT name FROM empty_keys WHERE ts > ?", (since,)).fetchall())}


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
                 keys: list[tuple[str, str]] | None = None, free: bool = False, state_dir: Path = ROOT / "var", cache: bool = False, trial: str = "", stop_at_limit: bool = False,
                 send: Callable[..., dict[str, Any]] = post, quota: Callable[[], int | None] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = yaml.safe_load(Path(config).read_text())
        self.free = free
        if wrong := [m for m in self.cfg["backup"] if not m.endswith(":free")]:
            raise SystemExit(f"only free models may stand in the backup list (D77); refused: {wrong}")
        if wrong := [m for ms in self.cfg["profiles"].values() for m in ms if m not in self.cfg["prices"]]:
            raise SystemExit(f"a paid model needs its price in registries/models.yaml, or no cap can hold (D142); refused: {wrong}")
        self.keys = keys or ([("test", key)] if key else read_keys(self.cfg["keys"]))
        registries = Path(config).parent
        self.tools = toolbox.load(registries / "schemas" / "tools.json")
        self.backup_limits = dict(self.cfg["backup_limits"])
        self.limits = self.backup_limits if free else dict(self.cfg["limits"])
        self.counter = Counter(Path(state_dir) / "model-requests.sqlite", self.backup_limits["requests_per_minute"],
                               self.backup_limits["requests_per_day"])
        self.purse = Purse(Path(state_dir) / "model-money.sqlite", self.cfg["money"]["run_usd"], self.cfg["money"]["total_usd"])
        self.run = uuid.uuid4().hex         # whose cap the money counts for; a Sim Hours session puts its run id here
        self.cache = Path(state_dir) / "model-cache" if cache else None
        self.trial = trial          # part of the cache key: two trials of one test never share an answer
        self.stop_at_limit = stop_at_limit  # a test run ends when a cap is reached, rather than hand every team over
        self.send, self.clock, self.sleep = send, clock, sleep
        self.give_way: Callable[[], bool] | None = None    # set by the executor for one step: True once something more urgent waits (D126)
        self.quota = quota or (lambda: read_quota(self.cfg["base_url"], self._keys(free=True)[0][1]))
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

    def _keys(self, free: bool = False) -> list[tuple[str, str]]:
        """The keys in the order to try them: one that had no money comes last, and is tried all the same before we give up. `free`: for a free model,
        where an account's daily requests count and not its money (D148)."""
        empty, first = self.purse.empty_keys(self.clock() - self.cfg["key_rest_s"]), self.cfg.get("free_keys") or [] if free else []
        return sorted(self.keys, key=lambda k: (k[0] in empty, first.index(k[0]) if k[0] in first else len(first)))

    def about(self) -> str:
        """One line for whoever starts a run. No key is shown."""
        left = ", ".join(f"{n}: {'unknown' if (m := money_left(self.cfg['base_url'], k)) is None else f'${m:.2f}'}" for n, k in self.keys)
        return (f"Model: {self.cfg['profiles']['mid'][0]}. Left on the keys: {left}. Our caps: ${self.purse.run_usd:.2f} a run, ${self.purse.total_usd:.2f} in all, "
                f"${self.purse.total():.4f} of it used.")

    # ---- the request ---------------------------------------------------------------------------------------------
    def _tool(self, name: str) -> dict[str, Any]:
        p = copy.deepcopy(self.tools[name]["parameters"])
        p["properties"] = {"why": WHY, **p.get("properties", {})}
        p["required"] = ["why", *p.get("required", [])]
        return {"type": "function", "function": {"name": name, "description": self.tools[name]["description"], "parameters": p}}

    def request(self, system: str, prompt: str, tools: list[str], max_output_tokens: int, model: str | None = None) -> dict[str, Any]:
        """The parts that never change for an agent (tools, system text) come first, so a provider that caches the
        start of a prompt can reuse them; what is new this step comes last."""
        price = self.cfg["prices"].get(model, (0, 0))
        return {"tools": [self._tool(t) for t in sorted(tools)],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "max_tokens": max_output_tokens + self.cfg["thinking_tokens"], **({} if any(price) else {"temperature": 0.2}),      # Haiku 5.5 takes none
                "reasoning": {"effort": "low"}, "usage": {"include": True},
                "provider": {"max_price": {"prompt": price[0], "completion": price[1]}}}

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
        if known and cost > 0 and model not in self.cfg["prices"]:
            self.stopped = f"{model} reported a cost of {cost} USD on a free-only connection"
        if not known and model in self.cfg["prices"]:      # counted at the highest price it can have had, so an odd report stops no run (D142)
            cost, known = raw.get("_set_aside", 0.0), True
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
        """One request, with the next key when one is not taken: the caller never notices. While a step may be asked to give way, it runs in a thread of its own, so that we need not sit out a slow answer: the
        late answer is thrown away. It was counted when it was sent."""
        end = self.clock() + timeout

        def send() -> dict[str, Any]:
            refused = None
            for name, key in self._keys(free=body["model"] not in self.cfg["prices"]):
                try:
                    return self._pay(key, body, max(5.0, end - self.clock()))
                except KeyRefused as e:
                    refused = e
                    self.log.append({"model": body["model"], "key": name, "result": str(e)})
                    if e.spent:
                        self.purse.key_is_empty(name, self.clock(), str(e))
            if body["model"] in self.cfg["prices"]:
                raise Failed(f"no key was taken: {refused}", 60, asked=True, unpaid=True)
            raise ModelLimit(str(refused))
        if self.give_way is None:
            return send()
        self._look_up()
        got: dict[str, Any] = {}

        def ask() -> None:
            try:
                got["answer"] = send()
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

    def _pay(self, key: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        """One request with one key. The highest price it can have is set aside first; a late answer that nobody waits for still settles it."""
        price, n, most = self.cfg["prices"].get(body["model"]), None, 0.0
        if price:
            most = (len(json.dumps(body)) / 2 * price[0] + body["max_tokens"] * price[1]) / 1e6      # no text of ours has two characters a token
            n = self.purse.set_aside(self.clock(), self.run, body["model"], most)
        try:
            raw = self.send(self.cfg["base_url"] + "/chat/completions", key, body, timeout)
            e = raw.get("error") if isinstance(raw, dict) else None
            if isinstance(e, dict) and not raw.get("choices"):      # an error told inside an ordinary answer
                if refused := key_trouble(e.get("code"), json.dumps(e)):
                    raise refused
                raise Failed(f"error {e.get('code')} inside the answer", 45, unpaid=True)
        except (KeyRefused, Failed) as e:
            if n is not None and (isinstance(e, KeyRefused) or e.unpaid):
                self.purse.settle(n, 0.0)
            raise           # no answer at all may have cost something: what was set aside stays counted
        if n is not None:
            cost = (raw.get("usage") or {}).get("cost") if isinstance(raw, dict) else None
            if isinstance(cost, (int, float)):
                self.purse.settle(n, float(cost))
            elif isinstance(raw, dict):
                raw["_set_aside"] = most
        return raw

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
        if self.left <= self.backup_limits["keep_for_later"]:
            raise ModelLimit(f"the provider has {self.left} free requests left today and {self.backup_limits['keep_for_later']} are kept")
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
                  profile: str = "mid", quick: float | None = None) -> ModelReply:
        """`quick`: one try of the paid model within that many seconds, or none: for work that must hold nothing up (D145)."""
        if not self.cfg["profiles"].get(profile):
            raise ModelLimit(f"no models are configured for profile '{profile}'")
        chain = [] if self.free else self.cfg["profiles"][profile]
        if quick and not chain:
            raise ModelUnavailable("no paid model for a quick question")
        backup = self.cfg["backup"]
        saved = self._cache_path(chain or backup, self.request(system, prompt, tools, max_output_tokens, (chain or backup)[0]))
        if saved and saved.exists():
            d = json.loads(saved.read_text())
            return ModelReply(**{**d, "calls": [ToolCall(**c) for c in d["calls"]], "cost_usd": 0.0,
                                 "meta": {**d["meta"], "from_test_cache": True}})
        start, tried, no_money = self.clock(), [], None
        end = start + self.limits["deadline_s"]
        while len(tried) < self.limits["attempts_per_call"]:
            if self.stopped:
                raise ModelLimit(self.stopped)
            self._look_up()
            if quick and self.resting.get(chain[0], 0) > self.clock():
                raise ModelUnavailable("no quick answer")
            main = chain if no_money is None and len(tried) < self.limits.get("tries_before_backup", 0) else []
            ready = [m for m in (*sorted(main, key=self._unreliable), *sorted(backup, key=self._unreliable)) if self.resting.get(m, 0) <= self.clock()]
            soon = min((self.resting.get(m, 0) for m in main), default=0) - self.clock()
            if main and soon > 0 and soon <= 10:        # the paid model is back in a moment, long before a free one has answered
                self._wait(soon + 0.1, end, tried)
                continue
            if not ready:  # all are resting: wait for the first to be ready again
                self._wait(min(self.resting[m] for m in (*main, *backup)) - self.clock() + 0.1, end, tried)
                continue
            model = ready[0]
            if quick and (tried or model not in chain):
                raise ModelUnavailable("no quick answer")
            paid = model in self.cfg["prices"]
            if self.sent >= self.limits.get("requests_per_run", float("inf")):
                raise ModelLimit(f"this run's cap of {self.limits['requests_per_run']} requests is used")
            while not paid and (wait := self.counter.take(self.clock(), own_day_cap=not self._day_allows())) > 0:
                self._wait(wait, end, tried)
            self.sent += 1
            if self.left is not None and not paid:
                self.left -= 1
            t0 = self.clock()
            try:
                left = max(5.0, end - t0)
                body = {"model": model, **self.request(system, prompt, tools, max_output_tokens, model)}
                reply = self._read(self._send(body, min(quick or 999, (self.limits if paid else self.backup_limits)["timeout_s"], left)), model)
            except StoodAside:
                self.log.append({"model": model, "agent": agent, "s": round(self.clock() - t0, 1), "result": "stood aside"})
                raise
            except NoMoney as e:        # our own cap: the free models carry on
                no_money = str(e)
                self.log.append({"model": model, "agent": agent, "result": no_money})
                continue
            except Failed as f:
                # Each failure in a row doubles the rest, so a busy model stops eating the day's requests (D81). The cap
                # stays under the deadline: a step still waits for a model before it gives up. The paid model rests a second or two.
                self._tried(model, False)
                self.misses[model] = self.misses.get(model, 0) + 1
                rest = f.rest if f.asked or not paid else 1.0
                self.resting[model] = self.clock() + max(f.rest if f.asked else 0, min(rest * 2 ** (self.misses[model] - 1), 120 if not paid else 30))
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
