"""The outbox: every send, order or booking happens exactly once, even across crashes and duplicate events.

How: the action gets a fixed key before anything happens, and the key is written to the store first (a "claim").
Only the caller that wrote the claim may perform the action. The key is also passed to the service, and after a
crash the outbox asks the service whether that key was already done before trying again.

The key comes from what the action is for (kind, prospect, step), never from the text the model wrote (D19).
`key_mode="text_hash"` keeps the weak version only so a unit test can show why.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .store import Store


class TransientError(Exception):
    """The service failed for now (timeout, rate limit, outage); trying again later is safe."""


class Held(TransientError):
    """It was not tried: something holds it for now. A hold is no attempt, so it can last as long as it needs to (D141)."""


class Service(Protocol):
    """A backend the agents act through: our sandbox in the sales week, Sim Hours' services in the final run."""

    def perform(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def lookup(self, kind: str, key: str) -> dict[str, Any] | None:
        """The result recorded for this key, or None if the service never did it."""
        ...


def make_key(kind: str, prospect: str, step: str, *, text: str = "", key_mode: str = "step") -> str:
    """A fixed key for one action.

    step: what the action is for, decided before the model runs, such as "followup-2", "reply-to:msg-41" or
    "pilot-order". The same step after a restart gives the same key, so the second attempt is recognised.
    """
    if key_mode == "text_hash":  # the weak version, kept for a unit test only (D19)
        return f"{kind}:{prospect}:" + hashlib.sha256(text.encode()).hexdigest()[:16]
    if key_mode != "step":
        raise ValueError(f"unknown key_mode {key_mode!r}")
    return f"{kind}:{prospect}:{step}"


@dataclass
class Outcome:
    status: str                # done | already_done | in_progress | retry_later | failed | refused
    key: str
    result: dict[str, Any] | None = None
    note: str = ""


class Outbox:
    def __init__(self, store: Store, services: dict[str, Service], *, max_attempts: int = 5,
                 after_perform: Callable[[str], None] | None = None, before: frozenset[str] = frozenset(),
                 generation: int = 0):
        self.before = before              # "S1": the weak version, for the before/after eval only (D11, D49)
        self.generation = generation      # process restarts so far
        self.store = store
        self.services = services          # kind -> service
        self.max_attempts = max_attempts
        self._after_perform = after_perform  # test hook: simulate a crash right after the service did the work
        self.give_way: Callable[[], bool] | None = None     # something more urgent came: the rest of a recovery waits (D141)

    def run(self, kind: str, key: str, target: str, payload: dict[str, Any], at: str,
            still_allowed: Callable[[], tuple[bool, str]]) -> Outcome:
        """Claim the key, re-check the policy, perform once, record the result.

        still_allowed() is the policy check run at this moment; the outbox calls it right before the service, so a
        kill switch, opt-out or price change since the action was decided still stops it.
        """
        if "S1" in self.before:
            # Scenario S1's root cause: after a redeploy, the retry path builds its own key, so the step-key check
            # cannot recognise work the previous process already did.
            key = f"{key}#gen{self.generation}"
        if not self.store.outbox_claim(key, kind, target, payload, at):
            row = self.store.outbox_get(key)
            if row["state"] == "done":
                return Outcome("already_done", key, _json(row["result"]), "this action was already done")
            if row["state"] == "failed":
                return Outcome("failed", key, _json(row["result"]), "this action failed before; not retried")
            return Outcome("in_progress", key, None, "claimed earlier and not finished; recovery will finish it")
        return self._attempt(kind, key, payload, at, still_allowed)

    def _attempt(self, kind: str, key: str, payload: dict[str, Any], at: str,
                 still_allowed: Callable[[], tuple[bool, str]]) -> Outcome:
        service = self.services[kind]
        # Already done by the service (a crash after it acted, before we wrote "done")? Then record it, don't repeat.
        try:
            found = service.lookup(kind, key)
        except TransientError as exc:       # nobody can say yet whether it was done: the claim stays, and nothing follows from it (D139)
            return Outcome("retry_later", key, None, str(exc))
        if found is not None:
            self.store.outbox_done(key, at, found)
            return Outcome("done", key, found, "found already done at the service after a restart")

        ok, why = still_allowed()
        if not ok:
            # Nothing was done (the service has no record of this key), so the claim is released: the action can be
            # proposed again later, for example after the owner resumes from the kill switch.
            self.store.outbox_release(key)
            return Outcome("refused", key, None, why)

        self.store.outbox_attempt(key)
        try:
            result = service.perform(kind, key, payload)
        except Held as exc:
            self.store.outbox_not_tried(key)
            return Outcome("retry_later", key, None, str(exc))
        except TransientError as exc:
            row = self.store.outbox_get(key)
            if row["attempts"] >= self.max_attempts:
                self.store.outbox_failed(key, at, {"error": str(exc), "attempts": row["attempts"]})
                return Outcome("failed", key, None, f"gave up after {row['attempts']} attempts: {exc}")
            return Outcome("retry_later", key, None, str(exc))
        except Exception as exc:  # a permanent refusal (such as an address outside the sandbox): never retried
            self.store.outbox_failed(key, at, {"error": f"{type(exc).__name__}: {exc}"})
            return Outcome("failed", key, None, f"{type(exc).__name__}: {exc}")
        if self._after_perform:
            self._after_perform(key)
        self.store.outbox_done(key, at, result)
        return Outcome("done", key, result)

    def recover(self, at: str, still_allowed_for: Callable[[str, dict[str, Any]], tuple[bool, str]]) -> list[Outcome]:
        """After a restart, or on the heartbeat: finish every claimed action that has no result yet, exactly once."""
        out = []
        for row in self.store.outbox_unfinished():
            if out and self.give_way and self.give_way():
                break
            payload, key = _json(row["payload"]), row["key"]
            if "S1" in self.before and row["kind"] == "send_message":
                # The weak worker sends a message it held again under its own new key, and never asks about the old one (D104).
                self.store.outbox_release(key)
                key = f"{key.split('#gen')[0]}#gen{self.generation}"
                self.store.outbox_claim(key, row["kind"], row["target"], payload, at)
            out.append(self._attempt(row["kind"], key, payload, at,
                                     lambda r=row, p=payload: still_allowed_for(r["key"], p)))
        return out


def _json(s: str | None) -> Any:
    import json
    return None if s is None else json.loads(s)
