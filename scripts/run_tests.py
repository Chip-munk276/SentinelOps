"""End-to-end test: break every service in every way and measure how fast it heals.

Usage (with the system running):  python scripts/run_tests.py --runs 3
Writes the results table to tests/results.md.
"""
import argparse
import asyncio
import json
import time
from pathlib import Path

import httpx
import websockets

FAILURES = {"crash": "restart", "bad_deploy": "rollback", "flood": "restart"}
SERVICES = ["login", "orders", "payments"]


async def one_run(base: str, ws_url: str, service: str, failure: str, timeout: float = 90) -> dict:
    async with websockets.connect(ws_url) as ws, httpx.AsyncClient(base_url=base, timeout=30) as http:
        await http.post(f"/chaos/{service}/{failure}")
        start = time.time()
        detected = decision = None
        while time.time() - start < timeout:
            try:
                ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            except asyncio.TimeoutError:
                break
            if ev.get("service_id") != service:
                continue
            if ev["type"] == "agent_step" and ev["step"] == "alert_received" and detected is None:
                detected = time.time() - start
            if ev["type"] == "action" and ev["status"] in ("started", "pending_approval") and decision is None:
                decision = ev
            if ev["type"] == "action" and ev["status"] == "pending_approval":
                await http.post(f"/approve/{ev['alert_id']}")
            if ev["type"] == "action" and ev["status"] == "failed":
                return {"service": service, "failure": failure, "ok": False, "detect": detected,
                        "recover": None, "action": ev["action"], "correct": ev["action"] == FAILURES[failure]}
            if ev["type"] == "recovered":
                act = decision["action"] if decision else "?"
                return {"service": service, "failure": failure, "ok": True, "detect": detected,
                        "recover": time.time() - start, "action": act, "correct": act == FAILURES[failure]}
        await http.post(f"/chaos/{service}/recover")
        return {"service": service, "failure": failure, "ok": False, "detect": detected,
                "recover": None, "action": None, "correct": False}


async def main(base: str, runs: int) -> None:
    ws_url = base.replace("http", "ws") + "/ws"
    results = []
    for i in range(runs):
        for service in SERVICES:
            for failure in FAILURES:
                r = await one_run(base, ws_url, service, failure)
                results.append(r)
                print(f"run {i + 1}: {service:8} {failure:10} -> action={r['action']}, "
                      f"detect={r['detect'] and round(r['detect'], 1)} s, "
                      f"recover={r['recover'] and round(r['recover'], 1)} s, "
                      f"{'OK' if r['ok'] and r['correct'] else 'FAIL'}", flush=True)
                await asyncio.sleep(4)   # let the baseline settle before the next failure

    ok = [r for r in results if r["ok"]]
    correct = [r for r in results if r["correct"]]
    avg = lambda xs: sum(xs) / len(xs) if xs else 0  # noqa: E731
    lines = [
        "# Test results", "",
        f"{len(results)} runs: every failure type on every service, {runs} time(s) each.", "",
        "| Metric | Result | Target |", "| --- | --- | --- |",
        f"| Recovered automatically | {len(ok)}/{len(results)} | all |",
        f"| Correct action chosen | {len(correct)}/{len(results)} ({len(correct) / len(results):.0%}) | at least 90% |",
        f"| Mean time to detect | {avg([r['detect'] for r in ok if r['detect']]):.1f} s | under 5 s |",
        f"| Mean time to recover | {avg([r['recover'] for r in ok]):.1f} s | under 60 s |",
        f"| Slowest recovery | {max([r['recover'] for r in ok], default=0):.1f} s | under 60 s |", "",
        "| Service | Failure | Action | Detect (s) | Recover (s) | Result |", "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(f"| {r['service']} | {r['failure']} | {r['action']} | "
                     f"{r['detect'] and round(r['detect'], 1)} | {r['recover'] and round(r['recover'], 1)} | "
                     f"{'pass' if r['ok'] and r['correct'] else 'FAIL'} |")
    out = Path(__file__).resolve().parent.parent / "tests" / "results.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:10]))
    print(f"\nSaved to {out}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://localhost:8000")
    p.add_argument("--runs", type=int, default=1)
    a = p.parse_args()
    asyncio.run(main(a.base, a.runs))
