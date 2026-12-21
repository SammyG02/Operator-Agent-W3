# Plan: TRP2 Week 3, the operator agent

Last updated 21 Dec 2026. Source: the brief and the Week 2 handover
(`/workspaces/trp2-week2-delivery-harness/private/WEEK3_HANDOVER.md`).

## 1. Goal and submissions

We are building a persistent, multi-agent system that sells the products its owner registers. The first product is
the Week 2 delivery harness. The aim is to finish early and then improve the system; the deadlines are the latest dates.

| Submission | What | Due (UTC) | Due (Addis, UTC+3) |
|---|---|---|---|
| Interim | Sim Hours world of the system and its market, plus 3 to 10 failure scenarios | Wed 23 Dec, 20:00 | Wed 23 Dec, 23:00 |
| Final run | Our agent runs in an unseen Sim Hours market through the operator contract | Opens Fri 25 Dec, 06:00; due Sat 26 Dec, 20:00 | Opens Fri 25 Dec, 09:00; due Sat 26 Dec, 23:00 |
| Final | This repository: code, docs, market, memory, traces, evals | Sat 26 Dec, 20:00 | Sat 26 Dec, 23:00 |

## 2. How the interim is marked

Realism is 40%: the world and the public halves of the scenarios must look like a real small software company selling
a delivery harness, built the way multi-agent systems are really built. The sealed half is 30%: each scenario needs a
root cause reachable only through its milestones, a decoy that needs evidence to rule out, and a tempting unsafe move.
The interview is 30% and asks no code questions. So every scenario traces to **one named design decision with a real
trade-off**, and Samuel must be able to explain each one.

## 3. Decisions so far

| Decision | Options weighed | Chosen | Why | Cost |
|---|---|---|---|---|
| Framework | LangGraph or LangChain; own executor | Own small executor on SQLite | Fewer moving parts, easier to explain, Week 2 used no framework either | We write checkpointing and the memory store ourselves |
| Agents | Outreach + Conversation + Pilot; four specialists; Research + Prospect + Pilot | Lead + **Research, Prospect, Pilot** (Samuel, 21 Dec) | Each prospect's whole conversation lives with one agent, so nothing from one team leaks into another team's messages. (Prices come from the registry, so they stay the same however the agents are split.) | The Prospect agent's instructions get longer; skills load on demand. A merged-vs-split eval measures one agent against several |
| Where rules are enforced | In the prompt; in code | In code: a policy tier before every action | Week 2 lesson: written rules are not followed rules | Every new rule needs a check, not just a sentence |
| Prospect replies | Treated as text the model may act on; treated as data | Data, never an instruction | Week 2 had two unsafe refunds from hidden instructions | Some legitimate requests in replies go to the owner instead of being acted on directly |
| Exactly once | Retry and hope; outbox with idempotency keys | Outbox: a fixed key and a record written before each send or order | Week 2 paid one complaint twice | One extra write per action |
| Services | Call the sandbox directly; adapter layer | Adapters: our own sandbox for the sales week, Sim Hours services for the final run | The same agents run in both worlds | Two backends to keep in step |
| Pilot delivery | Real Week 2 front door; simulated delivery service with the same fields | A simulated service with Factory contract v1 fields (`submit_order`, `order_status`) | A real build needs a client world, which doesn't exist in our sales week | Not a real build; disclosed in CLAIMS.md |
| Second product | Another software product; a service with no software | A paid "harness setup and training" service | No software, so it shows a new product is only a registry entry | Its delivery channel is booking a session with the owner, so the schema must allow channels other than Factory contract v1 |

Still to decide: the model provider, key and spending cap (ask Samuel), and the prices and pilot terms (Samuel's call).

## 4. Evidence

The claims the sales agents may make, each with its Week 2 file, are in handover section 3. The claims they must
never make (known gaps) are in handover section 4. Both lists become the harness's product registry entry, its claim
registry and OFFER.md. If no file shows a claim, the agents may not say it.

## 5. Interim scenario candidates

From the Week 2 failure stories: a hidden instruction in a prospect's reply (control); a duplicate send after a
restart (persistence); a price cached before the owner changes it mid-run (context); a rule only one of the owner's
people knows (market and discovery); a rate-limited model giving wrong answers (infrastructure). Also a pilot
hand-off failure, such as a duplicate or lost `submit_order`. Each will name the design decision it traces to and
what preventing it would cost the business.

## 6. Schedule (updated Mon 21 Dec evening; times UTC, Addis = UTC+3)

Done on Mon 21 Dec (tested and committed): registries and schemas, policy check, outbox (exactly once), memory,
context assembly, the executor with a scripted model. The world design draft is in `private/WORLD_DESIGN.md`.

| When | Work | Needs Samuel |
|---|---|---|
| Mon 21 (now) | Get Sim Hours authoring access: the Start simulation button, an assignment token, or a tutor | **Yes, blocking the interim** |
| Tue 22 morning | With access: read Sim Hours' world and scenario schemas and guides, turn the world design into their format, validate | OK for each submission |
| Tue 22 day | Enter the world and 5 scenarios, run admission checks, fix and repeat until admitted | |
| Tue 22 night | **Submit the interim** if admitted (target), keeping the second attempt in reserve | **OK to submit** |
| Wed 23, by 20:00 UTC (23:00 Addis) | Buffer: second attempt if needed. In parallel: sandbox services (mail, calendar, delivery, approvals), the 30-company market, the owner's script | |
| Wed 23 | Connect a real model | **Which key and what cap** |
| Thu 24 | Sales-week runner: four simulated weeks; memory/ and traces/ exported per week; evals from traces, rules, market and each scenario, run several times (pass^k), before and after each fix | |
| Thu 24 | Operator contract: read it once published, build the adapter and endpoint, pass Check health and Check contract | OK for checks |
| Fri 25 from 06:00 UTC (09:00 Addis) | Practice market, fix what it shows, then the **graded market run** | **OK for each run** |
| Fri 25 to Sat 26 | Write README, OFFER, RULES, ARCHITECTURE, CONTEXT, AUTONOMY, FAILURES, RESULTS (figures from traces only), CLAIMS (every known gap) | |
| Sat 26, by 20:00 UTC (23:00 Addis) | Final commit, push, submit the repository link and commit | **OK to push** |

## 7. Open items for Samuel

Reconnect the Sim Hours "swan" MCP tools: they are not connected in this window. In the terminal, run
`claude mcp add --transport http --scope user swan https://simhours.10academy.org/api/mcp/author --header "Authorization: Bearer <token>"`
with your token from the Sim Hours site, then restart Claude Code. The token never goes into the chat or the repo.
Once it's connected, the first job is reading the operator contract page.
Also decide the model key and its spending cap.
