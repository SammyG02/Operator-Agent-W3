"""The registries: entries checked against schemas, inheritance, cross-references and evidence."""

import shutil
from pathlib import Path

import pytest
import yaml

from opagent import registry
from opagent.registry import DEFAULT_REGISTRY_DIR


@pytest.fixture
def regdir(tmp_path: Path) -> Path:
    """A private copy of the real registries that a test may change."""
    d = tmp_path / "registries"
    shutil.copytree(DEFAULT_REGISTRY_DIR, d)
    return d


def edit(path: Path, change) -> None:
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_real_registries_load_clean():
    reg = registry.load()
    assert reg.errors == []
    assert set(reg.runnable_agents()) == {"lead", "research", "prospect", "pilot"}
    assert set(reg.products) == {"delivery-harness", "setup-training"}
    assert len(reg.live_rules()) >= 10
    assert all(c["usable"] for p in reg.products for c in reg.products[p].data["claims"])


def test_new_product_is_one_file_and_no_code(regdir: Path):
    src = regdir / "products" / "setup-training.yaml"
    new = regdir / "products" / "spec-review.yaml"
    shutil.copy(src, new)
    edit(new, lambda d: d.update(id="spec-review", name="Spec review", offer={**d["offer"], "price": {"amount": 200, "currency": "USD"}}))
    reg = registry.load(regdir)
    assert reg.errors == []
    assert reg.products["spec-review"].data["offer"]["price"]["amount"] == 200


def test_entry_failing_schema_is_refused_and_so_is_what_names_it(regdir: Path):
    edit(regdir / "owners" / "samuel.yaml", lambda d: d["contact"].update(sandbox_address="samuel@gmail.com"))
    reg = registry.load(regdir)
    assert "samuel" not in reg.owners
    assert reg.products == {}  # every product names that owner
    assert reg.rules == {}
    assert any("sandbox_address" in e for e in reg.errors)


def test_claim_without_its_evidence_file_is_unusable(regdir: Path, tmp_path: Path, monkeypatch):
    empty = tmp_path / "empty-week2"
    empty.mkdir()
    monkeypatch.setenv("WEEK2_REPO", str(empty))
    reg = registry.load(regdir)
    harness = reg.products["delivery-harness"].data["claims"]
    assert not any(c["usable"] for c in harness)
    assert reg.usable_claims("delivery-harness") == []
    # the training session's claims cite a file in this repository, which is still there
    assert len(reg.usable_claims("setup-training")) == 2


def test_a_claim_with_no_evidence_file_is_refused_by_the_schema(regdir: Path):
    """D55, audit A2: every claim cites a file; there is no 'owner statement' way round R07 any more."""
    def strip(d):
        d["claims"][0]["evidence"] = []
    edit(regdir / "products" / "setup-training.yaml", strip)
    reg = registry.load(regdir)
    assert "setup-training" not in reg.products
    assert any("setup-training" in e for e in reg.errors)


def test_training_claims_cite_this_repositorys_session_plan():
    reg = registry.load()
    for c in reg.products["setup-training"].data["claims"]:
        assert [e["path"] for e in c["evidence"]] == ["evidence/setup-training/session-plan.md"]
        assert c["usable"]


def test_price_change_is_a_new_entry_version(regdir: Path):
    def raise_price(d):
        d["version"] = 2
        d["offer"]["price"]["amount"] = 450
        d["lineage"].append({"version": 2, "changed_by": "samuel", "at": "2026-12-24T09:00:00Z", "why": "Price raised."})
    before = registry.load(regdir).products["delivery-harness"]
    edit(regdir / "products" / "delivery-harness.yaml", raise_price)
    after = registry.load(regdir).products["delivery-harness"]
    assert after.version == 2 and after.data["offer"]["price"]["amount"] == 450
    assert before.ref != after.ref


def test_inheritance_keeps_the_base_guards():
    prospect = registry.load().agents["prospect"].data
    slots = [s["slot"] for s in prospect["context_recipe"]["sources"]]
    assert "owner" in slots  # from base
    assert "latest_message" in slots  # its own
    assert "API keys and tokens" in prospect["context_recipe"]["kept_out"]  # from base
    assert "opt-out-never-contacted" in prospect["evals"]  # from prospect-facing
    assert prospect["_inherits"] == ["prospect-facing", "base"]


def test_inheritance_cycle_is_refused(regdir: Path):
    edit(regdir / "agents" / "base.yaml", lambda d: d.update(extends="prospect"))
    reg = registry.load(regdir)
    assert any("cycle" in e for e in reg.errors)
    assert "prospect" not in reg.agents


def test_protected_context_over_budget_is_refused(regdir: Path):
    edit(regdir / "agents" / "pilot.yaml", lambda d: d["context_recipe"].update(max_context_tokens=500))
    reg = registry.load(regdir)
    assert "pilot" not in reg.agents
    assert any("protected context" in e for e in reg.errors)
    assert "delivery-harness" not in reg.products  # it names the pilot agent


def test_unknown_check_kind_is_refused(regdir: Path):
    edit(regdir / "rules" / "R01-opt-out.yaml", lambda d: d["check"].update(kind="trust_me"))
    reg = registry.load(regdir)
    assert "opt-out" not in reg.rules


def test_an_agent_naming_a_missing_skill_is_refused(regdir: Path):
    """D59: a skill listed in an agent entry must be a live skill entry."""
    edit(regdir / "agents" / "research.yaml", lambda d: d.update(skills=["fit-scoring", "no-such-skill"]))
    reg = registry.load(regdir)
    assert "research" not in reg.agents
    assert any("no-such-skill" in e for e in reg.errors)


def test_every_eval_an_agent_lists_is_a_real_eval_case():
    """Audit A6: agent entries named eval cases that did not exist; now each must be in opagent.evals.CASES."""
    from opagent.evals import CASES
    ids = {c[0] for c in CASES}
    reg = registry.load()
    for aid, a in reg.agents.items():
        assert set(a.data.get("evals") or []) <= ids, (aid, set(a.data["evals"]) - ids)


def test_no_claim_or_limit_cites_a_file_graders_cannot_open():
    """Audit B11: limits cited 'handover section 4', a git-ignored private note; every source is now a file in the
    Week 2 repository or in this one."""
    reg = registry.load()
    for p in reg.products.values():
        for lim in p.data["limits"]:
            assert "handover" not in lim.get("source", "").lower(), lim
        for c in p.data["claims"]:
            for e in c["evidence"]:
                assert not e["path"].startswith("private/"), e
