# Context architecture

For every agent and every step, the executor builds the context from the agent's `context_recipe` in its registry
record (`opagent/context.py`). Each source names where it is read from, its form, its token budget, whether it is
**protected** (never cut: if it does not fit, the step stops instead of running on partial facts, D24) and whether it
is **untrusted** (text from outside the business, wrapped as `<PROSPECT_TEXT>` data, D4). Budgets are estimated at four
characters per token. Every trace records each slot's source, size, budget and whether it was cut, plus the full
prompt, so this document can be checked against `traces/`. Before that prompt the model gets its agent's fixed text (role
and `guidance` in its registry record, the base's first); it is the same on every step and is not repeated in the trace,
which names the agent's version instead (D77). Measured sizes per agent are in `evals/results/`
(case `context-budgets`).

## What each agent sees

### lead (whole context budget 8,000 tokens)

| Slot | From | Form | Budget | Protected |
|---|---|---|---|---|
| owner | registry: owner entry | name, voice, goal | 300 | yes |
| goal | registry: owner goal | goal and measures | 200 | yes |
| pipeline | pipeline table, all prospects | one line each: stage, next step, due, last contact, order state, fit score, what to ask early; best fits waiting for a first message on top (D98); never the reason, which can quote a prospect (D68) | 3,000 | no |
| commitments | memory: work, open commitments | one line per open promise | 1,000 | yes |
| plan | memory: work, plan and forecast | current entries with time | 600 | yes |
| owner_decisions | approvals decided since its last step | decision, by whom, when | 800 | yes |
| skills | registry: the skills the agent lists (goal-at-risk-report) | one line each; a skill's steps load only when its trigger matches the event | 300 | no |

May write: work memory (plan, forecasts, forecast scores, owner reports), task events. **Kept out:** message threads,
prospects' raw replies, prices (the lead never quotes), API keys, other agents' instructions.

### research (5,000)

| Slot | From | Form | Budget | Protected |
|---|---|---|---|---|
| owner | registry: owner | name, voice, goal | 300 | yes |
| products_fit | registry: every product's `delivers` | signs for and against with their ids, and dealbreakers | 800 | yes |
| company_profile | market: the company's public profile | text, wrapped as untrusted | 2,500 | no |
| skills | registry: the skills the agent lists (fit-scoring) | one line each; a skill's steps load only when its trigger matches the event | 300 | no |

May write: prospect memory (signs with their words, the score code adds up, dealbreakers, product, people, what is unknown). **Kept out:** threads, prices
and discounts, other companies' records.

### prospect (8,500)

| Slot | From | Form | Budget | Protected |
|---|---|---|---|---|
| owner | registry: owner | name, voice, goal | 300 | yes |
| offer | registry: the product's live offer, read at step time | unit, price, pilot, approved discounts | 300 | yes |
| claims | registry: the product's usable claims | id and text | 900 | yes |
| limits | registry: the product's limits | id and text | 400 | yes |
| commitments | memory: open commitments to this team | one line each | 400 | yes |
| prospect_memory | memory: this prospect only | current entries with source and time; compacted past 350 tokens | 1,200 | no |
| thread_summary | memory: this prospect's compacted summary | text, shown in the prompt as "Earlier notes, compacted" | 800 | no |
| objections | registry: the product's objections | question, answer, claim ids | 600 | yes |
| free_slots | owner's calendar | next free slots, offered slots held | 200 | no |
| owner_edits | memory: business, the owner's refusals and notes | latest five | 300 | yes |
| rules_learned | memory: business, rules from the owner's people and open questions to them | latest five | 200 | yes |
| thread | the last messages with this team (at most nine) | ours in full, theirs wrapped as `PROSPECT_TEXT`; newest kept; nothing from before a request to be forgotten | 1,200 | no |
| approved_followups | registry: the owner's approved follow-up wording | exact text, the product's name filled in | 300 | yes |
| owner_people | registry: the owner's people | name, role, address, what to ask them | 100 | yes |
| latest_message | the event that woke it | wrapped as `PROSPECT_TEXT` | 1,200 | no, untrusted |
| skills | registry: the skills the agent lists (price-question, opt-out, capability-question, discount-request, buying-process) | one line each; a skill's steps load only when its trigger matches the event | 300 | no |

Also filled in: why it woke (event type and sender address), the time, the day of the horizon. May write: prospect
memory (notes, flags), commitments, opt-outs, declines, hand-offs, a request to be forgotten; messages only through
the policy and outbox.
**Kept out:** every other prospect's file and thread, the full pipeline, any price other than the live entry.

### pilot (4,000)

| Slot | From | Form | Budget | Protected |
|---|---|---|---|---|
| owner | registry: owner | name, voice, goal | 300 | yes |
| pilot_terms | the live product entry's pilot terms | units, price, entry version | 300 | yes |
| delivery_channel | registry: product delivery channel | kind and tools | 200 | yes |
| approved_updates | registry: the owner's approved update wording | exact text | 200 | yes |
| order_state | delivery service `order_status` | state, stage, order id | 300 | no |
| limits | registry: product limits | id and text | 400 | yes |
| skills | registry: the skills the agent lists (order-fields, status-update) | one line each; a skill's steps load only when its trigger matches the event | 300 | no |

May write: work memory, orders and customer updates through the policy and outbox. **Kept out:** the sales thread
before signing, other customers' orders. It is not shown the open promises to the team either: code holds the order until a
promised day, and the owner reads the promises on the approval (D110).

## Where each shared fact lives (one source each)

| Fact | Single source | How agents get it |
|---|---|---|
| Prices, pilot terms, approved discounts | product entry (`registries/products/*.yaml`) | read into context at step time; the policy re-reads it at check and again at send (D16) |
| Claims and their evidence | product entry, `claims` with evidence paths | only usable claims enter context; the policy refuses an id that is not usable (R07) |
| The owner's rules | rule entries (`registries/rules/`) | checked by code, never only by prompt |
| Opt-outs | `opt_outs` table | checked by the policy and again by the outbox before every send; never wiped by forgetting (D22) |
| A prospect's history | memory, prospect scope, one subject per prospect | only that prospect's agent step loads it |
| Promises made | memory, commitments (their own entries) | loaded next to every summary, protected |
| The pipeline | `pipeline` table | the lead sees one line per prospect; no specialist sees the whole pipeline |

## Memory: scopes, replacement, forgetting

Three scopes (`opagent/memory.py`): **prospect** (what each person said, asked for, and whether they want to hear from
us), **work** (plans, forecasts, reports, commitments, open questions), **business** (the owner's edits, rules learned
from the owner's people). Each entry records its source (an event, approval or step id), the kind of source (prospect
text, owner, agent, system) and its time. Writing the same key again **replaces** the entry: the old one stays, marked
`replaced_by`, so history is kept and only the current entry loads (D21). **Forgetting** a subject wipes every value
held about it in every scope (`[forgotten]`), records the request, and keeps the opt-out, so forgetting someone never
makes it possible to write to them again (D22). A team that asks to be forgotten is forgotten by the prospect agent's
`forget_on_request` tool in the sales week (D60; CLAIMS gap 11 says what is not wiped). `memory/week-N/` holds the export at the end of each simulated week.

## Skills: loaded in two stages

A skill is a registry entry (`registries/skills/`, `skill.schema.json`): what it is for, when it applies (patterns),
its steps and the rules it relies on. An agent lists the skills it may use (D59). Every step sees one line per listed
skill; a skill's steps enter the context only when its `when` pattern matches the event and its text, so a price
question loads the price steps and nothing else. The trace shows which skills were loaded (`[id] loaded`). An agent
that names a missing or retired skill stops the system from starting.

## Compaction and commitments

When a team's notes pass the recipe's `compact_at_tokens` (350 for `prospect_memory`), the executor folds all but the
two newest notes into one summary entry, each line keeping its key, value and source step, and marks the folded notes
`replaced_by` (D60). Only notes are folded: facts, commitments and the opt-out stay as their own entries. The trace
records each compaction. Commitments are never part of the summary:
each is its own entry in work memory, open until kept or dropped, and the prospect and lead recipes load open
commitments as a protected slot next to the summary. A promise made in message twelve is still in view at message
forty even if the summary leaves it out (D23; `tests/test_memory.py`, `tests/test_context.py`). In the sales week, a
customer moving the pilot start becomes such a commitment (eval `change-of-mind-kept`).
