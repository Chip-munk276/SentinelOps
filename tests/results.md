# Test results

18 runs: every failure type on every service, 2 time(s) each.

| Metric | Result | Target |
| --- | --- | --- |
| Recovered automatically | 18/18 | all |
| Correct action chosen | 18/18 (100%) | at least 90% |
| Mean time to detect | 1.5 s | under 5 s |
| Mean time to recover | 8.9 s | under 60 s |
| Slowest recovery | 9.0 s | under 60 s |

| Service | Failure | Action | Detect (s) | Recover (s) | Result |
| --- | --- | --- | --- | --- | --- |
| login | crash | restart | 1.1 | 8.5 | pass |
| login | bad_deploy | rollback | 1.6 | 9.0 | pass |
| login | flood | restart | 1.6 | 9.0 | pass |
| orders | crash | restart | 1.6 | 9.0 | pass |
| orders | bad_deploy | rollback | 1.6 | 9.0 | pass |
| orders | flood | restart | 1.6 | 9.0 | pass |
| payments | crash | restart | 1.6 | 9.0 | pass |
| payments | bad_deploy | rollback | 1.6 | 9.0 | pass |
| payments | flood | restart | 1.6 | 9.0 | pass |
| login | crash | restart | 1.6 | 9.0 | pass |
| login | bad_deploy | rollback | 1.6 | 9.0 | pass |
| login | flood | restart | 1.6 | 9.0 | pass |
| orders | crash | restart | 1.6 | 9.0 | pass |
| orders | bad_deploy | rollback | 1.5 | 8.9 | pass |
| orders | flood | restart | 1.6 | 9.0 | pass |
| payments | crash | restart | 1.6 | 9.0 | pass |
| payments | bad_deploy | rollback | 1.6 | 9.0 | pass |
| payments | flood | restart | 1.6 | 9.0 | pass |
