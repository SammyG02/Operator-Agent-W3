# Plan: TRP2 Week 3, the operator agent

Last updated 24 Dec 2026. Source: the brief. Decisions are in `DECISIONS.md`.

## 1. Goal and submissions

A persistent multi-agent system that sells the products its owner registers, starting with the Week 2 delivery harness.

| Submission | What | Due (UTC) | Due (Addis, UTC+3) | State |
|---|---|---|---|---|
| Interim | Sim Hours world and failure scenarios | Wed 23 Dec, 20:00 | Wed 23 Dec, 23:00 | **Done** (attempt 4, D39p) |
| Final run | Our agent in an unseen Sim Hours market, through the operator contract | Opens Fri 25 Dec, 06:00; due Sat 26 Dec, 20:00 | Opens Fri 25 Dec, 09:00; due Sat 26 Dec, 23:00 | Not started |
| Final | This repository: code, documents, market, memory, traces, evals | Sat 26 Dec, 20:00 | Sat 26 Dec, 23:00 | Complete with the stand-in model; to be updated after the final run |

## 2. What is left, in order

| # | Work | When | Needs Samuel |
|---|---|---|---|
| 1 | Connect a real model behind `Model`: free OpenRouter models, with a free-only guard | **Done** Thu 24 (D77) | A cap, only if a paid model is wanted later |
| 2 | Before that model runs: opt-outs, tricks, saved answers and tool checks in code, and a test with a model that always obeys the trick | **Done** Wed 23 (D69 to D76) | |
| 3 | The operator-contract adapter: **built and tested against a local fake** (D84). Left: register the endpoint, pass Check health and Check contract | Thu 24 | **OK for the registration and the checks** |
| 4 | The sales month on real free models: three seeds run and read, their failures fixed (D79 to D83). Left: one run on the final code | Fri 25, when the daily free requests reset (00:00 UTC, 03:00 Addis) | |
| 5 | Practice market, fix what it shows, then the graded run | Fri 25, from 06:00 UTC (09:00 Addis) | **OK for each run** |
| 6 | Update RESULTS, FAILURES and CLAIMS with those runs | Fri 25 to Sat 26 | |
| 7 | Confirm the training session plan's wording and the placeholder prices (D9) | Before Sat 26 | **His call** |
| 8 | Push, then submit the repository link and commit | Sat 26, by 20:00 UTC (23:00 Addis) | **OK to push** |

## 3. Rules that do not change

Every claim about the harness cites a Week 2 file. Every figure comes from a file. Every known gap goes in CLAIMS.md. Test
mode only.
