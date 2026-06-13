"""
Simple async load test for the payments API.
Demonstrates connection count behavior with/without PgBouncer.

Usage:
    # Without PgBouncer (direct to Postgres on 5432):
    DB_PORT=5432 python scripts/load_test.py

    # With PgBouncer (port 6432):
    DB_PORT=6432 python scripts/load_test.py

Then observe connection counts in Postgres:
    SELECT count(*) FROM pg_stat_activity WHERE datname = 'payments_db';

Requirements: httpx, asyncio (stdlib)
    pip install httpx

Before running: create two accounts via the API and set ALICE_ID and BOB_ID below.
"""
import asyncio
import sys
import time
import uuid

import httpx

BASE_URL = "http://localhost:8000/api/v1"

# Replace with real account UUIDs created via POST /accounts/
ALICE_ID = "00000000-0000-0000-0000-000000000001"
BOB_ID   = "00000000-0000-0000-0000-000000000002"

CONCURRENCY = 50
TOTAL_REQUESTS = 500


async def post_transaction(client: httpx.AsyncClient, semaphore: asyncio.Semaphore) -> dict:
    async with semaphore:
        key = str(uuid.uuid4())
        start = time.monotonic()
        try:
            r = await client.post(
                f"{BASE_URL}/transactions/",
                json={
                    "source_account_id": ALICE_ID,
                    "destination_account_id": BOB_ID,
                    "amount": "0.0001",
                    "currency": "USD",
                },
                headers={"Idempotency-Key": key},
                timeout=10.0,
            )
            elapsed = time.monotonic() - start
            return {"status": r.status_code, "elapsed": elapsed}
        except Exception as e:
            return {"status": "error", "elapsed": time.monotonic() - start, "error": str(e)}


async def main():
    semaphore = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(base_url=BASE_URL) as client:
        print(f"Firing {TOTAL_REQUESTS} requests with concurrency={CONCURRENCY}...")
        t0 = time.monotonic()
        tasks = [post_transaction(client, semaphore) for _ in range(TOTAL_REQUESTS)]
        results = await asyncio.gather(*tasks)
        total = time.monotonic() - t0

    statuses = {}
    latencies = []
    for r in results:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
        latencies.append(r["elapsed"])

    latencies.sort()
    p50 = latencies[len(latencies) // 2]
    p99 = latencies[int(len(latencies) * 0.99)]

    print(f"\nTotal time:  {total:.2f}s")
    print(f"Throughput:  {TOTAL_REQUESTS / total:.1f} req/s")
    print(f"p50 latency: {p50 * 1000:.1f}ms")
    print(f"p99 latency: {p99 * 1000:.1f}ms")
    print(f"Status counts: {statuses}")
    print("\nNow check pg_stat_activity in your Postgres instance to see connection counts.")
    print("  SELECT count(*), wait_event_type FROM pg_stat_activity")
    print("  WHERE datname = 'payments_db' GROUP BY wait_event_type;")


if __name__ == "__main__":
    asyncio.run(main())
