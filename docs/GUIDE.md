# Team guide: how SentinelOps works, the demo, and likely questions

Read this before the evaluation. Each of you should be able to explain your own folders in detail and the whole loop in outline.

## 1. The whole thing in 30 seconds

"Companies run many small services. When one breaks at 3 AM, an engineer has to dig through logs to find out why, which takes 30 minutes or more. SentinelOps watches every service, notices a failure within about 2 seconds, works out the cause by reading the logs and matching it to past incidents with vector search, applies a safe fix like a rollback, and confirms the service is healthy again. The whole loop takes under 10 seconds with no human involved, and every incident it solves is saved so it gets better over time."

## 2. What happens when you press "Bad deploy" on payments

| Time | Component | What happens | File |
| --- | --- | --- | --- |
| 0 s | Chaos panel | Dashboard calls `POST /chaos/payments/bad_deploy` | `dashboard/app.js` |
| 0 s | Services | payments deploys v1.4.2, which has a bug; ~40% of requests start failing | `services/simulator.py` |
| every 1 s | Ingestion | Metrics and logs are saved to Cassandra and pushed to the dashboard | `main.py`, `ingestion/store.py` |
| ~1-2 s | Detector | Error rate 40% vs normal 1%, two samples in a row: alert | `detector/detector.py` |
| ~2 s | Agent step 1 | Reads the alert | `agent/diagnose.py` |
| ~3 s | Agent step 2 | Reads the last 15 s of logs; sees deploy v1.4.2 a minute ago | `agent/diagnose.py` |
| ~4 s | Agent step 3 | Vector search finds INC-001 / INC-010 / INC-012: bad deploys fixed by rollback | `knowledge_base/kb.py` |
| ~5 s | Agent step 4 | Decision: rollback to v1.4.1, confidence 94%, auto-approved | `agent/diagnose.py` |
| ~5 s | Remediation | Checks the action is allowed and the target is really the previous version; rolls back | `remediation/remediator.py` |
| ~8 s | Remediation | 3 healthy samples in a row: success; incident saved and learned | `remediation/remediator.py` |

## 3. Each part explained

### Prarthana's part

**Services (`services/simulator.py`).** Three fake services that behave like real ones. Every second each one "serves" about 100 requests and reports its error rate, latency and request count, plus log lines. Failures change their behaviour: a crash stops them answering health checks, a bad deploy makes ~40% of requests fail, a flood multiplies traffic 8x and pushes latency above 1 second. orders depends on payments and login, so their problems spill into orders.

**Ingestion and storage (`ingestion/store.py`, `ingestion/bus.py`).** Writes logs and metrics to Cassandra and pushes events to the dashboard over WebSockets. Cassandra tables are partitioned by `(service_id, day)` and clustered by time, newest first, which is ideal for append-only time series. If Cassandra fails mid-demo, the `ResilientStore` keeps everything running from an in-memory copy.

**Detector (`detector/detector.py`).** Learns each service's normal error rate and latency (median of the last 60 healthy seconds). Alerts when a value is above an absolute floor AND a multiple of normal (error rate > 20% and > 5x normal; latency > 500 ms and > 3x normal), for 2 samples in a row, so a single blip never triggers it. If orders looks bad only because payments is already broken, it is marked amber as a knock-on effect, not a new incident.

**Remediation (`remediation/remediator.py`).** The safety gate. Only `rollback` and `restart` are allowed; a rollback can only go to the previous version; anything else is rejected. Low-confidence decisions wait for Approve. It only reports success after 3 healthy samples in a row, never just because the action was sent.

### Akanksha's part

**Knowledge base (`knowledge_base/`).** 18 hand-written past incidents (`incidents.json`). Each is turned into a 256-number vector (`embed.py`) by feature hashing: every word and word pair is hashed into one of 256 slots. Similar descriptions share words, so their vectors point in similar directions; cosine similarity measures that (1 = identical, 0 = unrelated). Vectors are stored in Cassandra with a vector index, and `ORDER BY embedding ANN OF ?` returns the nearest ones. After each recovery a new incident is saved, so the system learns.

**Agent (`agent/diagnose.py`).** Four steps, each shown live on the dashboard: read the alert, gather evidence (logs + deploys), search past incidents, decide. The rule engine encodes standard SRE practice: errors right after a deploy means roll back; a dead process means restart; latency with full queues means restart. Agreement with the closest past incident raises confidence; disagreement lowers it. In LLM mode the same evidence goes to an LLM, and its JSON answer is validated (allowed action, correct rollback target, confidence 0 to 1) before use; anything invalid falls back to the rules.

**Dashboard (`dashboard/`).** One page, no build step. Opens a WebSocket to `/ws` and redraws as events arrive: the service map, live metrics with sparklines, the agent's reasoning step by step, logs, the healing timer and the incident history. Reconnects automatically and catches up with `/api/state`.

## 4. Demo script (about 3 minutes)

1. **Before you start:** `docker compose up`, open http://localhost:8000, wait until all three services are green and the badge says Cassandra 5.0. Run one practice incident, then refresh the page.
2. **Hook (15 s):** "When a service breaks at 3 AM, an engineer spends half an hour finding out why. We built a system that does it in seconds."
3. **Hand over control (15 s):** let the evaluator pick a service and press Bad deploy.
4. **Narrate as it happens (45 s):** point at the red node and the dashed arrow (failure spreading to orders), then read the agent steps aloud: the alert, the deploy it found, the matching past incident, the decision and confidence.
5. **The payoff (15 s):** the map turns green, the timer stops. "Healed in about 8 seconds, no human action."
6. **Second failure (30 s):** Crash on another service. Point out it chose restart this time, not rollback.
7. **Under the hood (45 s):** Cassandra data model and vector search; the safety gate; the incident history and the fact it learns.
8. **Backup:** if anything misbehaves, use "Reset service manually", or play the backup video.

## 5. Questions evaluators are likely to ask

**Why Cassandra and not MySQL or MongoDB?** Logs and metrics are write-heavy, append-only and read by time range. Cassandra is built for very high write throughput with no single master, and partitioning by `(service_id, day)` with time clustering makes "latest logs for this service" one cheap read. Cassandra 5.0 also has built-in vector search, so one database stores both the telemetry and the incident embeddings.

**What is vector search and why use it?** Text is converted into a list of numbers (a vector) so that similar meanings end up close together. To find similar past incidents we look for the nearest vectors, measured by cosine similarity. Keyword search would miss incidents described in different words.

**How do you stop the AI from doing something dangerous?** Three layers: the agent can only propose two actions; remediation independently validates every decision (allowed action, correct rollback target, known service); and anything below 70% confidence needs a human to approve. The LLM's output is never executed directly.

**What if the LLM is down or gives a wrong answer?** The answer is validated; if it fails validation or the API is unreachable, the rule engine decides instead. The demo runs fully offline in rule mode.

**How do you avoid false alarms?** An alert needs both an absolute threshold and a multiple of the learned baseline, sustained for 2 consecutive samples.

**How do you know it actually recovered?** Remediation waits for 3 consecutive healthy samples before reporting success. If that doesn't happen within 30 seconds it reports failure and escalates.

**orders also turned amber. Why didn't it get its own incident?** The detector knows orders depends on payments. While payments has an open incident, orders' symptoms are treated as a knock-on effect, so the agent fixes the actual cause.

**Are the services real?** They're simulated inside one process so the demo is reliable, but they produce the same signals real services would: metrics, logs, health checks, versioned deploys. Next step would be real containers controlled through the Docker API.

**How does it learn?** After every successful recovery, the incident's symptoms, root cause and fix are embedded and saved to the knowledge base, so a similar future incident gets a close match and higher confidence.

**What are the numbers?** See `tests/results.md`: detection in about 2 seconds, recovery in under 10, correct action in every test run.

**What would you do with more time?** Real containers, a neural embedding model, a 3-node Cassandra cluster, and integration with real alerting tools such as Prometheus.
