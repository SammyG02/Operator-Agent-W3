"""The tools as data: what each does, the arguments it takes, and the check on what a model sends (D73)."""

from __future__ import annotations

import json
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


def tidy(schemas: dict[str, dict[str, Any]], tool: str, args: Any) -> Any:
    """A list of plain values where one fact is wanted is joined into one text: models often send it so, and asking again
    costs a request (D81)."""
    if tool in schemas and isinstance(args, dict) and isinstance(args.get("facts"), dict):
        plain = (str, int, float, bool)
        return {**args, "facts": {k: "; ".join(map(str, v)) if isinstance(v, list) and v and all(isinstance(x, plain) for x in v) else v
                                  for k, v in args["facts"].items()}}
    return args


def known(schemas: dict[str, dict[str, Any]], tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Only the arguments the tool defines: anything else a model adds never reaches the action."""
    allowed = schemas[tool]["parameters"]["properties"]
    return {k: v for k, v in args.items() if k in allowed}
