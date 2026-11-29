"""Remediation: validates the agent's decision, applies the fix, and confirms recovery.

Safety rules (CONTRACTS.md sections 4 and 5):
- Only "rollback" and "restart" exist. Anything else is rejected.
- A rollback may only go to the version that was running before the latest deploy.
- needs_approval=True means nothing happens until a human presses Approve.
- "success" is reported only after the service passes several health checks in a row,
  never just because an action was sent.
"""
import asyncio
import logging
import time

import settings
from ingestion.store import parse_iso
from services.simulator import SERVICES, iso

log = logging.getLogger("remediation")


class Remediator:
    def __init__(self, sim, detector, bus, store, kb, ingest_logs):
        self.sim, self.detector, self.bus, self.store, self.kb = sim, detector, bus, store, kb
        self.ingest_logs = ingest_logs          # async callable(list[log]) to record our own actions
        self.pending: dict[str, dict] = {}      # alert_id -> case awaiting approval
        self.chaos_at: dict[str, float] = {}    # service -> when the last failure was injected (demo timing)

    # ---------- validation ----------
    def validate(self, d: dict) -> str | None:
        if d["service_id"] not in SERVICES:
            return f"unknown service {d['service_id']}"
        if d["action"] not in ("rollback", "restart"):
            return f"action {d['action']} is not permitted"
        if d["action"] == "rollback":
            prev = self.sim.services[d["service_id"]].previous_version
            if d.get("target_version") != prev:
                return f"rollback target {d.get('target_version')} is not the previous version {prev}"
        return None

    # ---------- entry point from the agent ----------
    async def handle(self, alert: dict, decision: dict, failure_type: str, evidence: str) -> None:
        case = {"alert": alert, "decision": decision, "failure_type": failure_type, "evidence": evidence}
        problem = self.validate(decision)
        if problem:
            await self._action_event(decision, "failed", f"Rejected: {problem}")
            await self._save(case, "failed", note=problem)
            return
        if decision["needs_approval"]:
            self.pending[alert["alert_id"]] = case
            if decision["action"] not in settings.AUTO_APPROVED_ACTIONS:
                why = f"{decision['action']} is not set to run automatically"
            else:
                why = (f"confidence {decision['confidence']:.0%} is below the "
                       f"{settings.CONFIDENCE_THRESHOLD:.0%} threshold")
            await self._action_event(decision, "pending_approval",
                                     f"{decision['action'].capitalize()} needs approval: {why}. {decision['explanation']}")
            return
        await self.execute(case)

    async def approve(self, alert_id: str) -> bool:
        case = self.pending.pop(alert_id, None)
        if not case:
            return False
        asyncio.create_task(self.execute(case, approved_by_human=True))
        return True

    async def reject(self, alert_id: str) -> bool:
        case = self.pending.pop(alert_id, None)
        if not case:
            return False
        await self._action_event(case["decision"], "failed", "Rejected by operator; manual fix needed")
        await self._save(case, "rejected")
        return True

    # ---------- doing the fix ----------
    async def execute(self, case: dict, approved_by_human: bool = False) -> None:
        d = case["decision"]
        svc = d["service_id"]
        await self._action_event(d, "started", f"{'Approved. ' if approved_by_human else ''}Executing {d['action']}"
                                 f"{' to ' + d['target_version'] if d['target_version'] else ''}")
        await asyncio.sleep(2 * settings.TICK_SECONDS)   # an action takes a moment, like a real redeploy
        entry = self.sim.rollback(svc, d["target_version"]) if d["action"] == "rollback" else self.sim.restart(svc)
        await self.ingest_logs([entry])

        if await self._wait_until_healthy(svc):
            self.detector.resolve(svc)
            result = {"alert_id": d["alert_id"], "service_id": svc, "action": d["action"], "status": "success",
                      "target_version": d["target_version"],
                      "message": f"{d['action'].capitalize()} completed; health checks passed.", "timestamp": iso()}
            await self._action_event(d, "success", result["message"])
            record = await self._save(case, "success")
            learned = await self.kb.learn(case["alert"], d, case["failure_type"],
                                          record.get("recover_s") or 0, case["evidence"])
            await self.bus.publish({
                "type": "recovered", "alert_id": d["alert_id"], "service_id": svc, "status": "green",
                "message": f"Health checks passed. Recovered in {record['recover_s']} s. "
                           f"Saved as {learned['incident_id']} for next time.",
                "recover_s": record["recover_s"], "detect_s": record["detect_s"],
                "approved_by_human": approved_by_human,
            })
        else:
            await self._action_event(d, "failed", "Service did not become healthy within "
                                                  f"{settings.RECOVERY_TIMEOUT_SECONDS:.0f} s; escalate to a human")
            await self._save(case, "failed", note="health checks did not pass")

    async def _wait_until_healthy(self, svc: str) -> bool:
        deadline = time.monotonic() + settings.RECOVERY_TIMEOUT_SECONDS
        streak, seen = 0, None
        while time.monotonic() < deadline:
            await asyncio.sleep(settings.TICK_SECONDS / 2)
            m = self.detector.last.get(svc)
            if not m or m["timestamp"] == seen:
                continue
            seen = m["timestamp"]
            streak = streak + 1 if self.detector.is_healthy_sample(m) else 0
            if streak >= settings.HEALTHY_SAMPLES_TO_RECOVER:
                return True
        return False

    # ---------- reporting ----------
    async def _action_event(self, d: dict, status: str, message: str) -> None:
        await self.bus.publish({"type": "action", "alert_id": d["alert_id"], "service_id": d["service_id"],
                                "action": d["action"], "status": status, "message": message})

    async def _save(self, case: dict, status: str, note: str = "") -> dict:
        a, d = case["alert"], case["decision"]
        now = time.time()
        started = parse_iso(a["started_at"]).timestamp()
        injected = self.chaos_at.get(a["service_id"])
        record = {
            "alert_id": a["alert_id"], "service_id": a["service_id"], "failure_type": case["failure_type"],
            "metric": a["metric"], "severity": a["severity"], "started_at": a["started_at"],
            "root_cause": d["root_cause"], "action": d["action"], "target_version": d["target_version"],
            "confidence": d["confidence"], "matched_incident": d["matched_incident"],
            "explanation": d["explanation"], "status": status, "note": note,
            "detect_s": round(started - injected, 1) if injected else None,
            "recover_s": round(now - (injected or started), 1),
        }
        await self.store.save_incident(record)
        if status != "pending":
            self.chaos_at.pop(a["service_id"], None)
        return record
