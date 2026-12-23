"""Load the registries: owners, products, agents and rules.

Each entry is a YAML file checked against its JSON Schema. An entry that fails its schema, or points at something
that does not exist, is never handed to an agent: it is listed in `errors` instead. Agents may extend a base agent;
the loader merges them so the executor only ever sees complete records. A product claim whose evidence file cannot be
found is kept but marked unusable, so it can never be sent (rule R07).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry as RefRegistry, Resource

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_DIR = ROOT / "registries"

from . import tools  # noqa: E402

KINDS = {"owner": "owners", "product": "products", "agent": "agents", "rule": "rules", "skill": "skills"}

# Fields a runnable (non-abstract) agent must have after inheritance is resolved.
RUNNABLE_AGENT_FIELDS = ("role", "instructions", "model", "tools", "context_recipe", "memory", "triggers")


@dataclass
class Entry:
    kind: str
    id: str
    version: int
    path: Path
    sha: str  # hash of the file's bytes: which exact entry a message or trace used
    data: dict[str, Any]

    @property
    def ref(self) -> str:
        """A short stable reference such as product:delivery-harness@v1#3fa2c1."""
        return f"{self.kind}:{self.id}@v{self.version}#{self.sha[:6]}"


@dataclass
class Registry:
    owners: dict[str, Entry] = field(default_factory=dict)
    products: dict[str, Entry] = field(default_factory=dict)
    agents: dict[str, Entry] = field(default_factory=dict)  # resolved, including abstract bases
    rules: dict[str, Entry] = field(default_factory=dict)
    skills: dict[str, Entry] = field(default_factory=dict)  # know-how loaded on demand (D59)
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)  # name -> description and arguments (D73)
    errors: list[str] = field(default_factory=list)

    def runnable_agents(self) -> dict[str, Entry]:
        return {k: v for k, v in self.agents.items() if not v.data.get("abstract")}

    def live_rules(self) -> list[Entry]:
        return sorted((r for r in self.rules.values() if r.data["status"] == "live"), key=lambda r: r.data["number"])

    def usable_claims(self, product_id: str) -> list[dict[str, Any]]:
        return [c for c in self.products[product_id].data["claims"] if c.get("usable")]

    def by_kind(self, kind: str) -> dict[str, Entry]:
        return getattr(self, KINDS[kind])


def _schema_validators(schema_dir: Path) -> dict[str, Draft202012Validator]:
    resources = {}
    schemas = {}
    for p in sorted(schema_dir.glob("*.schema.json")):
        s = json.loads(p.read_text())
        resources[s["$id"]] = Resource.from_contents(s)
        schemas[p.name.removesuffix(".schema.json")] = s
    refs = RefRegistry().with_resources(resources.items())
    return {
        kind: Draft202012Validator(schemas[kind], registry=refs, format_checker=FormatChecker())
        for kind in KINDS
    }


# Lists that add up through inheritance instead of being replaced: a base's guard (an eval, a kept-out item, a
# context source) cannot be dropped by a child that simply forgets to repeat it.
_UNION_LISTS = {"kept_out", "evals", "skills", "triggers"}


def _merge_sources(base: list[dict[str, Any]], child: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Context sources merge by slot name: a child may resize or change a slot, and adds new ones after the base's."""
    out = {s["slot"]: copy.deepcopy(s) for s in base}
    for s in child:
        out[s["slot"]] = copy.deepcopy(s)
    return list(out.values())


def _deep_merge(base: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """Child wins. Dicts merge key by key (so a child adds tools without repeating the base's); context sources merge
    by slot; guard lists (_UNION_LISTS) are unions; guidance adds up; other lists and values are replaced."""
    out = copy.deepcopy(base)
    for k, v in child.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif k == "sources" and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = _merge_sources(out[k], v)
        elif k in _UNION_LISTS and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        elif k == "guidance" and out.get(k):
            out[k] = out[k].rstrip() + "\n\n" + v  # the base's guidance always comes first; a child only adds to it
        else:
            out[k] = copy.deepcopy(v)
    return out


def _resolve_agents(raw: dict[str, Entry], errors: list[str]) -> dict[str, Entry]:
    resolved: dict[str, Entry] = {}

    def resolve(aid: str, seen: tuple[str, ...]) -> Entry | None:
        if aid in resolved:
            return resolved[aid]
        if aid in seen:
            errors.append(f"agent:{aid}: inheritance cycle {' -> '.join(seen + (aid,))}")
            return None
        e = raw.get(aid)
        if e is None:
            return None
        data = e.data
        parent_id = data.get("extends")
        if parent_id:
            parent = resolve(parent_id, seen + (aid,))
            if parent is None:
                errors.append(f"agent:{aid}: extends unknown or broken agent '{parent_id}'")
                return None
            merged = _deep_merge({k: v for k, v in parent.data.items() if k not in ("abstract",)}, data)
            merged["abstract"] = data.get("abstract", False)
            merged["lineage"] = data["lineage"]
            merged["_inherits"] = [parent_id] + parent.data.get("_inherits", [])
            data = merged
        if not data.get("abstract"):
            missing = [f for f in RUNNABLE_AGENT_FIELDS if f not in data]
            if missing:
                errors.append(f"agent:{aid}: runnable agent missing {missing} after inheritance")
                return None
        out = Entry(e.kind, e.id, e.version, e.path, e.sha, data)
        resolved[aid] = out
        return out

    for aid in raw:
        resolve(aid, ())
    return resolved


def _check_context_budget(agent: Entry, errors: list[str]) -> bool:
    recipe = agent.data.get("context_recipe") or {}
    sources = recipe.get("sources", [])
    limit = recipe.get("max_context_tokens", 0)
    protected = sum(s["max_tokens"] for s in sources if s.get("protected"))
    if protected > limit:
        errors.append(f"{agent.ref}: protected context sources need {protected} tokens, over its budget of {limit}")
        return False
    slots = [s["slot"] for s in sources]
    dup = {s for s in slots if slots.count(s) > 1}
    if dup:
        errors.append(f"{agent.ref}: context slot(s) defined twice: {sorted(dup)}")
        return False
    return True


def _evidence_root(product: dict[str, Any], source: str) -> Path | None:
    src = (product.get("evidence_sources") or {}).get(source)
    if not src:
        return None
    root = Path(os.environ.get(src["env"]) or src["local_default"])
    # A relative root is this repository's own folder (evidence files kept here, D55), not the working directory.
    return root if root.is_absolute() else (Path(__file__).resolve().parent.parent / root).resolve()


def _mark_claims(product: Entry, errors: list[str]) -> None:
    for claim in product.data["claims"]:
        missing = []
        for ev in claim["evidence"]:
            root = _evidence_root(product.data, ev["source"])
            if root is None:
                missing.append(f"{ev['source']}:{ev['path']} (unknown source)")
            elif not (root / ev["path"]).exists():
                missing.append(f"{ev['source']}:{ev['path']}")
        claim["usable"] = not missing
        claim["evidence_status"] = "all evidence files found" if not missing else f"missing: {missing}"
        if missing:
            errors.append(f"{product.ref}: claim '{claim['id']}' is unusable, evidence not found: {missing}")


def _check_refs(reg: Registry) -> None:
    errs = reg.errors
    runnable = reg.runnable_agents()

    for pid, p in list(reg.products.items()):
        d = p.data
        bad = False
        if d["owner"] not in reg.owners:
            errs.append(f"{p.ref}: owner '{d['owner']}' not found")
            bad = True
        for aid in d["agents"]:
            if aid not in runnable:
                errs.append(f"{p.ref}: agent '{aid}' not found or not runnable")
                bad = True
        claim_ids = {c["id"] for c in d["claims"]}
        limit_ids = {lim["id"] for lim in d["limits"]}
        for o in d.get("objections", []):
            for cid in o["uses_claims"]:
                if cid not in claim_ids:
                    errs.append(f"{p.ref}: objection '{o['question']}' uses unknown claim '{cid}'")
                    bad = True
            for lid in o.get("uses_limits", []):
                if lid not in limit_ids:
                    errs.append(f"{p.ref}: objection '{o['question']}' uses unknown limit '{lid}'")
                    bad = True
        if bad:
            del reg.products[pid]

    # An agent that names a skill with no live entry is refused, like a product naming a missing agent (D59).
    for aid, a in list(reg.agents.items()):
        missing = [s for s in a.data.get("skills") or [] if s not in reg.skills or reg.skills[s].data["status"] != "live"]
        if missing:
            errs.append(f"{a.ref}: skill(s) with no live entry: {missing}")
            del reg.agents[aid]

    # An agent's tools must exist, and its memory lists are binding: a context source it may not read, or a tool that
    # writes a scope it may not write, refuses the entry (D73, D74).
    for aid, a in list(reg.runnable_agents().items()):
        d, bad = a.data, []
        bad += [f"tool '{t}' is not defined in schemas/tools.json" for t in d["tools"] if t not in reg.tools]
        for s in d["context_recipe"]["sources"]:
            m = re.match(r"memory:(\w+)", s["from"])
            if m and m.group(1) not in d["memory"]["reads"]:
                bad.append(f"context source '{s['slot']}' reads {m.group(1)} memory, which 'memory.reads' does not allow")
        bad += [f"tool '{t}' writes {tools.WRITES[t]} memory, which 'memory.writes' does not allow"
                for t in d["tools"] if t in tools.WRITES and tools.WRITES[t] not in d["memory"]["writes"]]
        if bad:
            errs.extend(f"{a.ref}: {b}" for b in bad)
            del reg.agents[aid]

    numbers: dict[int, str] = {}
    for rid, r in list(reg.rules.items()):
        d = r.data
        bad = False
        if d["owner"] not in reg.owners:
            errs.append(f"{r.ref}: owner '{d['owner']}' not found")
            bad = True
        scope = d["scope"]
        if scope["level"] == "product" and scope["id"] not in reg.products:
            errs.append(f"{r.ref}: scope product '{scope['id']}' not found")
            bad = True
        if scope["level"] == "agent" and scope["id"] not in runnable:
            errs.append(f"{r.ref}: scope agent '{scope['id']}' not found")
            bad = True
        if d["status"] == "live":
            if d["number"] in numbers:
                errs.append(f"{r.ref}: rule number {d['number']} already used by '{numbers[d['number']]}'")
                bad = True
            numbers[d["number"]] = rid
        if bad:
            del reg.rules[rid]


def load(registry_dir: Path | str = DEFAULT_REGISTRY_DIR) -> Registry:
    registry_dir = Path(registry_dir)
    validators = _schema_validators(registry_dir / "schemas")
    reg = Registry(tools=tools.load(registry_dir / "schemas" / "tools.json"))
    raw_agents: dict[str, Entry] = {}

    for kind, folder in KINDS.items():
        for path in sorted((registry_dir / folder).glob("*.yaml")):
            blob = path.read_bytes()
            try:
                data = yaml.safe_load(blob)
            except yaml.YAMLError as exc:
                reg.errors.append(f"{path.name}: not valid YAML: {exc}")
                continue
            problems = sorted(validators[kind].iter_errors(data), key=lambda e: list(e.path))
            if problems:
                for pr in problems:
                    where = "/".join(str(x) for x in pr.path) or "(top)"
                    reg.errors.append(f"{folder}/{path.name}: {where}: {pr.message}")
                continue
            entry = Entry(kind, data["id"], data["version"], path, hashlib.sha256(blob).hexdigest(), data)
            target = raw_agents if kind == "agent" else reg.by_kind(kind)
            if entry.id in target:
                reg.errors.append(f"{folder}/{path.name}: duplicate {kind} id '{entry.id}'")
                continue
            target[entry.id] = entry

    for aid, agent in _resolve_agents(raw_agents, reg.errors).items():
        if _check_context_budget(agent, reg.errors):
            reg.agents[aid] = agent

    for p in reg.products.values():
        _mark_claims(p, reg.errors)

    _check_refs(reg)
    return reg


def main() -> int:
    """`python -m opagent.registry`: check every entry and print a summary; exit 1 if any entry was refused."""
    reg = load()
    for kind in KINDS:
        entries = reg.by_kind(kind)
        print(f"{kind}s ({len(entries)}): " + ", ".join(e.ref for e in entries.values()))
    for pid in reg.products:
        claims = reg.products[pid].data["claims"]
        print(f"  {pid}: {sum(1 for c in claims if c['usable'])} of {len(claims)} claims usable")
    if reg.errors:
        print(f"\n{len(reg.errors)} problem(s):")
        for e in reg.errors:
            print("  - " + e)
        return 1
    print("\nAll entries valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
