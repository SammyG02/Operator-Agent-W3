# Plan: TRP2 Week 3, the operator agent

Last updated 26 Dec 2026. Source: the brief. Decisions are in `DECISIONS.md`.

## 1. Goal and submissions

A persistent multi-agent system that sells the products its owner registers, starting with the Week 2 delivery harness.

| Submission | What | Due (UTC) | Due (Addis, UTC+3) | State |
|---|---|---|---|---|
| Interim | Sim Hours world and failure scenarios | Wed 23 Dec, 20:00 | Wed 23 Dec, 23:00 | **Done** (attempt 4, D39p) |
| Final run | Our agent in an unseen Sim Hours market, through the operator contract | Opens Fri 25 Dec, 06:00; due Sat 26 Dec, 20:00 | Opens Fri 25 Dec, 09:00; due Sat 26 Dec, 23:00 | **Done**: four graded runs, 79, 99, 100 and 100 (`evidence/graded-runs/`) |
| Final | This repository: code, documents, market, memory, traces, evals | Sat 26 Dec, 20:00 | Sat 26 Dec, 23:00 | Complete; the documents follow the graded runs |

## 2. What is left, in order

| # | Work | When | Needs Samuel |
|---|---|---|---|
| 1 | Connect a real model behind `Model`: free OpenRouter models first (D77), then Claude Haiku 5.5 with two keys and hard caps (D142) | **Done** Fri 25 | Caps given: $0.50 a run, $2.00 in all |
| 2 | Before that model runs: opt-outs, tricks, saved answers and tool checks in code, and a test with a model that always obeys the trick | **Done** Wed 23 (D69 to D76) | |
| 3 | The operator-contract adapter: built, endpoint registered, Check health and Check contract passed | **Done** Thu 24 (D84, D85) | |
| 4 | The safety steps D88 to D93 (endless talk, binding promises, "are you an AI", stops in other languages, strangers) | **Done** Thu 24 | |
| 5 | Limits for the graded run, and a rehearsal of the Sim Hours path with a real model on our local fake (D94) | **Done** Thu 24 | |
| 6 | A fourth sales month on real free models, read, and its failures fixed (D95). One rehearsal on the fixed code passed 12 of 12, but did not call on the new fixes | **Done** Thu 24 | |
| 7 | Nine gaps against malicious messages closed, and measured on honest replies too (D96) | **Done** Thu 24 | |
| 8 | Strong points first, the main limit once before a pilot (D97) | **Done** Thu 24 | |
| 9 | Fit, dealbreakers, order of teams, reports and failed orders: seven changes to research, lead and pilot (D98) | **Done** Thu 24 | |
| 9b | Four gaps closed: orders after a stop or at an old price, a crash after the owner's yes, wrong counts in reports (D99) | **Done** Thu 24 | |
| 9c | Two gaps closed: invented short answers, and kinds of customers an owner never sells to (D100) | **Done** Thu 24 | |
| 9d | Research hands over one detail and one question for each company; the first message asks it (D101) | **Done** Thu 24 | |
| 9e | First harder rehearsal: stopped in the research phase (15 requests, 10 failed). Six faults fixed (D102) | **Done** Thu 24 | |
| 10 | The same rehearsal again: all 12 checks passed (31 requests, none failed); four faults found by reading the messages, fixed (D103) | **Done** Thu 24 | |
| 10b | Every file checked against the brief: five faults fixed, the restart proof repaired, evals v26 (D104) | **Done** Thu 24 | |
| 10c | Three more real-model rehearsals, two of them on the LangGraph branch; every message read, the faults found were fixed (D105, D106, D108, D109) | **Done** Thu 24 | |
| 10d | LangGraph as a version we can switch to: four questions at once works on the branch `experiment/langgraph`; the four agents' own steps do not run on it yet. Main stays the default | Not switched: main is what was graded and submitted. The branch is not published | |
| 11 | Practice market: eleven runs, from 47 to 100 (`evidence/practice-runs/`); what they, a review and three testers showed is fixed (D113 to D155, D161) | **Done** Sat 26 | OK given for each run |
| 11b | Graded market: four runs, 79, 99, 100 and 100; what the first two lost is fixed (D156 to D161) | **Done** Sat 26 | OK given for each run |
| 12 | Every document checked against the brief, the code and those runs | **Done** Sat 26 | |
| 13 | Confirm the training session plan's wording (the prices were confirmed Thu 24, D9) | Before Sat 26 | **His call** |
| 14 | Push, then submit the repository link and commit | Sat 26, by 20:00 UTC (23:00 Addis) | **OK to push** |

## 3. Rules that do not change

Every claim about the harness cites a Week 2 file. Every figure comes from a file. Every known gap goes in CLAIMS.md. Test
mode only.
