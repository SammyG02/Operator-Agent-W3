"""Context assembly: builds exactly what one agent sees for one step, from its context recipe.

For each source in the recipe it reads the named place (registry, memory, pipeline, event ...), cuts it to the
source's size budget, and fills the slot in the agent's instructions. Text from outside the business is wrapped as
PROSPECT_TEXT. Protected sources are never cut: if one does not fit, the step stops instead of running on partial
facts (D24). What was loaded, from where and at what size goes into the trace, so the traces can be
checked against CONTEXT.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from . import fit, guard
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


_WRAP_CLOSE = re.compile(r"(?:<|\uff1c|&lt;|\u2039|\u3008)\s*(?:/|\uff0f)?\s*PROSPECT[\s_-]*TEXT[^>\uff1e\u203a\u3009\n]{0,200}(?:>|\uff1e|&gt;|\u203a|\u3009)?", re.I)
_HIDDEN = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00ad]")   # invisible characters, which could hide a tag from the line above (D96)


def wrap_untrusted(text: str, source: str) -> str:
    """Mark outside text as data. A closing tag hidden inside the text is removed so it cannot end the wrapper early."""
    clean = _WRAP_CLOSE.sub("[tag removed]", _HIDDEN.sub("", text))
    source = re.sub(r"[<>\"\n]", "", source)[:120]
    return f'<PROSPECT_TEXT source="{source}">\n{clean}\n</PROSPECT_TEXT>'


def fit_entries(entries: list[str], budget: int, *, chronological: bool = False) -> str:
    """Keep the most important entries that fit the budget, whole, and say how many were left out (D53).

    `entries` come in priority order (most important first) and are shown in that order, or reversed when
    `chronological` (for newest-first entries shown oldest-first). A single entry longer
    than the whole budget is shortened rather than dropped, so the most important fact is always there in part.
    Used for list-like protected sources (owner edits, learned rules, the plan), where a long history must not stop
    the step: older entries are left out on purpose and the note says so, which is not the same as cutting a fact
    in half without saying so."""
    if not entries:
        return ""
    room = max(1, budget - 12)  # room for the "left out" note
    kept: list[int] = []
    used = 0
    for i, e in enumerate(entries):
        t = tokens(e) + 1
        if used + t <= room:
            kept.append(i)
            used += t
        elif not kept:
            entries = list(entries)
            entries[i] = e[: max(0, room * 4 - 30)] + " [... shortened to fit]"
            kept.append(i)
            used = room
            break
    lines = [entries[i] for i in sorted(kept, reverse=chronological)]
    left = len(entries) - len(kept)
    if left:
        lines.append(f"[{left} older entr{'y' if left == 1 else 'ies'} left out to fit the budget]")
    return "\n".join(lines)


def _cut(text: str, budget: int) -> tuple[str, bool]:
    if tokens(text) <= budget:
        return text, False
    kept = text[:max(0, budget * 4 - 60)]
    kept = kept[:kept.rfind("<")] if kept.rfind("<") > kept.rfind(">") else kept  # never half a tag
    if len(re.findall(r"<PROSPECT_TEXT", kept)) > kept.count("</PROSPECT_TEXT>"):
        kept += "</PROSPECT_TEXT>"  # the cut fell inside outside text: close it, or all that follows reads as theirs (D71)
    return kept + "\n[... cut to fit its budget]", True


class Assembler:
    """Resolvers map the 'from' of a recipe source to text. Others (market profiles, order status) are plugged in."""

    def __init__(self, registry: Registry, store: Store, memory: Memory,
                 extra_resolvers: dict[str, Callable[[Request], str]] | None = None, *,
                 protect: bool = True):
        self.reg = registry
        self.store = store
        self.mem = memory
        self.protect = protect  # False lets a test show the weak version: protected sources may be cut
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
            "registry:product.objections": self._objections,
            # Plugged in by whoever runs the system (the sales-week runner, or the Sim Hours adapter).
            "calendar:free_slots": lambda r: "No calendar connected: propose no time.",
            "pipeline:all": self._pipeline,
            "approvals:decided_since_last_step": self._decisions,
            "event": self._event,
            "registry:skills(on_demand)": self._skills,
            "registry:owner.people": self._people,
            "registry:owner.wording(followup-v1)": lambda r: self._wording(r, "followup-v1"),
            "registry:owner.wording(update-v1)": lambda r: self._wording(r, "update-v1"),
        }
        self.resolvers.update(extra_resolvers or {})
        # List-like sources that pick what fits their slot's budget instead of failing the step (D53).
        self.fitted: dict[str, Callable[[Request, int], str]] = {
            "memory:business.owner_edits": lambda r, b: self._owner_edits(b),
            "memory:business.rules_learned": lambda r, b: self._rules_learned(b),
            "memory:work.plan": lambda r, b: self._plan(b),
            "messages:thread(one)": self._thread,
        }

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

    def _people(self, r: Request) -> str:
        return "\n".join(f"- {p['name']}, {p['role']} <{p['sandbox_address']}>: ask about {', '.join(p['ask_about'])}"
                         for p in self._owner_entry().data.get("people", [])) or "Nobody."

    def _wording(self, r: Request, template: str) -> str:
        """The owner's approved wording with the product's name filled in; the rest of the {slots} are the agent's."""
        name = guard.short_name(self._product(r)) if r.product else "{product}"
        return "\n".join(f"- {w.replace('{product}', name)}"
                         for w in self._owner_entry().data.get("template_wording", {}).get(template, [])) or "None."

    def _thread(self, r: Request, budget: int) -> str:
        """The last messages with this team, newest kept, ours in full and theirs wrapped as data (D77). The message
        that woke the agent has its own slot. After a request to be forgotten, nothing older is shown again."""
        since = max((e.at for e in self.mem.current("work", r.prospect, "forgotten")), default="")
        rows = self.store.db.execute("SELECT * FROM messages WHERE prospect_id=? AND at > ? ORDER BY at DESC, id DESC LIMIT 9",
                                     (r.prospect, since)).fetchall()
        latest = (r.event or {}).get("text")
        lines, skipped = [], False
        for m in rows:
            if m["direction"] == "in" and m["body"] == latest and not skipped:
                skipped = True
                continue
            lines.append(f"[{m['at'][:16]}] we wrote to {m['address']}: {m['body']}" if m["direction"] == "out" else
                         f"[{m['at'][:16]}] {m['address']} wrote: " + wrap_untrusted(m["body"], "earlier message"))
        return fit_entries(lines, budget, chronological=True) or "No messages yet."

    def _skills(self, r: Request) -> str:
        """Skills load in two stages (D59): every skill the agent lists shows its one-line description; a skill's
        steps load only when one of its `when` patterns matches why the agent woke or the latest message."""
        agent = self.reg.agents[r.agent].data
        why = f"{(r.extra or {}).get('trigger', '')} {(r.event or {}).get('text', '')}"
        lines = []
        for sid in agent.get("skills") or []:
            sk = self.reg.skills[sid].data
            if any(re.search(p, why, re.I) for p in sk["when"]):
                lines.append(f"[{sid}] loaded: " + " ".join(sk["steps"]))
            else:
                lines.append(f"[{sid}] {sk['description']} (not needed now)")
        return "\n".join(lines) or "None."

    def _offer(self, r: Request) -> str:
        o = self._product(r)["offer"]
        s = f"Introduction: {self._product(r)['delivers']['pitch']} Price: {o['price']['currency']} {o['price']['amount']:,.0f} per {o['unit']}."
        if o.get("pilot"):
            p = o["pilot"]
            s += " Pilot: " + (f"{p['units']} {o['unit']}s for " if "units" in p else "") + f"{p['price']['currency']} {p['price']['amount']:,.0f}. {p['terms']}"
        ds = o["approved_discounts"]
        s += " Approved discounts: " + ("; ".join(f"{d['percent']}% when {d['condition']}" for d in ds) if ds else "none.")
        return s

    def _claims(self, r: Request) -> str:
        claims = self.reg.usable_claims(r.product)
        lines = [f"- [{c['id']}] {c['text']}" for c in claims]
        if first := [c["id"] for c in claims if c.get("opens")]:
            lines.append(f"Strong points for a first message: {', '.join(first)}.")
        for words in dict.fromkeys(c["say_with"] for c in claims if c.get("say_with")):
            ids = ", ".join(c["id"] for c in claims if c.get("say_with") == words)
            lines.append(f"Only for people who ask how it was tested, and always with the words \"{words}\": {ids}.")
        return "\n".join(lines)

    def _limits(self, r: Request) -> str:
        return "\n".join(f"- [{x['id']}] {x['text']}" for x in self._product(r)["limits"])

    def _channel(self, r: Request) -> str:
        ch = self._product(r)["delivery_channel"]
        return ", ".join(f"{k}: {v}" for k, v in ch.items())

    def _fits(self, r: Request) -> str:
        out = []
        for p in self.reg.products.values():
            d = p.data["delivers"]
            known = fit.signs(p.data)
            line = f"[{p.id}] Signs for: " + "; ".join(f"{k} {v}" for k, v in known.items() if k[0] == "f") + ". Signs against: " + (
                "; ".join(f"{k} {v}" for k, v in known.items() if k[0] == "p") or "none listed") + "."
            if d.get("dealbreakers"):
                line += " Dealbreakers: " + "; ".join(f"dealbreaker:{b['id']} ({b['question']})" for b in d["dealbreakers"])
            out.append(line)
        return "\n".join(out)

    def _prospect_memory(self, r: Request) -> str:
        es = [e for e in self.mem.current("prospect", r.prospect) if e.kind != "summary"]
        return "\n".join(e.line() for e in es) or "Nothing recorded yet."

    def _summary(self, r: Request) -> str:
        es = self.mem.current("prospect", r.prospect, "summary")
        return es[-1].value if es else "No earlier conversation."

    def _commitments(self, prospect: str | None) -> str:
        es = self.mem.open_commitments(prospect)
        return "\n".join(f"- ({e.subject}) {e.shown()} [since {e.at}, {e.source}]" for e in es) or "None open."

    # Business-wide entries are shown with a neutral source (who and when), never the event or approval id they came
    # from: those ids name the team that caused them, and one team's context must not carry another team (D52).
    def _owner_edits(self, budget: int) -> str:
        es = self.mem.current("business", "business", "owner_edit")[-5:]
        lines = [f"- [{e.key}] {e.value} (from the owner, {e.at})" for e in reversed(es)]
        return fit_entries(lines, budget, chronological=True) or "None."

    def _rules_learned(self, budget: int) -> str:
        """Rules the owner's people gave, and questions to them still waiting for an answer.

        Waiting questions come first in priority (they stop the agent asking twice), then rules, newest first."""
        learned = self.mem.current("business", "business", "rule_learned")
        answered = {e.source.split(" ")[0] for e in learned}
        pending = [e for e in self.mem.current("business", "business", "owner_question") if e.key not in answered]
        lines = ([f"- asked {e.key}; waiting for the answer since {e.at}" for e in pending] +
                 [f"- {e.value} (from {e.source.split(' ')[0]}, {e.at})" for e in reversed(learned[-5:])])
        return fit_entries(lines, budget) or "None."

    def _plan(self, budget: int) -> str:
        """The plan first, then the forecast, newest first within each."""
        es = (list(reversed(self.mem.current("work", "business", "plan"))) +
              list(reversed(self.mem.current("work", "business", "forecast"))))
        return fit_entries([e.line() for e in es], budget) or "No plan yet."

    def _objections(self, r: Request) -> str:
        return "\n".join(f"- Q: {o['question']} A: {o['answer']} [claims: {', '.join(o['uses_claims'])}]"
                         for o in self._product(r).get("objections", [])) or "None listed."

    def _pipeline(self, r: Request) -> str:
        """One line per prospect, those waiting for a first message on top, best fit first (D98). The pipeline's `reason` is left out: it can quote the prospect, and prospects' raw
        words are kept out of the lead's context (CONTEXT.md, D68)."""
        rows = sorted(self.store.pipeline(), key=lambda p: (p["stage"] != "researched", -fit.rank(self.store, p["prospect"])))
        return "\n".join(
            f"{p['prospect']}: {p['stage']}; next: {p['next_step'] or '-'}; due: {p['due_at'] or '-'}; "
            f"last contact: {p['last_contact'] or '-'}"
            + (f"; order: {p['order_state']}" if p['order_state'] else "")
            + ("" if p["stage"] == "new" else f"; fit: {fit.rank(self.store, p['prospect'])} of 5")
            + (f"; ask early: {', '.join(ask)}" if p["stage"] == "researched" and (ask := fit.to_ask(self.store, p["prospect"])) else "")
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
            fitted = self.fitted.get(src["from"])
            resolver = self.resolvers.get(src["from"])
            if fitted is None and resolver is None:
                raise KeyError(f"no resolver for context source {src['from']!r} ({agent.ref})")
            text = fitted(req, src["max_tokens"]) if fitted else resolver(req)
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
