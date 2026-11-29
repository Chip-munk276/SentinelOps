"""Storage for logs, metrics, incident history and the incident knowledge base.

Two interchangeable stores share one interface:
- CassandraStore: Apache Cassandra 5.0, used when CASSANDRA_HOST is set (Docker setup).
- MemoryStore: plain Python lists, used for quick local runs and tests.

Cassandra data model (why it fits this workload):
- service_logs / service_metrics are append-only time series. The partition key
  (service_id, day) keeps one service's day of data together and stops any partition
  growing forever; the clustering key ts DESC means "latest first" reads are cheap.
- incident_kb stores each past incident with a vector<float, 256> embedding and a
  Storage-Attached Index, so similar incidents are found with Cassandra 5.0's
  built-in vector search (ORDER BY embedding ANN OF ...). No separate vector database.
"""
import asyncio
import json
import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import settings

log = logging.getLogger("store")

EMBEDDING_DIM = 256


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class MemoryStore:
    name = "memory"

    def __init__(self):
        self.logs: deque[dict] = deque(maxlen=20000)
        self.metrics: deque[dict] = deque(maxlen=20000)
        self.history: list[dict] = []
        self.kb: dict[str, tuple[dict, list[float]]] = {}

    async def write_log(self, event: dict) -> None:
        self.logs.append(event)

    async def write_metric(self, sample: dict) -> None:
        self.metrics.append(sample)

    async def recent_logs(self, service_id: str, seconds: float, limit: int = 50) -> list[dict]:
        since = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        rows = [e for e in self.logs if e["service_id"] == service_id and parse_iso(e["timestamp"]) >= since]
        return rows[-limit:][::-1]

    async def save_incident(self, record: dict) -> None:
        self.history.append(record)

    async def list_incidents(self, limit: int = 20) -> list[dict]:
        return sorted(self.history, key=lambda r: r["started_at"], reverse=True)[:limit]

    async def kb_upsert(self, incident: dict, embedding: list[float]) -> None:
        self.kb[incident["incident_id"]] = (incident, embedding)

    async def kb_search(self, embedding: list[float], k: int = 3) -> list[tuple[dict, float]]:
        scored = [(inc, cosine(embedding, emb)) for inc, emb in self.kb.values()]
        return sorted(scored, key=lambda x: x[1], reverse=True)[:k]

    async def kb_count(self) -> int:
        return len(self.kb)


class CassandraStore:
    name = "cassandra"

    def __init__(self, session, keyspace: str):
        self.s = session
        self.ks = keyspace
        self._prepare()

    # ---------- setup ----------
    @classmethod
    def connect(cls, host: str, keyspace: str, wait_seconds: float = 180) -> "CassandraStore":
        from cassandra.cluster import Cluster
        from cassandra.policies import DCAwareRoundRobinPolicy, TokenAwarePolicy

        deadline = time.time() + wait_seconds
        last_error = None
        while time.time() < deadline:
            try:
                cluster = Cluster([host], connect_timeout=10,
                                  load_balancing_policy=TokenAwarePolicy(DCAwareRoundRobinPolicy()))
                session = cluster.connect()
                cls._create_schema(session, keyspace)
                session.set_keyspace(keyspace)
                log.info("Connected to Cassandra at %s", host)
                return cls(session, keyspace)
            except Exception as exc:  # Cassandra takes a while to boot
                last_error = exc
                log.info("Waiting for Cassandra (%s)...", type(exc).__name__)
                time.sleep(5)
        raise RuntimeError(f"Cassandra not reachable: {last_error}")

    @staticmethod
    def _create_schema(s, ks: str) -> None:
        s.execute(
            f"CREATE KEYSPACE IF NOT EXISTS {ks} WITH replication = "
            "{'class': 'SimpleStrategy', 'replication_factor': 1}"
        )
        s.execute(f"""
            CREATE TABLE IF NOT EXISTS {ks}.service_logs (
                service_id text, day text, ts timestamp, event_id text,
                level text, message text,
                PRIMARY KEY ((service_id, day), ts, event_id)
            ) WITH CLUSTERING ORDER BY (ts DESC, event_id ASC)
              AND default_time_to_live = 604800""")
        s.execute(f"""
            CREATE TABLE IF NOT EXISTS {ks}.service_metrics (
                service_id text, day text, ts timestamp,
                error_rate double, latency_ms double, request_count int,
                PRIMARY KEY ((service_id, day), ts)
            ) WITH CLUSTERING ORDER BY (ts DESC)
              AND default_time_to_live = 604800""")
        s.execute(f"""
            CREATE TABLE IF NOT EXISTS {ks}.incident_history (
                bucket text, started_at timestamp, alert_id text, record text,
                PRIMARY KEY (bucket, started_at, alert_id)
            ) WITH CLUSTERING ORDER BY (started_at DESC, alert_id ASC)""")
        s.execute(f"""
            CREATE TABLE IF NOT EXISTS {ks}.incident_kb (
                incident_id text PRIMARY KEY, body text,
                embedding vector<float, {EMBEDDING_DIM}>
            )""")
        s.execute(
            f"CREATE CUSTOM INDEX IF NOT EXISTS incident_kb_ann ON {ks}.incident_kb (embedding) "
            "USING 'StorageAttachedIndex' WITH OPTIONS = {'similarity_function': 'cosine'}"
        )

    def _prepare(self) -> None:
        p = self.s.prepare
        self.q_log = p("INSERT INTO service_logs (service_id, day, ts, event_id, level, message) VALUES (?,?,?,?,?,?)")
        self.q_metric = p(
            "INSERT INTO service_metrics (service_id, day, ts, error_rate, latency_ms, request_count) VALUES (?,?,?,?,?,?)"
        )
        self.q_recent = p(
            "SELECT ts, event_id, level, message FROM service_logs WHERE service_id=? AND day=? AND ts>=? LIMIT ?"
        )
        self.q_hist_add = p("INSERT INTO incident_history (bucket, started_at, alert_id, record) VALUES ('all',?,?,?)")
        self.q_hist_list = p("SELECT record FROM incident_history WHERE bucket='all' LIMIT ?")
        self.q_kb_add = p("INSERT INTO incident_kb (incident_id, body, embedding) VALUES (?,?,?)")
        self.q_kb_search = p("SELECT body, embedding FROM incident_kb ORDER BY embedding ANN OF ? LIMIT ?")
        self.q_kb_count = p("SELECT count(*) FROM incident_kb")

    # ---------- writes (fire-and-forget, so ingestion never blocks) ----------
    @staticmethod
    def _on_write_error(exc) -> None:
        log.warning("Cassandra write failed: %s", exc)

    def _write(self, stmt, values) -> None:
        self.s.execute_async(stmt, values).add_errback(self._on_write_error)

    async def write_log(self, e: dict) -> None:
        ts = parse_iso(e["timestamp"])
        self._write(self.q_log, (e["service_id"], ts.strftime("%Y-%m-%d"), ts, e["event_id"], e["level"], e["message"]))

    async def write_metric(self, m: dict) -> None:
        ts = parse_iso(m["timestamp"])
        self._write(self.q_metric,
                    (m["service_id"], ts.strftime("%Y-%m-%d"), ts, m["error_rate"], m["latency_ms"], m["request_count"]))

    async def save_incident(self, r: dict) -> None:
        await asyncio.to_thread(self.s.execute, self.q_hist_add, (parse_iso(r["started_at"]), r["alert_id"], json.dumps(r)))

    async def kb_upsert(self, incident: dict, embedding: list[float]) -> None:
        await asyncio.to_thread(self.s.execute, self.q_kb_add, (incident["incident_id"], json.dumps(incident), embedding))

    # ---------- reads ----------
    async def recent_logs(self, service_id: str, seconds: float, limit: int = 50) -> list[dict]:
        since = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        days = sorted({since.strftime("%Y-%m-%d"), datetime.now(timezone.utc).strftime("%Y-%m-%d")}, reverse=True)
        out: list[dict] = []
        for day in days:
            rows = await asyncio.to_thread(self.s.execute, self.q_recent, (service_id, day, since, limit))
            for r in rows:
                out.append({
                    "event_id": r.event_id, "service_id": service_id, "level": r.level, "message": r.message,
                    "timestamp": r.ts.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
                })
        return out[:limit]

    async def list_incidents(self, limit: int = 20) -> list[dict]:
        rows = await asyncio.to_thread(self.s.execute, self.q_hist_list, (limit,))
        return [json.loads(r.record) for r in rows]

    async def kb_search(self, embedding: list[float], k: int = 3) -> list[tuple[dict, float]]:
        # Cassandra finds the k nearest vectors with its ANN index; we compute the exact
        # cosine score for those k in Python so the number is easy to explain.
        rows = await asyncio.to_thread(self.s.execute, self.q_kb_search, (embedding, k))
        return [(json.loads(r.body), cosine(embedding, list(r.embedding))) for r in rows]

    async def kb_count(self) -> int:
        rows = await asyncio.to_thread(self.s.execute, self.q_kb_count)
        return rows.one()[0]


class ResilientStore:
    """Cassandra first, memory as a safety net (graceful degradation).

    Every write goes to both. Reads come from Cassandra; if a read ever fails, the system
    keeps running from the in-memory copy instead of stopping mid-incident, and the
    dashboard shows the storage as degraded.
    """

    def __init__(self, primary: CassandraStore):
        self.primary, self.shadow = primary, MemoryStore()
        self.degraded = False

    @property
    def name(self) -> str:
        return "cassandra-degraded" if self.degraded else "cassandra"

    async def _both(self, method: str, *args) -> None:
        await getattr(self.shadow, method)(*args)
        try:
            await getattr(self.primary, method)(*args)
        except Exception as exc:
            self._fail(method, exc)

    async def _read(self, method: str, *args):
        try:
            return await getattr(self.primary, method)(*args)
        except Exception as exc:
            self._fail(method, exc)
            return await getattr(self.shadow, method)(*args)

    def _fail(self, method: str, exc: Exception) -> None:
        if not self.degraded:
            log.warning("Cassandra %s failed (%s); continuing from the in-memory copy", method, exc)
        self.degraded = True

    async def write_log(self, e): await self._both("write_log", e)
    async def write_metric(self, m): await self._both("write_metric", m)
    async def save_incident(self, r): await self._both("save_incident", r)
    async def kb_upsert(self, inc, emb): await self._both("kb_upsert", inc, emb)
    async def recent_logs(self, service_id, seconds, limit=50):
        return await self._read("recent_logs", service_id, seconds, limit)
    async def list_incidents(self, limit=20): return await self._read("list_incidents", limit)
    async def kb_search(self, emb, k=3): return await self._read("kb_search", emb, k)
    async def kb_count(self): return await self._read("kb_count")


def make_store(host: str, keyspace: str):
    if not host:
        log.info("CASSANDRA_HOST not set: using in-memory store")
        return MemoryStore()
    try:
        return ResilientStore(CassandraStore.connect(host, keyspace, settings.CASSANDRA_WAIT_SECONDS))
    except Exception as exc:
        log.warning("Falling back to in-memory store: %s", exc)
        return MemoryStore()
