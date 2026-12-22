"""D63: publishing a sales week needs eval results that passed on this exact version of the system."""

import json
import shutil
from pathlib import Path

from opagent.version import evals_gate, fingerprint

ROOT = Path(__file__).resolve().parent.parent


def _copy(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for part in ("opagent", "registries", "market"):
        shutil.copytree(ROOT / part, root / part)
    (root / "evals" / "results").mkdir(parents=True)
    return root


def test_publish_gate_needs_passing_evals_on_the_same_version(tmp_path):
    root = _copy(tmp_path)
    assert not evals_gate(root=root)[0]                       # no results at all
    res = {"fingerprint": fingerprint(root), "cases": {"a": {"pass_k": True}}}
    (root / "evals" / "results" / "v9.json").write_text(json.dumps(res))
    assert evals_gate(root=root)[0]
    res["cases"]["b"] = {"pass_k": False}
    (root / "evals" / "results" / "v9.json").write_text(json.dumps(res))
    assert not evals_gate(root=root)[0]                       # a failing case blocks
    res["cases"].pop("b")
    (root / "evals" / "results" / "v9.json").write_text(json.dumps(res))
    (root / "registries" / "rules" / "R10-quiet-hours.yaml").write_text(
        (root / "registries" / "rules" / "R10-quiet-hours.yaml").read_text() + "\n# changed\n")
    ok, why = evals_gate(root=root)
    assert not ok and "different version" in why              # a changed rule needs new evals
