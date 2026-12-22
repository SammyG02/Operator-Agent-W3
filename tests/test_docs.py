"""OFFER.md and RULES.md are generated from the registry: they must match the entries as they stand."""

import importlib.util
from pathlib import Path

from opagent import registry

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("make_docs", ROOT / "tools" / "make_docs.py")
make_docs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_docs)


def test_offer_and_rules_match_the_registry():
    reg = registry.load(ROOT / "registries")
    assert (ROOT / "OFFER.md").read_text() == make_docs.offer(reg), "run tools/make_docs.py"
    assert (ROOT / "RULES.md").read_text() == make_docs.rules(reg), "run tools/make_docs.py"
