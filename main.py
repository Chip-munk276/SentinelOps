"""SentinelOps backend: wires every component together and serves the dashboard.

Every TICK_SECONDS:
  services report metrics + logs -> stored (Cassandra) and streamed to the dashboard
  -> anomaly detector checks them -> any new alert goes to the diagnosis agent
  -> the agent's decision goes to remediation -> the fix is applied and verified.

Run:  uvicorn main:app --port 8000      then open http://localhost:8000
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import settings
from agent.diagnose import DiagnosisAgent
from detector.detector import AnomalyDetector
from ingestion.bus import EventBus
from ingestion.store import make_store
from knowledge_base.kb import KnowledgeBase
from remediation.remediator import Remediator
from services.simulator import FAILURES, SERVICES, ServiceSimulator, iso

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
log = logging.getLogger("main")
DASHBOARD = Path(__file__).parent / "dashboard"


class App:
    """Holds the running system so the API endpoints can reach it."""

    async def start(self) -> None:
        self.store = await asyncio.to_thread(make_store, settings.CASSANDRA_HOST, settings.CASSANDRA_KEYSPACE)
        self.kb = KnowledgeBase(self.store)
        loaded = await self.kb.load()
        log.info("Storage: %s, knowledge base: %d past incidents", self.store.name, loaded)
        self.bus = EventBus()
        self.sim = ServiceSimulator()
        self.detector = AnomalyDetector(self.sim.health, lambda: self.sim.events)
        self.agent = DiagnosisAgent(self.store, self.kb, self.emit_step)
        self.remediator = Remediator(self.sim, self.detector, self.bus, self.store, self.kb, self.ingest_logs)
        self.statuses = {s: "green" for s in SERVICES}
        self.task = asyncio.create_task(self.loop())

    async def stop(self) -> None:
        self.task.cancel()

    # ---------- ingestion ----------
    async def ingest_logs(self, logs: list[dict]) -> None:
        for e in logs:
            await self.store.write_log(e)
            await self.bus.publish({"type": "log", "service_id": e["service_id"], "level": e["level"],
                                    "message": e["message"], "time": e["timestamp"]})

    async def emit_step(self, alert: dict, step: str, message: str) -> None:
        await self.bus.publish({"type": "agent_step", "alert_id": alert["alert_id"],
                                "service_id": alert["service_id"], "step": step, "message": message})

    # ---------- main loop ----------
    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("tick failed")
            await asyncio.sleep(settings.TICK_SECONDS)

    async def tick(self) -> None:
        metrics, logs = self.sim.tick()
        for m in metrics:
            await self.store.write_metric(m)
        await self.ingest_logs(logs)
        alerts = self.detector.evaluate(metrics)

        for m in metrics:
            svc = m["service_id"]
            status = self.detector.status(svc)
            await self.bus.publish({"type": "metric", **m, "status": status,
                                    "version": self.sim.services[svc].version, "up": self.sim.health(svc)})
            if status != self.statuses[svc]:
                self.statuses[svc] = status
                await self.bus.publish({"type": "status", "service_id": svc, "status": status,
                                        "message": self.status_message(m, status)})
        for alert in alerts:
            log.info("ALERT %s", alert)
            asyncio.create_task(self.handle_alert(alert))

    @staticmethod
    def status_message(m: dict, status: str) -> str:
        if m["error_rate"] is None:
            return "Down: health checks failing"
        if status == "green":
            return "Healthy"
        return f"Error rate {m['error_rate']:.0%}, latency {m['latency_ms']:.0f} ms"

    async def handle_alert(self, alert: dict) -> None:
        try:
            decision, failure_type, evidence = await self.agent.diagnose(alert)
            await self.remediator.handle(alert, decision, failure_type, evidence)
        except Exception:
            log.exception("incident handling failed for %s", alert["alert_id"])


system = App()


@asynccontextmanager
async def lifespan(_: FastAPI):
    await system.start()
    yield
    await system.stop()


app = FastAPI(title="SentinelOps", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=DASHBOARD), name="static")


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


@app.get("/")
async def index():
    return FileResponse(DASHBOARD / "index.html")


@app.get("/api/state")
async def state():
    """Everything a (re)connecting dashboard needs to draw the current picture."""
    services = {}
    for name, svc in system.sim.services.items():
        services[name] = {"status": system.statuses[name], "version": svc.version, "up": svc.up,
                          "last": system.detector.last.get(name)}
    return {
        "services": services,
        "events": list(system.bus.recent),
        "pending": [{"alert_id": k, "decision": v["decision"]} for k, v in system.remediator.pending.items()],
        "agent_mode": system.agent.mode,
        "model": settings.AGENT_MODEL if system.agent.mode == "llm" else None,
        "storage": system.store.name,
        "kb_size": await system.store.kb_count(),
    }


@app.get("/api/incidents")
async def incidents():
    return await system.store.list_incidents(20)


@app.post("/chaos/{service_id}/{failure}")
async def chaos(service_id: str, failure: str):
    if service_id not in SERVICES:
        return error(404, f"unknown service '{service_id}'")
    if failure == "recover":
        return await recover(service_id)
    if failure not in FAILURES:
        return error(400, f"unknown failure '{failure}', use one of {list(FAILURES)}")
    result = system.sim.inject(service_id, failure)
    system.remediator.chaos_at[service_id] = time.time()
    await system.ingest_logs(result["logs"])
    return {"ok": True, "status": "accepted", "service_id": service_id, "failure": failure, "injected_at": iso()}


async def recover(service_id: str):
    """Demo reset: undo injected failures and wait for the service to be healthy again."""
    system.sim.recover_all_chaos(service_id)
    for alert_id, case in list(system.remediator.pending.items()):
        if case["alert"]["service_id"] == service_id:
            system.remediator.pending.pop(alert_id)
    system.detector.resolve(service_id)
    system.remediator.chaos_at.pop(service_id, None)
    for _ in range(int(10 / settings.TICK_SECONDS)):
        await asyncio.sleep(settings.TICK_SECONDS)
        m = system.detector.last.get(service_id)
        if m and system.detector.is_healthy_sample(m):
            return {"ok": True, "status": "recovered", "service_id": service_id}
    return error(503, f"{service_id} did not become healthy")


@app.post("/approve/{alert_id}")
async def approve(alert_id: str):
    if await system.remediator.approve(alert_id):
        return {"ok": True, "alert_id": alert_id, "status": "approved"}
    return error(404, f"no pending action for {alert_id}")


@app.post("/reject/{alert_id}")
async def reject(alert_id: str):
    if await system.remediator.reject(alert_id):
        return {"ok": True, "alert_id": alert_id, "status": "rejected"}
    return error(404, f"no pending action for {alert_id}")


@app.post("/diagnose")
async def diagnose(alert: dict):
    """Contract endpoint: send an anomaly alert, get the agent's decision back (nothing is executed)."""
    decision, failure_type, _ = await system.agent.diagnose(alert)
    return {**decision, "failure_type": failure_type}


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await system.bus.connect(websocket)
    try:
        while True:
            await websocket.receive_text()   # we only push; this keeps the connection open
    except WebSocketDisconnect:
        system.bus.disconnect(websocket)
