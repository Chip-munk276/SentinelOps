"""Diagnosis agent: alert in, decision out (CONTRACTS.md sections 3 and 4).

The agent works through four steps, and reports each one live to the dashboard:
1. Read the alert.
2. Gather evidence: the service's logs from the last 15 seconds and recent deploys/restarts.
3. Search past incidents for one that looks like this (vector similarity search).
4. Decide: root cause, action (rollback or restart only), confidence and a plain-English reason.

Two ways to decide:
- LLM mode (ANTHROPIC_API_KEY set): the evidence is sent to an LLM, which must answer in a
  strict JSON format. The answer is validated; anything invalid is thrown away.
- Rule mode (no key, or the LLM failed): clear if/then rules written from SRE practice.
  This is also the safety net, so the demo never depends on an internet connection.

The agent never fixes anything itself. It returns a decision; remediation validates and acts.
"""
import asyncio
import json
import logging
import re
from collections import Counter

import httpx

import settings
from ingestion.store import parse_iso

log = logging.getLogger("agent")
ALLOWED_ACTIONS = ("rollback", "restart")


# ---------------- evidence ----------------
def top_messages(logs: list[dict], top: int = 4) -> list[tuple[str, int]]:
    """Most frequent warning/error messages. Numbers are ignored when grouping (queue depth 4812
    and 5120 count as the same message), but one real example of each message is shown."""
    counts, example = Counter(), {}
    for e in logs:
        if e["level"] in ("ERROR", "WARN"):
            key = re.sub(r"\d+", "N", e["message"])
            counts[key] += 1
            example.setdefault(key, e["message"])
    return [(example[k], c) for k, c in counts.most_common(top)]


def summarise_logs(logs: list[dict], top: int = 4) -> list[str]:
    return [f"{m} (x{c})" for m, c in top_messages(logs, top)]


def describe_alert(alert: dict) -> str:
    m, v, b = alert["metric"], alert["value"], alert["baseline"]
    if m == "down":
        return "service is down (health checks failing)"
    if m == "error_rate":
        return f"error rate {v:.0%} (normal {b:.0%})"
    return f"latency {v:.0f} ms (normal {b:.0f} ms)"


def last_deploy(alert: dict) -> dict | None:
    for e in alert["recent_events"]:  # newest first
        if e["type"] == "deploy" and not e.get("rollback"):   # our own rollbacks are not suspects
            return e
    return None


# ---------------- rule-based decision ----------------
def rule_decision(alert: dict, top_logs: list[str], matches: list[dict]) -> tuple[dict, str]:
    svc = alert["service_id"]
    deploy = last_deploy(alert)
    logs_text = " ".join(top_logs).lower()
    seconds_after = None
    if deploy:
        seconds_after = (parse_iso(alert["started_at"]) - parse_iso(deploy["timestamp"])).total_seconds()

    if alert["metric"] == "down":
        failure_type, action, target, confidence = "crash", "restart", None, 0.85
        cause = "Process crashed (out of memory, exit code 137)" if "oom" in logs_text or "137" in logs_text \
            else "Process stopped responding to health checks"
        reason = f"{svc} stopped answering health checks"
    elif alert["metric"] == "error_rate" and deploy and deploy.get("previous_version"):
        failure_type, action, target, confidence = "bad_deploy", "rollback", deploy["previous_version"], 0.86
        cause = f"Deploy {deploy['version']} introduced errors"
        reason = f"errors began {seconds_after:.0f} s after deploy {deploy['version']}"
    elif alert["metric"] == "latency_ms":
        overload = any(k in logs_text for k in ("queue", "pool", "saturated", "traffic"))
        failure_type, action, target = "flood", "restart", None
        confidence = 0.8 if overload else 0.6
        cause = "Traffic spike overloaded the service (request queue and connection pool exhausted)" if overload \
            else "Latency spike with unclear cause"
        reason = "latency spiked together with queue/pool exhaustion" if overload else "latency spiked"
    else:
        failure_type, action, target, confidence = "other", "restart", None, 0.5
        cause = "Error spike with no recent deploy (cause unconfirmed)"
        reason = "errors rose with no deploy in the last 5 minutes"

    matched = None
    if matches and matches[0]["similarity"] >= 0.3:
        best = matches[0]
        matched = best["incident_id"]
        if best["fix"] == action:
            confidence = min(0.97, confidence + 0.08)
            reason += f"; matches {matched} (similarity {best['similarity']:.2f}), fixed by {action}"
        else:
            confidence -= 0.15
            reason += f"; closest past incident {matched} was fixed differently ({best['fix']})"

    verb = f"Rolling back to {target}" if action == "rollback" else "Restarting"
    decision = {
        "alert_id": alert["alert_id"], "service_id": svc, "action": action, "target_version": target,
        "confidence": round(confidence, 2), "root_cause": cause, "matched_incident": matched,
        "explanation": f"{reason[0].upper()}{reason[1:]}. {verb}.",
    }
    return decision, failure_type


# ---------------- LLM decision ----------------
PROMPT = """You are an SRE incident-diagnosis agent. Decide the most likely root cause and the safest fix.

Allowed actions: "rollback" (redeploy the previous version; only valid if a deploy happened recently)
or "restart" (restart the service; for crashes and overload).

Alert: {alert}
Top error/warning log lines (last {window} s): {logs}
Similar past incidents: {matches}

Reply with ONLY a JSON object, no other text:
{{"action": "rollback" | "restart", "target_version": "<previous_version from the deploy event, or null>",
  "confidence": <0.0-1.0>, "root_cause": "<one sentence>", "matched_incident": "<incident_id or null>",
  "explanation": "<one or two sentences citing the evidence>"}}"""


async def llm_decision(alert: dict, top_logs: list[str], matches: list[dict]) -> dict:
    slim_matches = [{k: m[k] for k in ("incident_id", "symptoms", "root_cause", "fix", "similarity")} for m in matches]
    body = {
        "model": settings.AGENT_MODEL, "max_tokens": 400,
        "messages": [{"role": "user", "content": PROMPT.format(
            alert=json.dumps(alert), logs=json.dumps(top_logs), window=int(settings.EVIDENCE_WINDOW_SECONDS), matches=json.dumps(slim_matches))}],
    }
    headers = {"x-api-key": settings.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=settings.LLM_TIMEOUT_SECONDS) as client:
        r = await client.post("https://api.anthropic.com/v1/messages", json=body, headers=headers)
        r.raise_for_status()
    text = "".join(b.get("text", "") for b in r.json()["content"])
    raw = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    return validate_llm(alert, raw, {m["incident_id"] for m in matches})


def validate_llm(alert: dict, raw: dict, known_incidents: set[str]) -> dict:
    """Never trust model output blindly: check every field against the contract and the evidence."""
    action = raw.get("action")
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"action {action!r} not allowed")
    target = raw.get("target_version")
    if action == "rollback":
        deploy = last_deploy(alert)
        if not deploy or target != deploy.get("previous_version"):
            raise ValueError("rollback target does not match the previous deployed version")
    else:
        target = None
    confidence = float(raw.get("confidence", 0))
    if not 0 <= confidence <= 1:
        raise ValueError("confidence out of range")
    matched = raw.get("matched_incident")
    if matched not in known_incidents:
        matched = None
    return {
        "alert_id": alert["alert_id"], "service_id": alert["service_id"], "action": action,
        "target_version": target, "confidence": round(confidence, 2),
        "root_cause": str(raw.get("root_cause", ""))[:200], "matched_incident": matched,
        "explanation": str(raw.get("explanation", ""))[:400],
    }


# ---------------- the agent ----------------
class DiagnosisAgent:
    def __init__(self, store, kb, emit):
        self.store, self.kb, self.emit = store, kb, emit   # emit(step, message) -> awaitable

    @staticmethod
    async def pause() -> None:
        """Small pause between steps so people watching the dashboard can follow along."""
        await asyncio.sleep(settings.AGENT_STEP_DELAY)

    @property
    def mode(self) -> str:
        return "llm" if settings.ANTHROPIC_API_KEY else "rules"

    async def diagnose(self, alert: dict) -> tuple[dict, str, str]:
        """Returns (decision, failure_type, evidence summary)."""
        svc = alert["service_id"]
        await self.emit(alert, "alert_received", f"{svc}: {describe_alert(alert)}")

        await self.pause()
        logs = await self.store.recent_logs(svc, seconds=settings.EVIDENCE_WINDOW_SECONDS)
        top_logs = summarise_logs(logs)
        deploy = last_deploy(alert)
        found = f"{len(logs)} log lines"
        if deploy:
            found += f"; deploy {deploy['version']} at {deploy['timestamp'][11:19]}"
        if top_logs:
            found += f"; top error: {top_logs[0]}"
        await self.emit(alert, "gather_evidence", found)

        await self.pause()
        query = f"{describe_alert(alert)} {'after deploy' if deploy else ''} " + " ".join(m for m, _ in top_messages(logs))
        matches = await self.kb.search(query, k=3)
        if matches:
            best = matches[0]
            await self.emit(alert, "historical_search",
                            f"Closest past incident {best['incident_id']} (similarity {best['similarity']:.2f}): "
                            f"{best['root_cause']} -> fixed by {best['fix']}")
        else:
            await self.emit(alert, "historical_search", "No similar past incidents found")

        await self.pause()
        decision, failure_type = rule_decision(alert, top_logs, matches)
        if self.mode == "llm":
            try:
                decision = await llm_decision(alert, top_logs, matches)
                await self.emit(alert, "llm_reasoning", f"LLM ({settings.AGENT_MODEL}) diagnosis validated")
            except Exception as exc:
                log.warning("LLM failed, using rules: %s", exc)
                await self.emit(alert, "llm_reasoning", "LLM unavailable or invalid answer; using rule engine")

        decision["needs_approval"] = not (
            decision["action"] in settings.AUTO_APPROVED_ACTIONS
            and decision["confidence"] >= settings.CONFIDENCE_THRESHOLD
        )
        approval = "needs human approval" if decision["needs_approval"] else "auto-approved"
        await self.emit(alert, "decision",
                        f"Root cause: {decision['root_cause']}. Action: {decision['action']}"
                        f"{' to ' + decision['target_version'] if decision['target_version'] else ''} "
                        f"(confidence {decision['confidence']:.0%}, {approval})")
        evidence = f"{describe_alert(alert)}{' after a deploy' if deploy else ''}. " + \
            "; ".join(m for m, _ in top_messages(logs))
        return decision, failure_type, evidence
