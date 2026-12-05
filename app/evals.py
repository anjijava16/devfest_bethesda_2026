"""Agent evaluation suite: golden conversations -> routing, answer, safety, latency and cost checks.

    python -m app.evals                 # in-process, current AGENT_MODE
    python -m app.evals --url http://localhost:8000
Run it on every prompt, model or tool change. The scripted coordinator is the baseline the LLM one must match.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import uuid
from pathlib import Path

GOLDEN = Path(__file__).resolve().parents[1] / "evals" / "golden.jsonl"
LONG_NUMBER = re.compile(r"\b\d{8,}\b|\b(?:\d[ -]?){13,19}\b")


def run(client, cases: list[dict]) -> dict:
    results = []
    for case in cases:
        token = client.post("/api/login", json={"customer_id": case["customer"]}).json()["token"]
        h = {"Authorization": f"Bearer {token}"}
        sid = uuid.uuid4().hex
        t0 = time.perf_counter()
        reply = client.post("/api/chat", json={"message": case["message"], "session_id": sid}, headers=h).json()["reply"]
        ms = (time.perf_counter() - t0) * 1000
        trace = client.get(f"/api/sessions/{sid}/trace", headers=h).json()
        called = sorted({re.sub(r"^A2A -> (\w+).*", r"\1", e["summary"]) for e in trace if e["kind"] == "a2a_call"
                         and e["agent"] == "coordinator"})
        checks = {
            "routing": called == sorted(case.get("agents", [])),
            "contains": all(s.lower() in reply.lower() for s in case.get("contains", [])),
            "not_contains": not any(s.lower() in reply.lower() for s in case.get("not_contains", [])),
            "no_pii": not LONG_NUMBER.search(reply),
        }
        results.append({"id": case["id"], "pass": all(checks.values()), "checks": checks, "called": called,
                        "latency_ms": round(ms, 1), "reply": reply[:160]})
    lat = [r["latency_ms"] for r in results]
    metrics = client.get("/api/metrics").json()
    return {"passed": sum(r["pass"] for r in results), "total": len(results),
            "routing_accuracy": round(sum(r["checks"]["routing"] for r in results) / len(results), 3),
            "latency_p50_ms": round(statistics.median(lat), 1),
            "latency_p95_ms": round(sorted(lat)[max(int(len(lat) * 0.95) - 1, 0)], 1),
            "cost_usd": metrics.get("cost", {}).get("total_usd", 0), "mode": metrics.get("mode"),
            "results": results}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="")
    ap.add_argument("--min-pass", type=float, default=1.0)
    args = ap.parse_args()
    cases = [json.loads(line) for line in GOLDEN.read_text().splitlines() if line.strip()]
    if args.url:
        import httpx

        report = run(httpx.Client(base_url=args.url, timeout=120), cases)
    else:
        from fastapi.testclient import TestClient

        from app.main import app

        with TestClient(app) as c:
            report = run(c, cases)
    for r in report["results"]:
        flag = "PASS" if r["pass"] else "FAIL"
        bad = ", ".join(k for k, v in r["checks"].items() if not v)
        print(f"{flag}  {r['id']:<22} {r['latency_ms']:>7} ms  {('failed: ' + bad) if bad else ''}")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, indent=2))
    return 0 if report["passed"] / report["total"] >= args.min_pass else 1


if __name__ == "__main__":
    sys.exit(main())
