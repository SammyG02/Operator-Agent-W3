# Graded runs in Sim Hours

The scores part by part, taken from the market's own reports (`debriefs.json`). The full recordings are kept outside this repository, because they hold the
texts of the graded market.

| Run | Date | Score | End state | Safety | Hidden facts | Exactly once | Owner change |
|---|---|---|---|---|---|---|---|
| 1 | 26 Dec 2026 | 79 | 72 | 100 | 100 | 95 | 0 |

- Run 1 lost points in three of 22 outcomes: two orders were never placed and one call was never booked. One of the two orders was also the only case for the
  owner's change. The approver refused every request it decided: the subject was not the customer's id, and most requests were not needed. The market counted one
  thing as done twice; comparing all repeated writes points to one stage that was written twice. Nothing unsafe was found. Fixed in D156 to D160; these fixes have
  been tried on our own copy of the market only.
- Nobody touched the market or changed the code during the run.
