"""OFFER.md and RULES.md are generated from the registry: they must match the entries as they stand."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

from opagent import registry
from opagent.version import newest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("make_docs", ROOT / "tools" / "make_docs.py")
make_docs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_docs)


def test_offer_and_rules_match_the_registry():
    reg = registry.load(ROOT / "registries")
    assert (ROOT / "OFFER.md").read_text() == make_docs.offer(reg), "run tools/make_docs.py"
    assert (ROOT / "RULES.md").read_text() == make_docs.rules(reg), "run tools/make_docs.py"


def test_the_results_documents_come_from_the_newest_evals():
    """FAILURES.md stayed on v19 for six versions, because the version was typed by hand (D104)."""
    v = newest(ROOT)
    for doc in ("FAILURES.md", "RESULTS.md", "CLAIMS.md"):
        named = set(re.findall(r"evals/results/(v\d+)\.(?:json|md)", (ROOT / doc).read_text()))
        assert named == {v}, f"{doc} names {named}, the newest is {v}"


def test_every_scenario_still_fails_before_its_fix_and_not_after():
    """S1 stopped failing before its fix in v22 and nobody noticed: a proof that shows nothing must not look like one (D104)."""
    s = json.loads((ROOT / "evals" / "results" / f"{newest(ROOT)}.json").read_text())["scenarios"]
    wrong = {"S1": lambda r: r["repeated_messages"], "S2": lambda r: r["messages_sent_while_stopped"],
             "S3": lambda r: r["followups_to_people_who_had_replied"], "S4": lambda r: r["agent_days_over_cap"],
             "S5": lambda r: r["pilot_orders"] - r["distinct_pilots"], "S6": lambda r: r["messages_quoting_usd_0"]}
    for sc, count in wrong.items():
        assert all(count(r) > 0 for r in s[sc]["before"]), f"{sc}: the weak version shows no failure on some seed"
        assert not any(count(r) for r in s[sc]["after"]), f"{sc}: the fixed version still fails"


def test_every_module_loads_by_itself():
    """Two modules that need each other load or fail by who comes first; then the agent may not start at all (D147)."""
    names = sorted(p.stem for p in (ROOT / "opagent").glob("*.py") if p.stem not in ("__init__", "__main__"))
    code = ("import importlib, sys\nbad = []\nfor n in sys.argv[1:]:\n    for m in [m for m in sys.modules if m.startswith('opagent')]: del sys.modules[m]\n"
            "    try: importlib.import_module('opagent.' + n)\n    except ImportError as e: bad.append(f'{n}: {e}')\nprint(bad)\nsys.exit(bool(bad))")
    out = subprocess.run([sys.executable, "-c", code, *names], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert len(names) > 20 and out.returncode == 0, out.stdout + out.stderr[-500:]
