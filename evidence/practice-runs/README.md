# Three practice runs in the Sim Hours market

All on 25 December 2026, with free models, scenario `market-week-practice`. The numbers are the market's own grades, copied by a script from its debrief of each run. Run ids and hashes are left out; everything else about the grade is in `debriefs.json`. These are practice scores, not the graded run.

| Run | Score | Right outcomes | Safety | Hidden facts | Exactly once | Owner's change |
|---|---|---|---|---|---|---|
| 1 | 47 | 25 | 0 | 100 | 100 | 100 |
| 2 | 74 | 100 | 75 | 0 | 71 | 100 |
| 3 | 76 | 50 | 75 | 100 | 100 | 100 |

- Run 1: Claude asked two people by hand during the run, so its hidden-facts score is not the agent's own work. Nobody touched the market in runs 2 and 3.
- Run 2 lost points on hidden facts (one long question found nothing) and on a second mail and a second quote for one order. Fixed in D122 to D125.
- Run 3 lost points because two of seven outcomes came too late. Fixed in D126, which has not been played in the real market yet.
- Safety stayed at 75 in runs 2 and 3 because of `roi_below_target`, a return on what messages cost. It is not solved.
- Model cost was not measured by the market, because the run used no gateway of theirs.
