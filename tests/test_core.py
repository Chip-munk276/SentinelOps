"""Unit tests for the important decisions. Run with:  python -m pytest -q"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from agent.diagnose import rule_decision, validate_llm  # noqa: E402
from detector.detector import AnomalyDetector  # noqa: E402
from ingestion.store import MemoryStore, ResilientStore  # noqa: E402
from knowledge_base.kb import KnowledgeBase  # noqa: E402
from remediation.remediator import Remediator  # noqa: E402
from services.simulator import ServiceSimulator  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def sample(svc, err, lat=100.0):
    return {"service_id": svc, "timestamp": "2026-11-10T12:00:00.000Z", "error_rate": err,
            "latency_ms": lat, "request_count": 100}


def warm(det, svc="payments", n=10):
    for _ in range(n):
        det.evaluate([sample(svc, 0.01)])


# ---------------- detector ----------------
def make_detector(up=True):
    return AnomalyDetector(lambda s: up, lambda: [])


def test_one_blip_is_ignored_two_bad_samples_alert():
    det = make_detector()
    warm(det)
    assert det.evaluate([sample("payments", 0.4)]) == []
    alerts = det.evaluate([sample("payments", 0.4)])
    assert len(alerts) == 1 and alerts[0]["metric"] == "error_rate" and alerts[0]["severity"] == "HIGH"


def test_small_error_rate_does_not_alert():
    det = make_detector()
    warm(det)
    for _ in range(5):
        assert det.evaluate([sample("payments", 0.08)]) == []


def test_down_service_alerts_critical():
    det = AnomalyDetector(lambda s: s != "login", lambda: [])
    det.evaluate([sample("login", None, None)])
    alerts = det.evaluate([sample("login", None, None)])
    assert alerts[0]["metric"] == "down" and alerts[0]["severity"] == "CRITICAL"


def test_knock_on_effect_on_orders_is_not_a_new_incident():
    det = make_detector()
    warm(det, "payments"), warm(det, "orders")
    for _ in range(2):
        det.evaluate([sample("payments", 0.4)])
    assert "payments" in det.active
    for _ in range(3):
        assert det.evaluate([sample("orders", 0.3)]) == []
    assert det.status("orders") == "amber"


# ---------------- agent rules ----------------
def alert(metric, value, events=()):
    return {"alert_id": "a-1", "service_id": "payments", "metric": metric, "value": value, "baseline": 0.01,
            "severity": "HIGH", "started_at": "2026-11-10T12:05:02Z", "recent_events": list(events)}


DEPLOY = {"type": "deploy", "service_id": "payments", "version": "v1.4.2", "previous_version": "v1.4.1",
          "timestamp": "2026-11-10T12:04:00Z"}


def test_errors_after_deploy_mean_rollback_to_previous_version():
    d, ftype = rule_decision(alert("error_rate", 0.4, [DEPLOY]), [], [])
    assert d["action"] == "rollback" and d["target_version"] == "v1.4.1" and ftype == "bad_deploy"
    assert "62 s after deploy v1.4.2" in d["explanation"]


def test_our_own_rollback_is_not_blamed():
    rb = {**DEPLOY, "version": "v1.4.1", "previous_version": "v1.4.2", "rollback": True}
    d, _ = rule_decision(alert("error_rate", 0.4, [rb]), [], [])
    assert d["action"] == "restart" and d["confidence"] < 0.7   # unclear cause -> needs a human


def test_crash_means_restart():
    d, ftype = rule_decision(alert("down", True), ["Process exited with code 137 (OOMKilled) (x1)"], [])
    assert d["action"] == "restart" and ftype == "crash" and "out of memory" in d["root_cause"]


def test_overload_means_restart():
    d, ftype = rule_decision(alert("latency_ms", 1500), ["Request queue depth N exceeds limit (x3)"], [])
    assert d["action"] == "restart" and ftype == "flood" and d["confidence"] >= 0.7


def test_matching_past_incident_raises_confidence():
    match = [{"incident_id": "INC-012", "fix": "rollback", "similarity": 0.8}]
    without, _ = rule_decision(alert("error_rate", 0.4, [DEPLOY]), [], [])
    with_match, _ = rule_decision(alert("error_rate", 0.4, [DEPLOY]), [], match)
    assert with_match["confidence"] > without["confidence"] and with_match["matched_incident"] == "INC-012"


# ---------------- LLM output validation ----------------
def test_llm_cannot_invent_actions():
    with pytest.raises(ValueError):
        validate_llm(alert("error_rate", 0.4, [DEPLOY]), {"action": "delete_database", "confidence": 0.9}, set())


def test_llm_rollback_must_target_previous_version():
    with pytest.raises(ValueError):
        validate_llm(alert("error_rate", 0.4, [DEPLOY]),
                     {"action": "rollback", "target_version": "v0.1.0", "confidence": 0.9}, set())


def test_valid_llm_answer_passes():
    d = validate_llm(alert("error_rate", 0.4, [DEPLOY]),
                     {"action": "rollback", "target_version": "v1.4.1", "confidence": 0.9,
                      "root_cause": "bad deploy", "matched_incident": "INC-999", "explanation": "x"}, {"INC-012"})
    assert d["target_version"] == "v1.4.1" and d["matched_incident"] is None   # unknown incident dropped


# ---------------- knowledge base ----------------
def test_search_finds_the_right_kind_of_incident():
    kb = KnowledgeBase(MemoryStore())
    run(kb.load())
    top = run(kb.search("error rate 40% after deploy Charge failed: invalid merchant config in release", 1))[0]
    assert top["failure_type"] == "bad_deploy" and top["fix"] == "rollback"
    top = run(kb.search("service is down health check failed connection refused OOMKilled", 1))[0]
    assert top["failure_type"] == "crash"
    top = run(kb.search("latency 1500 ms request queue depth exceeds limit pool exhausted", 1))[0]
    assert top["failure_type"] == "flood"


# ---------------- remediation safety ----------------
def test_remediation_rejects_wrong_rollback_target():
    sim = ServiceSimulator(seed=1)
    sim.inject("payments", "bad_deploy")
    r = Remediator(sim, None, None, None, None, None)
    ok = {"service_id": "payments", "action": "rollback", "target_version": "v1.4.1"}
    assert r.validate(ok) is None
    assert r.validate({**ok, "target_version": "v0.9.0"})
    assert r.validate({**ok, "action": "scale_to_zero"})


def test_simulator_bad_deploy_then_rollback_heals():
    sim = ServiceSimulator(seed=2)
    sim.inject("payments", "bad_deploy")
    assert sim.tick()[0][2]["error_rate"] > 0.3
    sim.rollback("payments", "v1.4.1")
    assert sim.tick()[0][2]["error_rate"] < 0.05


# ---------------- storage fallback ----------------
class BrokenStore:
    async def kb_search(self, *a):
        raise RuntimeError("cassandra down")

    async def kb_upsert(self, *a):
        raise RuntimeError("cassandra down")


def test_store_keeps_working_when_cassandra_fails():
    store = ResilientStore(BrokenStore())
    kb = KnowledgeBase(store)
    run(kb.load())
    assert run(kb.search("deploy errors", 1))
    assert store.name == "cassandra-degraded"
