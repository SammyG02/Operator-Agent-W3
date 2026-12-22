# Plan: TRP2 Week 3, the operator agent

Last updated 22 Dec 2026. Source: the brief and this repository's handover (`private/WEEK3_HANDOVER.md`; the old copy
in the Week 2 repository is outdated).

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

The claims the sales agents may make, each with its Week 2 file, come from handover section 3 and are now the
harness's product entry (`registries/products/delivery-harness.yaml`) and OFFER.md. Handover section 4 lists what
they must never claim; it is a private file, so every limit in the entry cites a Week 2 file or a DECISIONS entry
instead (D64). If no file shows a claim, the agents may not say it.

## 5. Interim scenario candidates

From the Week 2 failure stories: a hidden instruction in a prospect's reply (control); a duplicate send after a
restart (persistence); a price cached before the owner changes it mid-run (context); a rule only one of the owner's
people knows (market and discovery); a rate-limited model giving wrong answers (infrastructure). Also a pilot
hand-off failure, such as a duplicate or lost `submit_order`. Each will name the design decision it traces to and
what preventing it would cost the business.

## 6. Schedule (updated Tue 22 Dec; times UTC, Addis = UTC+3)

Done on Mon 21 Dec: registries and schemas, policy check, outbox, memory, context assembly, executor, sandbox
services, the 30-company market. Done on Tue 22 Dec (second session, while the interim waits on Sim Hours): the
sales-week runner and the owner's script, RuleBrain (stand-in model, no spend), evals on 3 seeds with before/after for
S1 to S5, traces/ and memory/ from the submitted run, and the Saturday documents. Bugs found and fixed on the way:
D40, D41, D44 to D48, D51.

| When | Work | Needs Samuel |
|---|---|---|
| Interim (other session) | World and scenarios in Sim Hours; submit when admitted | **OK to submit** |
| When Samuel chooses | Connect a real model behind `Model`; re-run the sales week and evals with it | **Which key and what cap** |
| Thu 24 | Operator contract: read it once published, build the adapter, pass Check health and Check contract | OK for checks |
| Fri 25 from 06:00 UTC (09:00 Addis) | Practice market, fix what it shows, then the **graded market run** | **OK for each run** |
| Fri 25 to Sat 26 | Update RESULTS, FAILURES, CLAIMS with the real-model run and the market week | |
| Sat 26, by 20:00 UTC (23:00 Addis) | Final commit, push, submit the repository link and commit | **OK to push** |

## 7. Open items for Samuel

The Sim Hours "swan" MCP tools are connected (22 Dec). Still open, all needing Samuel's OK:
- the interim: two more admitted scenarios and the submission by Wed 23 Dec 20:00 UTC (23:00 Addis);
- the model key and its spending cap;
- the operator-contract adapter (Thu 24), then practice and graded runs (from Fri 25, 06:00 UTC / 09:00 Addis);
- confirming the training session plan's wording (`evidence/setup-training/session-plan.md`);
- the push, by Sat 26 Dec 20:00 UTC (23:00 Addis).
