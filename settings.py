"""Central configuration. Every value can be overridden with an environment variable."""
import os


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


# How often the simulated services report metrics (seconds).
TICK_SECONDS = _float("TICK_SECONDS", 1.0)

# Storage: if CASSANDRA_HOST is set we use Cassandra, otherwise an in-memory store.
CASSANDRA_HOST = os.getenv("CASSANDRA_HOST", "")
CASSANDRA_KEYSPACE = os.getenv("CASSANDRA_KEYSPACE", "sentinelops")
CASSANDRA_WAIT_SECONDS = _float("CASSANDRA_WAIT_SECONDS", 180)  # Cassandra can take a minute to boot

# Agent: with ANTHROPIC_API_KEY set the agent asks an LLM; otherwise it uses rules.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
AGENT_MODEL = os.getenv("AGENT_MODEL", "claude-haiku-5-5")
LLM_TIMEOUT_SECONDS = _float("LLM_TIMEOUT_SECONDS", 15)
EVIDENCE_WINDOW_SECONDS = _float("EVIDENCE_WINDOW_SECONDS", 15)  # how far back the agent reads logs
AGENT_STEP_DELAY = _float("AGENT_STEP_DELAY", 0.8)  # pause between agent steps so the demo is watchable

# Approval policy (CONTRACTS.md section 4).
CONFIDENCE_THRESHOLD = _float("CONFIDENCE_THRESHOLD", 0.70)
AUTO_APPROVED_ACTIONS = {
    a.strip() for a in os.getenv("AUTO_APPROVED_ACTIONS", "rollback,restart").split(",") if a.strip()
}

# Detector thresholds.
ERROR_RATE_MIN = _float("ERROR_RATE_MIN", 0.20)        # alert above 20% errors ...
ERROR_RATE_FACTOR = _float("ERROR_RATE_FACTOR", 5.0)   # ... and 5x the normal rate
LATENCY_MIN_MS = _float("LATENCY_MIN_MS", 500)         # alert above 500 ms ...
LATENCY_FACTOR = _float("LATENCY_FACTOR", 3.0)         # ... and 3x the normal latency
CONSECUTIVE_SAMPLES = int(os.getenv("CONSECUTIVE_SAMPLES", 2))  # ignore one-off blips

# Remediation: how many healthy samples in a row count as "recovered".
HEALTHY_SAMPLES_TO_RECOVER = int(os.getenv("HEALTHY_SAMPLES_TO_RECOVER", 3))
RECOVERY_TIMEOUT_SECONDS = _float("RECOVERY_TIMEOUT_SECONDS", 30)
