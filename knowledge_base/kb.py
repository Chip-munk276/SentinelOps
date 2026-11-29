"""Incident knowledge base (CONTRACTS.md section 8).

- load(): stores every past incident with its embedding (in Cassandra or memory)
- search(text): returns the most similar past incidents with a similarity score
- learn(...): after a successful recovery, saves the new incident so the system
  recognises it faster next time
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from knowledge_base.embed import embed

INCIDENTS_FILE = Path(__file__).with_name("incidents.json")


def incident_text(inc: dict) -> str:
    # The service name is left out on purpose: it is in every text for that service and would
    # make a payments crash look similar to a payments bad deploy. Symptoms carry the signal.
    return f"{inc['symptoms']} {inc['root_cause']}"


class KnowledgeBase:
    def __init__(self, store):
        self.store = store

    async def load(self) -> int:
        incidents = json.loads(INCIDENTS_FILE.read_text(encoding="utf-8"))
        for inc in incidents:
            await self.store.kb_upsert(inc, embed(incident_text(inc)))
        return len(incidents)

    async def search(self, text: str, k: int = 3) -> list[dict]:
        results = await self.store.kb_search(embed(text), k)
        return [{**inc, "similarity": round(score, 3)} for inc, score in results]

    async def learn(self, alert: dict, decision: dict, failure_type: str, recovery_time_s: float, evidence: str) -> dict:
        inc = {
            "incident_id": "INC-L" + datetime.now(timezone.utc).strftime("%m%d%H%M%S"),
            "service_id": alert["service_id"],
            "failure_type": failure_type,
            "symptoms": evidence,
            "root_cause": decision["root_cause"],
            "fix": decision["action"],
            "recovery_time_s": round(recovery_time_s, 1),
        }
        await self.store.kb_upsert(inc, embed(incident_text(inc)))
        return inc
