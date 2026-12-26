# Operator Agent (TRP2 Week 3)

A persistent multi-agent system that sells the products its owner registers, starting with the Week 2 delivery
harness (https://github.com/SammyG02/Delivery-Harness-W2). A lead agent and three specialists (research, prospect,
pilot) run from registries, under limits the owner sets, with memory, an outbox for exactly-once actions, a policy
check before every action, traces and evals.

**Where it stands.** In our own four-week sales month (30 simulated companies, a rule-based stand-in for the model) every eval case passes on
three seeds (`evals/results/`). In the market week of Sim Hours, which we did not build, it scored 79, 99, 100 and 100 of 100 with a real
model (`evidence/graded-runs/`). What that does not prove is in CLAIMS.md, starting with gaps 1, 16 and 61.

**Test mode only.** Every prospect is simulated, every address ends in `sandbox.test`, and the mail service itself
refuses anything else. No real person's data and no real money.

## Start it

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m opagent.registry          # load and check every registry entry against its schema
.venv/bin/python -m pytest -q                 # the test suite
```

The harness's evidence files are read from the Week 2 repository: clone https://github.com/SammyG02/Delivery-Harness-W2
and set `WEEK2_REPO` to its folder (default `/workspaces/trp2-week2-delivery-harness`). A claim whose evidence file is missing is marked unusable and never sent.

## Run the sales week

```bash
.venv/bin/python -m opagent.evals --version v43     # every eval case on 3 seeds, plus before/after per scenario
.venv/bin/python -m opagent.salesweek --model free --seed 1 --out var/free-seed1   # the same week on real free models (needs OPENROUTER_API_KEY)
.venv/bin/python tools/resume_month.py --help        # carry on a real-model month that stopped, without paying twice for its answers (D95)
.venv/bin/python -m opagent.salesweek --publish     # 28 simulated days; writes traces/, memory/ and evals/runs/salesweek/
.venv/bin/python tools/make_docs.py                 # regenerate OFFER.md and RULES.md from the registries
.venv/bin/python tools/make_results.py              # RESULTS.md from the sales week and the latest evals
.venv/bin/python tools/make_reports.py              # FAILURES.md (evals) and AUTONOMY.md (registry + traces)
```

The sales week (`opagent/salesweek.py`) runs four compressed weeks in virtual hours against our own market
(`market/prospects.yaml`, 30 companies, 62 people) and the owner's script (`market/owner_script.yaml`): owner reviews
twice a working day, a refused first draft, duplicate events, two service brownouts, two process crashes, a kill
switch, and a mid-run price change applied as a new version of the product entry. It takes about 10 seconds.

Evals come first: `--publish` refuses to write the submitted week unless the latest evals (`--evals`, default the
newest in `evals/results/`) passed on the same code fingerprint (`opagent/version.py`, D63). Change any code, registry
or market file and the evals must run again before the week can be published.

## Connect to Sim Hours

    .venv/bin/python -m opagent.simhours

It connects out through the relay and answers the operator contract's five tools (D84). It needs `SIMHOURS_OPERATOR_RELAY_KEY`
in `.env`, which Sim Hours shows once at registration. `tests/test_simhours.py` runs the same path against a local fake.

    .venv/bin/python tools/rehearse.py              # the same path with the real model against that fake; costs a few cents at most (D94, D142)
    .venv/bin/python tools/rehearse_hard.py --dry  # a harder one for another trade; --dry: fixed answers, no request (D101)
    .venv/bin/python tools/practice_run.py --folder var/practice-1   # a practice run with everything written down (D113)

## What is where

| Path | What |
|---|---|
| `registries/` | Schemas and entries: owner, products (the harness and a training session), agents, skills, 17 rules |
| `opagent/simhours.py`, `session.py`, `world.py`, `briefing.py` | The Sim Hours connection (D84): front door and relay, one run, the world's services, the brief as checked entries |
| `evidence/graded-runs/`, `evidence/practice-runs/` | The grades of every run in the Sim Hours market, what each run lost and why, and what the model cost |
| `evidence/` (the rest) | The training session plan (claim evidence), `autonomy-traces.md` (the trace steps behind AUTONOMY.md) and two measurements that DECISIONS.md cites |
| `opagent/` | The system: executor, policy, outbox, store, memory, context assembly, sandbox services, market, sales week, evals |
| `market/` | The simulated prospects and the owner's script |
| `memory/week-N/` | Memory at the end of each simulated week of the submitted sales week |
| `traces/salesweek.jsonl` | Every step of the submitted sales week |
| `evals/results/` | Eval results per version; `evals/runs/` holds each run's summary, the real-model months and the rehearsals |
| OFFER.md, RULES.md | Generated from the registries, so they never disagree with the entries |
| RESULTS.md, FAILURES.md, AUTONOMY.md | Generated from the run files by `tools/`, no figure typed by hand: the figures, the interim scenarios before and after, what each agent may do alone |
| ARCHITECTURE.md, CONTEXT.md | How it is built, what each agent sees |
| CLAIMS.md | Every claim with the file that backs it, every known gap, a note to the owner |
| DECISIONS.md | Every important decision, the options, why, and what it costs |
| PLAN.md | What was planned, and what was done when |

## Framework and models

No agent framework: a small executor of our own on SQLite (DECISIONS D1). Python 3.12, PyYAML, jsonschema, pytest.

The model behind the agents is configuration (`opagent/model.py`). The submitted sales week and evals use
**RuleBrain** (`opagent/brain.py`), a rule-based stand-in that decides only from the context the executor built and
costs nothing (D43, CLAIMS gap 1). Real models are connected through OpenRouter (`opagent/openrouter.py`, D77, D142):
Claude Haiku 5.5, with a hard money cap per run and in all, and free models as the backup (`registries/models.yaml`). The
keys are read from `OPENROUTER_API_KEY` and `OPENROUTER_PAID_API_KEY` in the environment or a git-ignored `.env`; when one
has no money left, the same request goes out with the other. One key is enough. Another provider plugs in by implementing
`Model.complete`.

## Credits, and which parts are ours

All code in this repository was written for this project (by Claude, directed and checked by Samuel Gosaye). No
code was copied from other projects. Ideas used, with credit:

- The guard on free models, backup order and shared request window: our own Week 2 client (`harness/models/llm.py` there).
- Agents as schema records run by one executor, with base agents and overrides: the brief's Appendix A, ADK Agent
  Config, Claude Code subagents, LangGraph assistants.
- Policy tiers (act, act and tell, wait for approval, never): the brief, after Dealroom 2026 and CellCog 2026.
- Context recipes, compaction that keeps commitments as their own entries, protected slots: Anthropic, *Effective
  context engineering for AI agents* (2025). Skills loaded in two stages: Anthropic, *Agent Skills* (2025).
- Prospect text treated as data, never instructions: Greshake et al. 2023 (arXiv 2302.12173).
- Outbox with a fixed key written before acting: the transactional outbox and idempotency-key patterns; Week 2's own
  lesson (one complaint paid twice).
- pass^k: τ-bench, Yao et al. 2024 (arXiv 2406.12045).
- Levels of autonomy in AUTONOMY.md: Feng, McDonald and Zhang 2025 (arXiv 2506.12469).

Ours: the registries and schemas, executor, policy, outbox, memory, context assembly, sandbox services, market and
its generator, RuleBrain, the sales-week runner, the evals and every document.
