"""Three mock microservices: login, orders, payments.

Each service simulates its own traffic once per tick and reports what an
instrumented production service would: a metric sample (CONTRACTS.md section 2),
log events (section 1) and a health check.

Failures that the chaos panel can inject:
- crash       the process dies: health checks fail and no traffic is served
- bad_deploy  a new version with a bug is deployed: ~40% of requests fail
- flood       a traffic spike overloads the service: latency climbs above 1 s

Fixes the remediation component can apply:
- rollback    redeploy the previous version
- restart     restart the process (clears a crash or an overloaded request queue)

orders depends on payments and login, so problems there spill into orders.
"""
import itertools
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone

SERVICES = ("login", "orders", "payments")
FAILURES = ("crash", "bad_deploy", "flood")
DEPENDENCIES = {"orders": ("payments", "login"), "login": (), "payments": ()}

_event_ids = itertools.count(1)


def iso(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# Realistic log lines for each failure mode, so the agent has real evidence to read.
ERROR_MESSAGES = {
    "login": {
        "bad_deploy": ["NullPointerException in TokenValidator.verify", "JWT signing key not found in config",
                       "500 Internal Server Error on POST /login"],
        "flood": ["Request queue depth {q} exceeds limit 1000", "Session store connection pool exhausted",
                  "Upstream timeout after 3000 ms"],
    },
    "orders": {
        "bad_deploy": ["Schema mismatch: column 'discount_code' missing", "500 Internal Server Error on POST /orders",
                       "TypeError: cannot read property 'items' of undefined"],
        "flood": ["Request queue depth {q} exceeds limit 1000", "Thread pool saturated (200/200 busy)",
                  "Upstream timeout after 3000 ms"],
        "dependency": ["Payment call failed: upstream returned 500", "Login token check failed: upstream unavailable"],
    },
    "payments": {
        "bad_deploy": ["Charge failed: invalid merchant config in release", "500 Internal Server Error on POST /charge",
                       "KeyError: 'currency' in ChargeRequest"],
        "flood": ["Request queue depth {q} exceeds limit 1000", "DB connection pool exhausted (50/50)",
                  "Upstream timeout after 3000 ms"],
    },
}


@dataclass
class Service:
    name: str
    versions: list[str]                    # deployment history, last item = running version
    bad_versions: set[str] = field(default_factory=set)
    up: bool = True
    flooded: bool = False
    last_error_rate: float = 0.0
    last_latency: float = 100.0

    @property
    def version(self) -> str:
        return self.versions[-1]

    @property
    def previous_version(self) -> str | None:
        return self.versions[-2] if len(self.versions) > 1 else None

    def next_version(self) -> str:
        major, minor, _ = self.version.lstrip("v").split(".")
        highest = max(int(v.rsplit(".", 1)[1]) for v in self.versions)
        return f"v{major}.{minor}.{highest + 1}"


class ServiceSimulator:
    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)
        self.services = {
            "login": Service("login", ["v2.0.0", "v2.0.1"]),
            "orders": Service("orders", ["v3.1.0", "v3.1.1"]),
            "payments": Service("payments", ["v1.4.0", "v1.4.1"]),
        }
        # Deploy / restart history (what a real CI/CD system or orchestrator records).
        self.events: list[dict] = []

    # ---------- health ----------
    def health(self, name: str) -> bool:
        return self.services[name].up

    # ---------- chaos (CONTRACTS.md section 7) ----------
    def inject(self, name: str, failure: str) -> dict:
        svc = self.services[name]
        logs = []
        if failure == "crash":
            svc.up = False
            logs.append(self._log(name, "ERROR", "Process exited with code 137 (OOMKilled)"))
        elif failure == "bad_deploy":
            new = svc.next_version()
            prev = svc.version
            svc.versions.append(new)
            svc.bad_versions.add(new)
            self.events.append({"type": "deploy", "service_id": name, "version": new,
                                "previous_version": prev, "timestamp": iso()})
            logs.append(self._log(name, "INFO", f"Deployed {new} (previous {prev})"))
        elif failure == "flood":
            svc.flooded = True
            logs.append(self._log(name, "WARN", "Incoming traffic up 8x in the last 10 s"))
        return {"logs": logs}

    def recover_all_chaos(self, name: str) -> None:
        """Demo reset: undo every injected failure on one service."""
        svc = self.services[name]
        svc.up, svc.flooded = True, False
        while svc.version in svc.bad_versions and svc.previous_version:
            svc.versions.append(svc.previous_version)

    # ---------- remediation actions ----------
    def rollback(self, name: str, target_version: str) -> dict:
        svc = self.services[name]
        current = svc.version
        svc.versions.append(target_version)
        self.events.append({"type": "deploy", "service_id": name, "version": target_version,
                            "previous_version": current, "timestamp": iso(), "rollback": True})
        return self._log(name, "INFO", f"Rolled back {current} -> {target_version}")

    def restart(self, name: str) -> dict:
        svc = self.services[name]
        svc.up, svc.flooded = True, False
        self.events.append({"type": "restart", "service_id": name, "version": svc.version,
                            "previous_version": None, "timestamp": iso()})
        return self._log(name, "INFO", f"Service restarted ({svc.version}); request queue cleared")

    # ---------- one tick of simulated traffic ----------
    def tick(self) -> tuple[list[dict], list[dict]]:
        now = iso()
        metrics, logs = [], []
        for name in SERVICES:  # payments/login first would be nicer, but deps use last tick's values
            m, lg = self._simulate(self.services[name], now)
            metrics.append(m)
            logs.extend(lg)
        return metrics, logs

    def _simulate(self, svc: Service, now: str) -> tuple[dict, list[dict]]:
        r = self.rng
        logs: list[dict] = []
        if not svc.up:
            svc.last_error_rate, svc.last_latency = 1.0, 0.0
            if r.random() < 0.5:
                logs.append(self._log(svc.name, "ERROR", "Health check failed: connection refused", now))
            return {"service_id": svc.name, "timestamp": now, "error_rate": None,
                    "latency_ms": None, "request_count": 0}, logs

        requests = r.randint(90, 130)
        error_rate = r.uniform(0.0, 0.02)
        latency = r.uniform(80, 140)
        mode = None
        if svc.version in svc.bad_versions:
            error_rate, mode = r.uniform(0.35, 0.5), "bad_deploy"
        if svc.flooded:
            requests = r.randint(700, 950)
            latency = r.uniform(1100, 1700)
            error_rate = max(error_rate, r.uniform(0.04, 0.09))
            mode = mode or "flood"

        # Dependency spill-over: orders suffers when payments or login are unhealthy.
        dep_hit = 0.0
        for dep in DEPENDENCIES[svc.name]:
            d = self.services[dep]
            if not d.up:
                dep_hit = max(dep_hit, 0.12)
            else:
                dep_hit = max(dep_hit, d.last_error_rate * 0.3)
                if d.last_latency > 500:
                    latency += d.last_latency * 0.25
        if dep_hit > 0.03:
            error_rate = min(1.0, error_rate + dep_hit)
            if r.random() < 0.6:
                logs.append(self._log(svc.name, "WARN", r.choice(ERROR_MESSAGES["orders"]["dependency"]), now))

        if mode:
            for _ in range(r.randint(1, 3)):
                msg = r.choice(ERROR_MESSAGES[svc.name][mode]).format(q=r.randint(1200, 6000))
                logs.append(self._log(svc.name, "ERROR", msg, now))
        elif r.random() < 0.15:
            logs.append(self._log(svc.name, "INFO", f"Handled {requests} requests, p50 {latency:.0f} ms", now))

        svc.last_error_rate, svc.last_latency = error_rate, latency
        return {"service_id": svc.name, "timestamp": now, "error_rate": round(error_rate, 4),
                "latency_ms": round(latency, 1), "request_count": requests}, logs

    def _log(self, service: str, level: str, message: str, ts: str | None = None) -> dict:
        return {"event_id": f"log-{next(_event_ids):06d}", "service_id": service,
                "timestamp": ts or iso(), "level": level, "message": message}
