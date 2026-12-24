"""A fingerprint of the system as it runs: the code, the registries and the market (audit C, D63).

The evals record it with their results, and publishing a sales week checks that the latest evals passed on the same
fingerprint, so each version is scored before it runs ("evals ... score each version before it runs").
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("opagent/*.py", "registries/**/*.yaml", "registries/**/*.json", "market/*.yaml")


def fingerprint(root: Path = ROOT) -> str:
    h = hashlib.sha256()
    for pattern in PARTS:
        for p in sorted(root.glob(pattern)):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def number(p: Path) -> int:
    """v9 comes before v10. By name and not by file time: in a fresh clone every file has the same time (D104)."""
    return int("".join(filter(str.isdigit, p.stem)) or 0)


def newest(root: Path = ROOT) -> str:
    """The newest eval results, so no document can be made from an older version by accident (D104)."""
    return max((root / "evals" / "results").glob("v*.json"), key=number).stem


def evals_gate(version: str | None = None, root: Path = ROOT) -> tuple[bool, str]:
    """True when the named (or newest) eval results passed every case on this exact fingerprint."""
    results = root / "evals" / "results"
    files = [results / f"{version}.json"] if version else sorted(results.glob("v*.json"), key=number)
    if not files or not files[-1].exists():
        return False, "no eval results found: run python -m opagent.evals --version <vN> first"
    r = json.loads(files[-1].read_text())
    if r.get("fingerprint") != fingerprint(root):
        return False, (f"{files[-1].name} was run on a different version of the system "
                       f"({r.get('fingerprint')} != {fingerprint(root)}): run the evals again")
    failing = [c for c, v in r["cases"].items() if not v["pass_k"]]
    if failing:
        return False, f"{files[-1].name}: cases failing: {failing}"
    return True, f"{files[-1].name}: every case passed on this version ({r['fingerprint']})"
