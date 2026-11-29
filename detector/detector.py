"""Anomaly detector: turns the metric stream into alerts (CONTRACTS.md section 3).

How it decides something is wrong:
1. It learns each service's normal behaviour (its baseline) from recent healthy samples:
   the median error rate and median latency of the last 60 seconds.
2. A sample is anomalous when it is far above that baseline, for example error rate
   above 20% AND more than 5x normal. Using both an absolute floor and a ratio avoids
   alerting on tiny services whose error rate jumps from 0.1% to 0.6%.
3. It must stay anomalous for 2 samples in a row, so one random blip never wakes anyone.
4. Health checks failing twice in a row means the service is down.

Root-cause correlation: orders depends on payments and login. If a dependency already
has an open alert, orders' symptoms are marked as a knock-on effect (amber), not a new
incident, so the agent works on the real cause.
"""
import itertools
import statistics
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import settings
from services.simulator import DEPENDENCIES, iso
from ingestion.store import parse_iso

_alert_ids = itertools.count(1)


class AnomalyDetector:
    def __init__(self, health_check, recent_events):
        self.health_check = health_check          # callable(service) -> bool
        self.recent_events = recent_events        # callable() -> list of deploy/restart events
        self.baseline_err = defaultdict(lambda: deque(maxlen=60))
        self.baseline_lat = defaultdict(lambda: deque(maxlen=60))
        self.streak = defaultdict(int)            # (service, metric) -> consecutive bad samples
        self.active: dict[str, dict] = {}         # service -> open alert
        self.last: dict[str, dict] = {}           # service -> last metric sample

    # ---------- baselines ----------
    def baseline(self, service: str) -> tuple[float, float]:
        err, lat = self.baseline_err[service], self.baseline_lat[service]
        return (statistics.median(err) if err else 0.01, statistics.median(lat) if lat else 110.0)

    # ---------- main entry ----------
    def evaluate(self, metrics: list[dict]) -> list[dict]:
        alerts = []
        for m in metrics:
            svc = m["service_id"]
            self.last[svc] = m
            finding = self._check(m)
            if finding is None:
                if svc not in self.active and m["error_rate"] is not None:
                    self.baseline_err[svc].append(m["error_rate"])
                    self.baseline_lat[svc].append(m["latency_ms"])
                continue
            if svc in self.active or self._dependency_has_alert(svc):
                continue  # already being handled, or a knock-on effect of another incident
            alert = self._make_alert(svc, *finding)
            self.active[svc] = alert
            alerts.append(alert)
        return alerts

    def _check(self, m: dict):
        svc = m["service_id"]
        base_err, base_lat = self.baseline(svc)
        checks = {
            "down": not self.health_check(svc),
            "error_rate": m["error_rate"] is not None
            and m["error_rate"] > max(settings.ERROR_RATE_MIN, settings.ERROR_RATE_FACTOR * base_err),
            "latency_ms": m["latency_ms"] is not None
            and m["latency_ms"] > max(settings.LATENCY_MIN_MS, settings.LATENCY_FACTOR * base_lat),
        }
        for metric, bad in checks.items():
            self.streak[(svc, metric)] = self.streak[(svc, metric)] + 1 if bad else 0
        for metric in ("down", "error_rate", "latency_ms"):  # most severe first
            if self.streak[(svc, metric)] >= settings.CONSECUTIVE_SAMPLES:
                if metric == "down":
                    return "down", True, None
                if metric == "error_rate":
                    return "error_rate", m["error_rate"], round(base_err, 4)
                return "latency_ms", m["latency_ms"], round(base_lat, 1)
        return None

    def _dependency_has_alert(self, svc: str) -> bool:
        return any(dep in self.active for dep in DEPENDENCIES[svc])

    def _make_alert(self, svc: str, metric: str, value, baseline) -> dict:
        if metric == "down":
            severity = "CRITICAL"
        elif metric == "error_rate":
            severity = "HIGH" if value >= 0.3 else "MEDIUM"
        else:
            severity = "HIGH" if value >= 1000 else "MEDIUM"
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        recent = [
            {k: e[k] for k in ("type", "service_id", "version", "previous_version", "timestamp", "rollback") if k in e}
            for e in self.recent_events()
            if e["service_id"] == svc and parse_iso(e["timestamp"]) >= cutoff
        ]
        return {
            "alert_id": f"a-{next(_alert_ids):04d}", "service_id": svc, "metric": metric,
            "value": value, "baseline": baseline, "severity": severity,
            "started_at": iso(), "recent_events": recent[::-1],
        }

    def resolve(self, svc: str) -> None:
        self.active.pop(svc, None)
        for metric in ("down", "error_rate", "latency_ms"):
            self.streak[(svc, metric)] = 0

    # ---------- dashboard health colour ----------
    def is_healthy_sample(self, m: dict) -> bool:
        base_err, base_lat = self.baseline(m["service_id"])
        return (
            self.health_check(m["service_id"])
            and m["error_rate"] is not None
            and m["error_rate"] <= max(settings.ERROR_RATE_MIN, settings.ERROR_RATE_FACTOR * base_err) / 2
            and m["latency_ms"] <= max(settings.LATENCY_MIN_MS, settings.LATENCY_FACTOR * base_lat)
        )

    def status(self, svc: str) -> str:
        m = self.last.get(svc)
        if svc in self.active or not self.health_check(svc):
            return "red"
        if m is None:
            return "green"
        if any(self.status(d) == "red" for d in DEPENDENCIES[svc]):
            return "amber"
        if m["error_rate"] is None or m["error_rate"] > 0.05 or m["latency_ms"] > 400:
            return "amber"
        return "green"
