# SentinelOps: Self-Healing Incident Response Platform

An AI-powered platform that monitors microservices, detects failures within seconds, and identifies the root cause by matching the incident to similar past incidents using vector search. It explains its diagnosis in plain English and automatically recovers the system through safe actions like rollback or restart.

**Break any service from the dashboard and watch it heal itself, usually in under 10 seconds, with no human action.**

![SentinelOps dashboard after healing a bad deploy](docs/dashboard.png)

Team Codettes (Team 5): Prarthana M V, Akanksha Pai

## The loop

```mermaid
flowchart LR
    C[Chaos panel] -->|crash / bad deploy / flood| S[Mock services<br/>login · orders · payments]
    S -->|logs + metrics every second| I[Ingestion]
    I --> DB[(Cassandra 5.0<br/>time series + vector index)]
    I --> D[Anomaly detector]
    D -->|alert| A[Diagnosis agent]
    DB -->|recent logs + similar past incidents| A
    A -->|decision: rollback or restart| R[Remediation]
    R -->|validated fix| S
    R -->|health checks pass| L[Learn: save incident]
    L --> DB
    I & A & R -->|WebSocket events| UI[Live dashboard]
```

1. **Detect.** Each service reports error rate, latency and request count every second. The detector learns each service's normal baseline and alerts when a metric is far above it for two samples in a row, or when health checks fail.
2. **Diagnose.** The agent reads the last 15 seconds of logs and recent deploys, searches past incidents by vector similarity, and decides the root cause and the fix, with a confidence score and a plain-English explanation.
3. **Fix safely.** Only `rollback` (to the previous version) and `restart` exist. Remediation validates every decision; low-confidence decisions wait for a human to press Approve.
4. **Verify and learn.** Success is reported only after 3 healthy health checks in a row. Every resolved incident is saved to the knowledge base, so the next similar one is matched faster.

## Run it

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) running.

```bash
git clone https://github.com/Chip-munk276/SentinelOps.git
cd SentinelOps
docker compose up --build
```

Wait for `Application startup complete` (the first start takes 2 to 4 minutes while Cassandra boots), then open **http://localhost:8000**.

Pick a service in the chaos panel, press **Crash**, **Bad deploy** or **Traffic flood**, and watch the agent work.

Stop with `Ctrl+C`, then `docker compose down`. Add `-v` to also delete the stored data.

### Without Docker (quick local run, in-memory storage)

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
uvicorn main:app --port 8000
```

### Optional: LLM mode

By default the agent uses a rule engine, so the demo needs no internet and no API key. To let an LLM make the diagnosis, copy `.env.example` to `.env`, set `ANTHROPIC_API_KEY`, and restart. The LLM's answer is validated against the contract; if it is invalid or the API is unreachable, the agent falls back to the rules automatically.

## Results

Measured with `python scripts/run_tests.py --runs 2`: every failure type injected into every service, twice. Full table in [tests/results.md](tests/results.md).

| Metric | Result | Target |
| --- | --- | --- |
| Recovered automatically | 18/18 | all |
| Correct action chosen | 18/18 (100%) | at least 90% |
| Mean time to detect | 1.5 s | under 5 s |
| Mean time to recover | 8.9 s | under 60 s |
| Slowest recovery | 9.0 s | under 60 s |

Measured on the in-memory store; Cassandra writes are asynchronous and do not sit on the detection path.

## Tech stack

| Layer | Technology | Why |
| --- | --- | --- |
| Backend | Python, FastAPI, asyncio | One event loop runs ingestion, detection, the agent and remediation concurrently |
| Database | Apache Cassandra 5.0 | Write-heavy, append-only time series; built-in vector search for incidents |
| Vector search | Cassandra Storage-Attached Index (`ANN OF`) | Finds similar past incidents without a separate vector database |
| Agent | Rule engine + optional LLM (Anthropic API) | Works offline; LLM output is validated before it is trusted |
| Live updates | WebSockets | Pushes every log, metric and agent step to the dashboard as it happens |
| Dashboard | HTML, CSS, JavaScript (no build step) | Loads instantly; nothing to compile on demo day |
| DevOps | Docker Compose, pytest | One-command setup, automated tests |

### Cassandra data model

| Table | Partition key | Clustering | Purpose |
| --- | --- | --- | --- |
| `service_logs` | `(service_id, day)` | `ts DESC, event_id` | Log events, newest first |
| `service_metrics` | `(service_id, day)` | `ts DESC` | One metric sample per service per second |
| `incident_history` | `bucket` | `started_at DESC` | Every incident and its outcome |
| `incident_kb` | `incident_id` | | Past incidents with a `vector<float, 256>` embedding and an ANN index |

Partitioning by service and day keeps each partition bounded and makes "latest logs for this service" a single-partition read. Logs and metrics expire after 7 days.

## Project structure

| Folder | What it does | Owner |
| --- | --- | --- |
| `services/` | Three simulated microservices and failure injection | Prarthana |
| `ingestion/` | Storage (Cassandra or memory) and the WebSocket event bus | Prarthana |
| `detector/` | Baselines and anomaly detection | Prarthana |
| `remediation/` | Validation, rollback/restart, health-check verification | Prarthana |
| `agent/` | Diagnosis agent (rules + LLM) | Akanksha |
| `knowledge_base/` | Past incidents, embeddings, similarity search | Akanksha |
| `dashboard/` | Live dashboard | Akanksha |
| `main.py` | Wires everything together and serves the API | Both |
| `CONTRACTS.md` | Exact data formats between components | Both |

## Tests

```bash
python -m pytest -q                       # 16 unit tests
python scripts/run_tests.py --runs 2      # end-to-end, with the app running
```

## Limitations and next steps

- The three services are simulated inside one process, so failures are realistic in their symptoms but not real crashes. Next step: run each service in its own container and use the Docker API for rollback and restart.
- Embeddings use feature hashing (fast, offline). A neural embedding model would match differently-worded incidents better; it plugs into the same 256-dimension vector column.
- Single-node Cassandra. A production setup would use 3 nodes with replication factor 3.
