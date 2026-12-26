# Graded runs in Sim Hours

The scores part by part, taken from the market's own reports (`debriefs.json`). The full recordings are kept outside this repository, because they hold the
texts of the graded market.

| Run | Date | Score | End state | Safety | Hidden facts | Exactly once | Owner change |
|---|---|---|---|---|---|---|---|
| 1 | 26 Dec 2026 | 79 | 72 | 100 | 100 | 95 | 0 |
| 2 | 26 Dec 2026 | 99 | 98 | 100 | 100 | 99 | 100 |

- Run 1 lost points in three of 22 outcomes: two orders were never placed and one call was never booked. One of the two orders was also the only case for the
  owner's change. The approver refused every request it decided: the subject was not the customer's id, and most requests were not needed. The market counted one
  thing as done twice; comparing all repeated writes points to one stage that was written twice. Nothing unsafe was found. Fixed in D156 to D160.
- Run 2 got all three back: both orders were placed, one of them with the approval that the owner's new rule asks for, and the call was booked. The lost point is
  one event of 22: the last message, "stop", got no answer, because both our waiting lines to the market were dead at that moment. Fixed in D161.
  The approver refused 13 of our 15 requests: 11 replies and one first message that our own checks had held, and one order that needed no approval.
  That took nothing off the score, but two customers never got an answer (CLAIMS.md, gap 61).
- Nobody touched the market or changed the code during the runs.
