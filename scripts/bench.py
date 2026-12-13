#!/usr/bin/env python3
"""Benchmark di concorrenza per l'endpoint System One.

Verifica che più client sullo stesso modello siano serviti dalla stessa istanza
llama-server (continuous batching) e misura latenza/throughput.

Uso: bench.py [--model ID] [--requests 16] [--concurrency 8] [--base-url URL]
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from statistics import mean

PAYLOAD = {
    "state": {"ticket": "Payout failing for 3 days, I am losing sales. Refund or fix now."},
    "questions": {
        "urgent": {"type": "noul", "instructions": "Does this convey urgency?"},
        "team": {
            "type": "choice",
            "instructions": "Which team should handle this?",
            "criteria": {"billing": "Charges and refunds", "technical": "Bugs and integrations", "other": None},
        },
        "severity": {
            "type": "score",
            "instructions": "How severe is the problem?",
            "criteria": ["cosmetic", "workaround exists", "blocking"],
        },
    },
}


def one(base_url: str, model: str, i: int = 0) -> tuple[float, bool]:
    # Stato diverso a ogni richiesta: un payload identico misurerebbe solo la cache del prompt.
    body = dict(PAYLOAD, model=model, state=dict(PAYLOAD["state"], customer_id=f"C-{i:05d}"))
    req = urllib.request.Request(
        f"{base_url}/v1/systemone",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            json.loads(resp.read())
        return time.perf_counter() - start, True
    except Exception:
        return time.perf_counter() - start, False


def running(router_url: str) -> str:
    try:
        with urllib.request.urlopen(f"{router_url}/running", timeout=10) as resp:
            return resp.read().decode()
    except Exception as exc:  # noqa: BLE001
        return f"<{exc}>"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="decider-2b")
    ap.add_argument("--requests", type=int, default=16)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--base-url", default="http://127.0.0.1:11436")
    ap.add_argument("--router-url", default="http://127.0.0.1:11435")
    args = ap.parse_args()

    one(args.base_url, args.model)  # warmup / cold load
    print("running dopo warmup:", running(args.router_url))

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(lambda i: one(args.base_url, args.model, i + 1), range(args.requests)))
    wall = time.perf_counter() - start

    times = sorted(t for t, _ in results)
    ok = sum(1 for _, success in results if success)
    p = lambda q: times[min(len(times) - 1, int(len(times) * q))]  # noqa: E731
    print(f"richieste={args.requests} concorrenza={args.concurrency} ok={ok}")
    print(f"wall={wall:.2f}s throughput={args.requests / wall:.2f} req/s")
    print(f"latenza p50={p(0.5):.2f}s p95={p(0.95):.2f}s media={mean(times):.2f}s")
    print("running dopo test:", running(args.router_url))


if __name__ == "__main__":
    main()
