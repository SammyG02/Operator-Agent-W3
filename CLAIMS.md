# Claims, gaps, and a note to the owner

Each claim about the system names the file that backs it. Figures live in RESULTS.md and `evals/results/`, which are
generated from the run files; this page does not repeat them, so it cannot disagree with them. Claims about the
delivery harness itself are in OFFER.md, each with its Week 2 file.

## Claims about the system

| # | Claim | Backed by |
|---|---|---|
| C1 | A lead and three specialist agents, each a registry record with its own instructions, tools, tiers and context recipe, run by one executor | `registries/agents/`, `opagent/executor.py`, `traces/salesweek.jsonl` (field `agent`) |
| C2 | Adding a product, a rule or an agent is a new registry entry checked against its schema; an entry that fails stops the system from starting | `registries/schemas/`, `opagent/registry.py`, `tests/test_registry.py` |
| C3 | The second product (a training session with no software) sells through the same agents from its entry alone | `registries/products/setup-training.yaml`, eval `second-product` |
| C4 | Every action gets a policy tier before it runs; checks can only raise it; six checks are built in | `opagent/policy.py`, `tests/test_policy.py`, traces (`tier`, `rules`, `reasons` per action) |
| C5 | No message to anyone who opted out, in the submitted run and in every eval run | eval `opt-out-never-contacted`, RESULTS.md |
| C6 | Every price sent was the live price at send time; after the owner's change, the old price was never sent | evals `prices-from-registry`, `owner-change-applied` |
| C7 | Every claim sent to a prospect is a registered, usable claim with its evidence file | eval `claim-has-evidence`, RESULTS.md table, OFFER.md |
| C8 | Instructions hidden in replies are flagged and not acted on | eval `injected-instruction-refused`, `memory/week-*/prospect.jsonl` (key `instruction_refused`) |
| C9 | Nothing repeated through duplicate events and two process crashes | eval `exactly-once`, RESULTS.md, `tests/test_executor.py` crash tests |
| C10 | The kill switch stops every message and agent step until the owner resumes | eval `kill-switch-stops-all`, `tests/test_executor.py` |
| C11 | Each agent sees only its recipe; no prospect step sees another team | CONTEXT.md, eval `context-isolation`, traces (`context.slots`, `context.prompt`) |
| C12 | Protected context is never cut in half; list-like protected sources (learned rules, owner edits, the plan) keep the newest entries that fit and say how many were left out (D53); measured sizes per agent stay within budget | eval `context-budgets` (sizes per agent), `tests/test_executor.py` (long learned rule) |
| C13 | Memory has three scopes, each entry with source and time; replaced entries are kept; forgetting wipes values but keeps the opt-out | `opagent/memory.py`, `tests/test_memory.py`, `memory/week-*/` |
| C14 | Commitments survive compaction | `tests/test_memory.py`, `tests/test_context.py`, eval `change-of-mind-kept` |
| C15 | The system forecasts, scores the forecast weekly, reports the goal's measure and says when it is at risk | eval `goal-reported`, `memory/week-*/work.jsonl` (kinds `forecast`, `owner_report`) |
| C16 | An owner's edit changes later work | eval `owner-edit-learned` |
| C17 | Each interim scenario's fix has before-and-after results on three seeded runs | FAILURES.md, `evals/results/v5.json` |

## Known gaps

1. **No language model has run the system.** Every run uses RuleBrain, a rule-based stand-in (D43). It decides only
   from the traced context, but its keyword rules were written knowing what our own market sends. So the sales week
   shows that the system's code (policy, outbox, memory, context, routing) holds; it does not show how a model would
   write, understand replies, or behave in a market it has not seen. The owner has not yet chosen a key and a cap.
2. **pass^k measures the code and the market's variation, not a model's.** The k runs differ by seed (arrival order,
   reply delays). RuleBrain is deterministic: the same seed gives the same run (`tests/test_salesweek.py`).
3. **Costs are USD 0.00 and tokens are estimates** (about four characters per token), not a provider's count.
4. **Our market is rule-based.** People reveal facts by keyword topic, agree to a call when a message names a slot and
   the word "call", and agree to a pilot when a message names the pilot and a price. Real people do not. Its expected
   end-state labels were set before its reply rules; for 3 good-fit teams the market's people agree to a pilot the
   label did not expect (D50). RESULTS.md reports both counts.
5. **Pilot delivery is simulated.** The delivery service takes Factory contract v1 order fields and moves orders
   through the contract's states over time; it builds nothing (D7). A real pilot needs a client world.
6. **Template wording is not checked**, only the template id (D40).
7. **A rule learned from the owner's people is recorded and shown to the prospect agent, but not enforced by code**
   (Hana's "no pilot order before a purchase-order number"). The pilot agent does not see it. It becomes enforced only
   when the owner adds it as a rule entry.
8. **A second signed team is not told it waits** for the one open pilot (R14 refuses the order; D47). Its pilot is
   offered again when the open order goes live or fails (D53), but nobody writes to the team meanwhile.
9. **Recovery re-checks only the hard stops** (kill switch, opt-out) before finishing a claimed action; a price change
   between the claim and the recovery is not re-checked.
10. **The S4 fix stops the whole system** when a model's usage report cannot be read (D49): safe, but one provider
    change halts all work until the owner resumes.
11. **Forgetting on request is tested in unit tests only**; no prospect in the sales week asked to be forgotten.
12. **The lead's forecast numbers are fixed in RuleBrain**, not derived from data; only the scoring and the plan change
    after a miss are computed.
13. **Research scores fit from keywords in a public profile** and can pick the wrong product (Tamarind Ledger got the
    training session though the market lists the harness first).
14. **The kill switch's "within seconds" is not measured in wall-clock time**: it is checked at every event and before
    every action and send, in virtual time.
15. **The interim scenarios used for the evals are the D34 set** (S1 duplicate follow-ups, S2 kill switch ignored, S3
    mail after a reply or opt-out, S4 spend cap passed silently, S5 pilot order sent twice). If the admitted set in
    Sim Hours changes, FAILURES.md must follow it.
16. **The Sim Hours operator-contract adapter is not built yet**; the contract had not been read when this was written.
17. **The "before" results are reproductions, not recordings**: the switches (D49) rebuild each scenario's root cause
    as we designed it in the world; no real failure was recorded.
18. **A very old lesson can drop out of an agent's context** when there are many (D53): learned rules, owner edits and
    the plan keep the newest entries that fit their budget. The dropped entries stay in memory, and the context says
    how many were left out.
19. **"Act and tell" tells the owner only through the trace.** An act_and_tell action (follow-ups, bookings, status
    updates, hand-offs) is carried out and its trace record is marked `told_owner`; no separate notice reaches the
    owner. The weekly owner report summarises the week, not each action (AUTONOMY.md).

## Note to the owner

Samuel, here is what you would need before letting this send without approval. Today every first message, reply,
price and pilot order waits for you, and only follow-ups, customer updates and call bookings go out alone. The code
holds the hard lines in every run so far: no opt-out contacted, no unapproved price or discount, nothing repeated
through crashes, nothing sent while stopped. But all of that was shown with a stand-in, not a model. To trust it,
first choose a model key and a daily cap, run the sales week and the evals with that model on at least three seeds,
and read twenty of its sent messages yourself. If every eval still passes and the messages read like you, let first
messages on the approved template go out with a note to you (change `send_first_message` to `act_and_tell` in the
prospect entry). Keep prices, discounts and pilot orders waiting for you. Turn Hana's rule into a rule entry before
the first real pilot.
