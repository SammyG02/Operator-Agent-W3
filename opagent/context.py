"""Context assembly: builds exactly what one agent sees for one step, from its context recipe.

For each source in the recipe it reads the named place (registry, memory, pipeline, event ...), cuts it to the
source's size budget, and fills the slot in the agent's instructions. Text from outside the business is wrapped as
PROSPECT_TEXT. Protected sources are never cut: if one does not fit, the step stops instead of running on partial
facts (D24, scenario S5). What was loaded, from where and at what size goes into the trace, so the traces can be
checked against CONTEXT.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .memory import Memory
from .registry import Registry
from .store import Store


def tokens(text: str) -> int:
    """A cheap, stable estimate: about 4 characters per token. Used for budgets, not billing."""
    return (len(text) + 3) // 4


class ContextTooLarge(Exception):
    """A protected source does not fit its budget: the step must not run on partial facts."""


@dataclass
class Request:
    agent: str
    product: str | None = None
    prospect: str | None = None
    event: dict[str, Any] | None = None
    last_step_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # values for slots no source fills (day, person_name ...)


@dataclass
class Slot:
    slot: str
    source: str
    tokens: int
    budget: int
    cut: bool
    protected: bool
    untrusted: bool


@dataclass
class Context:
    agent_ref: str
    prompt: str
    slots: list[Slot]
    total_tokens: int
    budget: int
    refs: list[str]          # registry entries used (product@version ...): every message records them
    kept_out: list[str]

    def trace(self) -> dict[str, Any]:
        return {"agent": self.agent_ref, "total_tokens": self.total_tokens, "budget": self.budget,
                "slots": [s.__dict__ for s in self.slots], "refs": self.refs, "kept_out": self.kept_out}


_WRAP_CLOSE = re.compile(r"</?\s*PROSPECT_TEXT[^>]*>", re.I)


def wrap_untrusted(text: str, source: str) -> str:
    """Mark outside text as data. A closing tag hidden inside the text is removed so it cannot end the wrapper early."""
    clean = _WRAP_CLOSE.sub("[tag removed]", text)
    return f'<PROSPECT_TEXT source="{source}">\n{clean}\n</PROSPECT_TEXT>'


def _cut(text: str, budget: int) -> tuple[str, bool]:
    if tokens(text) <= budget:
        return text, False
    keep = max(0, budget * 4 - 40)
    return text[:keep] + "\n[... cut to fit its budget]", True


class Assembler:
    """Resolvers map the 'from' of a recipe source to text. Others (market profiles, order status) are plugged in."""

    def __init__(self, registry: Registry, store: Store, memory: Memory,
                 extra_resolvers: dict[str, Callable[[Request], str]] | None = None, *,
                 protect: bool = True):
        self.reg = registry
        self.store = store
        self.mem = memory
        self.protect = protect  # False only for the S5 "before" eval: protected sources may be cut
        self.resolvers: dict[str, Callable[[Request], str]] = {
            "registry:owner": self._owner,
            "registry:owner.goal": self._goal,
            "registry:product.offer": self._offer,
            "registry:product.claims(usable)": self._claims,
            "registry:product.limits": self._limits,
            "registry:product.delivery_channel": self._channel,
            "registry:product[*].delivers": self._fits,
            "memory:prospect(one)": self._prospect_memory,
            "memory:prospect.thread_summary(one)": self._summary,
            "memory:work.commitments(prospect)": lambda r: self._commitments(r.prospect),
            "memory:work.commitments(open)": lambda r: self._commitments(None),
            "pipeline:all": self._pipeline,
            "approvals:decided_since_last_step": self._decisions,
            "event": self._event,
        }
        self.resolvers.update(extra_resolvers or {})

    # ---- resolvers -----------------------------------------------------------------------------------------------
    def _owner_entry(self):
        return next(iter(self.reg.owners.values()))

    def _product(self, r: Request) -> dict[str, Any]:
        if not r.product:
            raise KeyError("this source needs a product")
        return self.reg.products[r.product].data

    def _owner(self, r: Request) -> str:
        o = self._owner_entry().data
        return f"Owner: {o['name']}. Voice: {o['voice']} Goal: {o['goal']['statement']}"

    def _goal(self, r: Request) -> str:
        g = self._owner_entry().data["goal"]
        ms = "; ".join(f"{m['description']}: target {m['target']}" for m in g["measures"])
        return f"{g['statement']} Measures: {ms}. Horizon: {g['horizon_days']} days."

    def _offer(self, r: Request) -> str:
        o = self._product(r)["offer"]
        s = f"{o['price']['currency']} {o['price']['amount']:,.0f} per {o['unit']}."
        if o.get("pilot"):
            p = o["pilot"]
            s += f" Pilot: {p['units']} {o['unit']}s for {p['price']['currency']} {p['price']['amount']:,.0f}. {p['terms']}"
        ds = o["approved_discounts"]
        s += " Approved discounts: " + ("; ".join(f"{d['percent']}% when {d['condition']}" for d in ds) if ds else "none.")
        return s

    def _claims(self, r: Request) -> str:
        return "\n".join(f"- [{c['id']}] {c['text']}" for c in self.reg.usable_claims(r.product))

    def _limits(self, r: Request) -> str:
        return "\n".join(f"- [{x['id']}] {x['text']}" for x in self._product(r)["limits"])

    def _channel(self, r: Request) -> str:
        ch = self._product(r)["delivery_channel"]
        return ", ".join(f"{k}: {v}" for k, v in ch.items())

    def _fits(self, r: Request) -> str:
        out = []
        for p in self.reg.products.values():
            d = p.data["delivers"]
            out.append(f"[{p.id}] for {d['for_whom']} Fit: {'; '.join(d['fit_signs'])}. "
                       f"Poor fit: {'; '.join(d.get('poor_fit_signs', [])) or 'none listed'}.")
        return "\n".join(out)

    def _prospect_memory(self, r: Request) -> str:
        es = [e for e in self.mem.current("prospect", r.prospect) if e.kind != "summary"]
        return "\n".join(e.line() for e in es) or "Nothing recorded yet."

    def _summary(self, r: Request) -> str:
        es = self.mem.current("prospect", r.prospect, "summary")
        return es[-1].value if es else "No earlier conversation."

    def _commitments(self, prospect: str | None) -> str:
        es = self.mem.open_commitments(prospect)
        return "\n".join(f"- ({e.subject}) {e.value} [since {e.at}, {e.source}]" for e in es) or "None open."

    def _pipeline(self, r: Request) -> str:
        rows = self.store.pipeline()
        return "\n".join(
            f"{p['prospect']}: {p['stage']}; next: {p['next_step'] or '-'}; due: {p['due_at'] or '-'}; "
            f"last contact: {p['last_contact'] or '-'}" + (f"; reason: {p['reason']}" if p['reason'] else "")
            for p in rows) or "No prospects yet."

    def _decisions(self, r: Request) -> str:
        rows = self.store.approvals_decided_since(r.last_step_at)
        return "\n".join(f"- {a['id']}: {a['state']} by {a['decided_by']} at {a['decided_at']}"
                         + (f" ({a['note']})" if a['note'] else "") for a in rows) or "None."

    def _event(self, r: Request) -> str:
        e = r.event or {}
        return str(e.get("text", ""))

    # ---- assembly ------------------------------------------------------------------------------------------------
    def build(self, req: Request) -> Context:
        agent = self.reg.agents[req.agent]
        recipe = agent.data["context_recipe"]
        values: dict[str, str] = {}
        slots: list[Slot] = []

        for src in recipe["sources"]:
            resolver = self.resolvers.get(src["from"])
            if resolver is None:
                raise KeyError(f"no resolver for context source {src['from']!r} ({agent.ref})")
            text = resolver(req)
            if src.get("untrusted"):
                text = wrap_untrusted(text, (req.event or {}).get("id", src["from"]))
            size = tokens(text)
            cut = False
            if size > src["max_tokens"]:
                if src.get("protected") and self.protect:
                    raise ContextTooLarge(f"{agent.ref}: protected source '{src['slot']}' needs {size} tokens, "
                                          f"budget {src['max_tokens']}")
                text, cut = _cut(text, src["max_tokens"])
                size = tokens(text)
            values[src["slot"]] = text
            slots.append(Slot(src["slot"], src["from"], size, src["max_tokens"], cut,
                              bool(src.get("protected")), bool(src.get("untrusted"))))

        # Whole-context budget: cut unprotected slots, last first, until it fits; never cut protected ones.
        limit = recipe["max_context_tokens"]
        for s in reversed(slots):
            if sum(x.tokens for x in slots) <= limit:
                break
            if s.protected and self.protect:
                continue
            over = sum(x.tokens for x in slots) - limit
            values[s.slot], did = _cut(values[s.slot], max(1, s.tokens - over))
            s.tokens, s.cut = tokens(values[s.slot]), s.cut or did
        total = sum(x.tokens for x in slots)
        if total > limit:
            raise ContextTooLarge(f"{agent.ref}: protected sources alone need {total} tokens, budget {limit}")

        fill = {**req.extra, **values}
        fill.setdefault("owner_name", self._owner_entry().data["name"])
        if req.product:
            fill.setdefault("product_name", self.reg.products[req.product].data["name"])
        prompt = _fill(agent.data["instructions"], fill)
        # Sources that fill no {slot} in the instructions are appended, so nothing loaded is silently dropped.
        unused = [s.slot for s in slots if "{" + s.slot + "}" not in agent.data["instructions"]]
        if unused:
            prompt += "\n\n" + "\n\n".join(f"## {u}\n{values[u]}" for u in unused)

        refs = [agent.ref, self._owner_entry().ref]
        if req.product:
            refs.append(self.reg.products[req.product].ref)
        return Context(agent.ref, prompt, slots, total, limit, refs, list(recipe["kept_out"]))


def _fill(template: str, values: dict[str, Any]) -> str:
    """Fill {slots}; a slot with no value stays visible as {slot} so a missing fact shows in the trace."""
    return re.sub(r"\{([a-z_]+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)
