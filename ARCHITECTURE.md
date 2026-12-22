# Architecture

A lead agent and three specialists sell the products the owner registers. Every agent is a record in
`registries/agents/`, run by one executor (`opagent/executor.py`). Code, not the model, decides whether each action
runs. Decision numbers (D1, D2 ...) refer to `DECISIONS.md`.

## The agents

| Agent | Role | Tools (policy tier) | Wakes on |
|---|---|---|---|
| **lead** | Plans toward the goal, forecasts and scores the forecast, assigns work, reports to the owner, says when the goal is at risk | read_pipeline, assign_task, update_plan, write_forecast (act); write_owner_report (act and tell); request_owner_decision (act) | daily and weekly heartbeat, owner decisions, stage and pilot changes, each only when a code check finds work for it (D61) |
| **research** | Scores a new company's fit from its public profile, picks the product, lists what is unknown; never writes to anyone | search_companies, read_company_profile, write_prospect_record (act) | new prospect, research task |
| **prospect** | Owns **one** team's whole conversation: first message, replies, follow-ups, questions, call booking, hand-offs | first message, reply, price quote, discount (wait for approval); follow-up, call booking, propose pilot, hand-off (act and tell); opt-out, decline, commitment, remember, ask the owner's people, forget on request (act) | reply received, follow-up due, first-message and pilot-offer tasks |
| **pilot** | Places the signed pilot on the product's delivery channel, tracks it, keeps the customer informed | submit_order, book_training_session (wait for approval); order_status (act); send_customer_update (act and tell) | pilot task, pilot status change, status poll |

The model behind every agent is set in configuration. Until the owner names a key and a spending cap, it is
`RuleBrain` (`opagent/brain.py`), a rule-based stand-in that decides only from the prompt the executor built. A real
model plugs in through the same `Model` interface (`opagent/model.py`). CLAIMS.md says what this does and does not show.

## How work moves

1. An **event** arrives (`events` table): a reply from the mail service, a new prospect, an owner decision, a due
   follow-up, a pilot status change, the heartbeat. Its id is fixed, so an event delivered twice runs once.
2. The executor **routes** it to every agent whose registry `triggers` match. Routing is read from the registry, not
   from code (D27).
3. For each agent: if its record has a `wake_check` and the event is a heartbeat or a change of state, a check in
   code first asks whether anything waits for it (for the lead: a weekly report due, no plan, a researched team
   waiting, a held call with no pilot). If nothing does, the step is traced as skipped and no model is called (D61).
   Otherwise **build its context** from its recipe (`opagent/context.py`, CONTEXT.md), including the one-line list
   of its skills and the steps of any skill that matches the event (D59), check its daily cost cap, call the model,
   and take each proposed tool call through the **policy check** (`opagent/policy.py`).
4. By tier, an action is carried out (act), carried out with the owner told (act and tell), queued for the owner
   (wait for approval), refused (never), or deferred to the first hour timing allows (quiet hours, spacing).
5. External actions (mail, calendar, pilot orders) go through the **outbox** (`opagent/outbox.py`): fixed key,
   record written before the service is called, policy re-checked right before it, result recorded after.
6. Every step writes a **trace**: trigger, agent and version, the slots and the full prompt that entered its
   context, model and cost, each action with its tier, rules and outcome, and the model's reason.

Agents hand work to each other only through records: the lead's `assign_task` writes a task event with a fixed id;
the prospect agent's `propose_pilot` creates the pilot agent's task; the scheduler (`opagent/salesweek.py`) only
decides *when* an agent wakes (a follow-up is due, an order moved), never *what* it says.

**Pilot tracking.** The scheduler polls the delivery service's `order_status` each hour for every open order and
hands the state to the executor, which keeps it and wakes the pilot agent with `pilot_status_changed` when it moves.
The pilot agent has `order_status` as a tool but does not need to call it, because the state is already in its
context (`order_state` slot). When R14 refuses a second team's pilot because one is open, the prospect agent tells
that team once, through the owner's approval, that it is next in line (D62).

**The market's people.** Each simulated company has people with hidden facts and behaviours (`market/`). Some write
in on their own: a colleague the contact forwarded our note to asks for a discount or an impossible feature (D58),
and one declining team asks to be forgotten (D60).

## Where one agent beats several, and the reverse

- **Prospect agent per team, not outreach plus conversation agents (D2).** One team's thread lives in one context,
  so nothing from one team reaches another team's message, and no two agents can send two different answers to one
  team. Measured in `evals/results/` on three seeds (D63): the split variant has no prospect step that sees another
  team; a merged variant (the prospect agent also sees the whole pipeline) does, and its prompts are larger.
- **Research is separate** because it reads untrusted public profiles and never writes to anyone; keeping it apart
  keeps its tools (none that contact a person) and its context (no prices, no threads) small.
- **The lead does not write to prospects or quote prices**: it sees one line per prospect and no threads. A price
  lives in one place, the product entry, read at send time by the policy (D16).
- **Where one agent would do better:** the pilot agent's work is small; it could be folded into the prospect agent.
  It is kept separate because its one dangerous action (an order) needs a different context (signed terms, order
  state) and no sales thread. The cost is one more record and one hand-off. This separation, and research's, is
  argued, not measured: only the prospect split has a measured comparison.

## How runs persist and resume

State is one SQLite file (`opagent/store.py`): events, steps, outbox, approvals, opt-outs, messages, pipeline, memory,
traces, kill switch. A step id is event + agent + prospect, so a step re-run after a crash keeps its id. On restart,
`Executor.recover` finishes every claimed action exactly once: it asks the service whether the key was already done
(then records it), otherwise re-checks the hard stops and performs it, and applies its effects (message log, stage)
once (D46). Unfinished events are then processed again; their actions find their keys done. The sales week crashes
the process twice on purpose; the eval `exactly-once` checks nothing repeated.

## Policy tiers

Each tool has a tier in its agent's record. Checks can only **raise** it: act < act and tell < wait for approval <
never. Six checks are built in and cannot be removed by an entry: kill switch, opt-out, claims need evidence, prospect
text is data, prices only from the live product entry, discounts only if approved. The rest run when a live rule
names them (RULES.md). An owner approval covers one exact action (its fingerprint) and is re-checked when used: a
price change or opt-out in between makes it stale (D15); timing alone only defers it (D41).

## How a new product, rule, skill or agent enters

- **Product:** a new file in `registries/products/`, checked against `product.schema.json`. Its claims are usable
  only if their evidence files exist. The second product (a training session with no software, D8) runs through
  the same agents from its entry alone; the eval `second-product` checks it.
- **Rule:** a new file in `registries/rules/` with a number, owner, scope (business, product or agent) and a check
  kind the policy knows. A price change is a new version of the product entry; the sales week applies one mid-run and
  every agent reads the new price from that moment (eval `owner-change-applied`).
- **Skill:** a new file in `registries/skills/`, checked against `skill.schema.json`, then listed in an agent's
  `skills`. An agent naming a skill that is missing or not live stops the system from starting (D59).
- **Agent:** a new file in `registries/agents/` that `extends` a base. Inheritance adds guards and never drops them
  (D13). An entry that fails its schema stops the system from starting (D14).

## Credits

No agent framework (D1). Python standard library, PyYAML and jsonschema. Patterns credited in README.md.
