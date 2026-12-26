# Architecture

A lead agent and three specialists sell the products the owner registers. Every agent is a record in `registries/agents/`, run by one
executor (`opagent/executor.py`). Code, not the model, decides whether an action runs. D numbers refer to `DECISIONS.md`.

## The agents

| Agent | Role | Main tools (policy tier) | Wakes on |
|---|---|---|---|
| **lead** | Plans toward the goal, scores its forecast, assigns work, reports to the owner | assign_task, update_plan, write_forecast (act); write_owner_report (act and tell) | heartbeat, owner decisions, pilot changes, only if code finds work for it (D61) |
| **research** | Names the signs of a fit (code adds up the score), picks the product, and gives the writer one detail and one question about the company (D101); writes to nobody | write_prospect_record (act) | new prospect |
| **prospect** | Owns **one** team's whole conversation, from first message to pilot offer | first message, reply, price quote, discount (wait); follow-up, call booking, hand-off (act and tell); opt-out, decline, commitment, forget (act) | reply, follow-up due, task |
| **pilot** | Places the signed pilot on the product's delivery channel and keeps the customer informed | submit_order (wait); send_customer_update (act and tell) | pilot task, order state change |

The model is configuration: `RuleBrain`, a rule-based stand-in, for the evals and the submitted week (D43, CLAIMS gap 1), or real
models through OpenRouter (D77), chosen per agent in `registries/models.yaml`: Claude Haiku 5.5 with two keys and a money cap, and free models behind it (D142). In Sim Hours a second call may ask for one rewrite of how a reply reads; it never decides whether a message may go (D145).

## How work moves

1. An **event** arrives with a fixed id, so an event delivered twice runs once. Code reads a reply for an opt-out first (D69).
2. The executor **routes** it to the agents whose registry `triggers` match (D27).
3. It **builds the context** from the agent's recipe (CONTEXT.md), checks the daily cost cap and calls the model. The
   answer is **saved before any of it is acted on** (D72) and each tool call is checked against its schema (D73).
4. Each proposed action goes through the **policy check** (`opagent/policy.py`): done, done with the owner told, queued
   for the owner, refused, or deferred to the first hour timing allows.
5. Mail, bookings and orders go through the **outbox** (`opagent/outbox.py`): fixed key, record written first, policy
   checked again just before the service, result recorded after.
6. Every step writes a **trace**: trigger, agent version, full context, model, cost, actions with tier, and reason.

Agents hand work over only through records: `assign_task` and `propose_pilot` write task events with fixed ids. The scheduler
(`opagent/salesweek.py`) decides only *when* an agent wakes; it also polls `order_status` hourly and wakes the pilot agent when it
moves.

## One agent or several

- **One prospect agent per team, not separate outreach and conversation agents (D2).** One thread lives in one
  context, so two agents cannot give one team two answers. Measured on three seeds against a merged agent that sees the whole pipeline: no split step saw another team, every merged step did, and its prompts were larger,
  with the same number of supported end states (`evals/results/v43.md`, last table).
- **Research is separate** because it reads untrusted profiles: it has no tool that contacts anyone, and no prices.
- **The lead is separate** because it needs every team in one line each, and must not quote prices or see threads.
- **Pilot is where one agent might do better:** its work is small. It stays apart because its one dangerous action, an order,
  needs the signed terms and not the sales thread. The cost is one more hand-off. Only the prospect split is measured (CLAIMS gap 29).

## How runs persist and resume

All state is one SQLite file (`opagent/store.py`). A step's id is event + agent + prospect, so a step re-run after a crash keeps its
id, its saved answer and its keys. On restart, `Executor.recover` takes each unfinished action, asks the service whether that key was
already done, records it if so, and otherwise checks the hard stops and does it. Its effects are applied once (D46, D53). The sales week crashes twice on purpose (eval `exactly-once`).

## In a Sim Hours run

`opagent/simhours.py` answers the operator contract's five tools through the relay and stores every event before answering. Each run
has its own database and registry entries, written from the owner's brief; code checks each price and claim against its words
(`session.py`, `briefing.py`). Every write goes through one gate that a stop or an unread owner's change closes (`world.py`). The
agents, policy and outbox are the same as in the sales week (D84).

## Policy tiers

Act < act and tell < wait for approval < never. A tool starts at the tier in its agent's record, and checks can only **raise** it. Six
checks are built in and no entry can remove them: kill switch, opt-out, claims need evidence, prospect text is data, prices from the
live product entry, discounts only if approved. The rest come from live rules (RULES.md). An approval covers one exact
action and is checked again when used, so a price change or an opt-out in between makes it stale (D15); timing alone only defers it
(D41). An order that can no longer go out as approved comes back to the owner (D99).

Two checks read words (D100). A plain reply that may go out alone is judged with the question it answers (`plain.py`). A kind of
customer the owner excludes ("we never sell to supermarkets") becomes a dealbreaker on every product (`kinds.py`); only the owner can
overrule it.

## How something new enters

- **Product:** a file in `registries/products/`. The second product runs through the same agents from its entry alone
  (eval `second-product`), up to a booked call (CLAIMS gap 30).
- **Rule:** a file in `registries/rules/` naming a check the policy knows. A price change is a new version of the
  product entry, read by every agent from that moment (eval `owner-change-applied`).
- **Skill or agent:** a file in `registries/skills/` or `registries/agents/`. An agent `extends` a base; it can add guards, never drop them (D13).

Every entry is checked against its schema. A bad entry at start stops the system (D14); a bad change mid-run is refused (D67).
