"""The tools as data: what each does, the arguments it takes, and the check on what a model sends (D73)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

# Which memory scope a tool writes; an agent may hold the tool only if its entry lets it write there (D74).
WRITES = {"remember": "prospect", "write_prospect_record": "prospect", "record_commitment": "work", "update_plan": "work",
          "write_forecast": "work", "write_owner_report": "work"}


def load(path: Path) -> dict[str, dict[str, Any]]:
    """name -> {description, parameters}, with the shared parts written out in full."""
    doc = json.loads(path.read_text())

    def fill(x: Any) -> Any:
        if isinstance(x, dict):
            return fill(doc[x["$ref"][2:]]) if "$ref" in x else {k: fill(v) for k, v in x.items()}
        return [fill(v) for v in x] if isinstance(x, list) else x

    out = {}
    for name, t in doc["tools"].items():
        params = doc["send"] if t.get("send") else t["parameters"]
        out[name] = {"description": t["description"], "parameters": {"type": "object", **fill(params)}}
        Draft202012Validator.check_schema(out[name]["parameters"])
    return out


def problems(schemas: dict[str, dict[str, Any]], tool: str, args: Any) -> list[str]:
    """Why this call cannot run, in words the model can act on; empty when it is fine."""
    if tool not in schemas:
        return [f"there is no tool '{tool}'"]
    errors = Draft202012Validator(schemas[tool]["parameters"]).iter_errors(args)
    return [f"{tool}: {'/'.join(str(p) for p in e.path) or 'arguments'}: {e.message[:200]}" for e in errors]


def _signs(facts: dict[str, Any]) -> dict[str, Any]:
    """`f0: "18 people"` written as a fact of its own, or fit_for as a table of signs, becomes the one line we ask for (D102)."""
    out, loose = {}, {"fit_for": [], "fit_against": []}
    for k, v in facts.items():
        table = v.items() if k in loose and isinstance(v, dict) else [(k, v)] if re.fullmatch(r"[fp]\d{1,2}", k) else None
        if table is None:
            out[k] = v
            continue
        for sign, words in table:
            if isinstance(words, (str, int, float)) and str(words).strip().lower() not in ("", "none", "no", "unknown"):
                loose["fit_against" if str(sign).startswith("p") else "fit_for"].append(f"{sign} \"" + str(words).strip().strip("\"'") + "\"")
    for k, signs in loose.items():
        if signs or isinstance(facts.get(k), dict):
            had = out.get(k) if isinstance(out.get(k), str) and not re.match(r"\W*none\b", out[k], re.I) else None
            out[k] = "; ".join([*([had] if had else []), *signs]) or "none"
    return out


def tidy(schemas: dict[str, dict[str, Any]], tool: str, args: Any) -> Any:
    """A list of plain values where one fact is wanted is joined into one text: models often send it so, and asking again
    costs a request (D81)."""
    if tool in schemas and isinstance(args, dict) and isinstance(args.get("facts"), dict):
        plain = (str, int, float, bool)
        facts = dict(args["facts"])
        while isinstance(facts.get("facts"), dict):     # a real model put its whole answer one level too deep, twice, and all of it was lost (D102)
            inner = facts.pop("facts")
            facts = {**facts, **inner}
        if tool == "write_prospect_record":
            facts = _signs(facts)
        return {**args, "facts": {k: "; ".join(map(str, v)) if isinstance(v, list) and v and all(isinstance(x, plain) for x in v) else v
                                  for k, v in facts.items()}}
    return args


def known(schemas: dict[str, dict[str, Any]], tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Only the arguments the tool defines: anything else a model adds never reaches the action."""
    allowed = schemas[tool]["parameters"]["properties"]
    return {k: v for k, v in args.items() if k in allowed}
