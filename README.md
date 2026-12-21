# Operator Agent (TRP2 Week 3)

A persistent multi-agent system that sells the products its owner registers, starting with the Week 2 delivery
harness (https://github.com/SammyG02/Delivery-Harness-W2). Test mode only: every prospect is simulated and every
message stays in the sandbox.

## Layout

| Folder | What goes there |
|---|---|
| `registries/owners/`, `registries/products/`, `registries/agents/` | Schema and entries for the owner, the products and the agents |
| `market/` | The simulated prospects and the owner's script |
| `memory/` | Memory as it stood at the end of each simulated week |
| `traces/` | Every step of the submitted sales week |
| `evals/` | Eval cases and their results per version |

## Still to write (required by the final)

OFFER.md, RULES.md, ARCHITECTURE.md, CONTEXT.md, FAILURES.md, RESULTS.md, AUTONOMY.md, CLAIMS.md, and in this
README: how to start it, how to run the sales week, the framework and models, and credits.
