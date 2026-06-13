# ADR 002 — Read/Write Splitting and Connection Pooling

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  
**Supersedes:** —  
**Related:** [ADR-001](001-double-entry-ledger-partitioned.md)

---

## Context

A Django application connects to Postgres using a thread-local connection per request. At scale (say 10 pods × 20 threads each), this means up to 200 simultaneous connections to Postgres. Postgres's default `max_connections` is 100; AWS RDS defaults to a function of instance memory. Exhausting connections causes all queries to block, cascading into an outage.

Additionally, the write path (payment creation) and the read path (transaction history) have different consistency requirements — the history view can tolerate a few seconds of lag, but balance-sensitive reads must see the latest committed state.

Two mechanisms address these:
1. **PgBouncer** in transaction mode to pool connections.
2. **Django `DATABASE_ROUTERS`** to split reads to a replica.

---

## Decision 1 — PgBouncer in Transaction Mode

### What we chose
PgBouncer sits in front of the primary Postgres instance. Django connects to PgBouncer on port 6432; PgBouncer maintains a fixed pool of N connections to Postgres (configurable, default 25 in this setup). Each Django request borrows a connection from the pool for the duration of a database transaction, then returns it.

### The connection math
Without pooling:
```
10 pods × 20 gunicorn workers = 200 connections always held open
```
With PgBouncer (transaction mode, pool_size=25):
```
200 Django "connections" → 25 actual Postgres connections
(connection is only held during an active SQL statement, not between requests)
```
The factor-of-8 reduction means Postgres can use that memory for shared_buffers and query cache instead of connection overhead (~5-10MB per connection).

### Why transaction mode, not session mode?
PgBouncer has three modes:
- **Session mode**: one Postgres connection per client session (virtually no pooling benefit).
- **Transaction mode**: connection returned to pool after each transaction commit/rollback. **This is what we use.**
- **Statement mode**: connection returned after each statement. Breaks multi-statement transactions — unusable for payments.

**What transaction mode breaks:**
- `SET LOCAL` and session-level state (not used in this codebase).
- `LISTEN/NOTIFY` (requires a persistent connection — must bypass PgBouncer).
- Advisory locks (session-level advisory locks are released when connection returns to pool).
- `PREPARE TRANSACTION` (two-phase commit — not used here).

None of these affect our payment flow, which uses standard transactions only.

---

## Decision 2 — Read Replica Routing

### What we chose
A second Postgres instance serves read-only queries. Django's `DATABASE_ROUTERS` mechanism directs:
- `Transaction` model reads → `replica` database
- `AuditLog` model reads → `replica` database
- All writes → `default` (primary via PgBouncer)
- All other models (Account, IdempotencyKey, auth, sessions) → `default`

### The routing rule
**Rule:** Route to replica only if the endpoint cannot produce a read-after-write consistency violation.

Applied:
| Endpoint | DB | Reason |
|---|---|---|
| `POST /transactions/` | primary | Must read latest balances + idempotency keys |
| `GET /accounts/{id}/` | primary | User expects to see their current balance |
| `GET /accounts/{id}/transactions/` | **replica** | History; lag of a few seconds is acceptable |
| `GET /accounts/` | primary | Listing; usually small, admin use |

The principle: **if the user just wrote something and might expect to read it back in the same session, go to the primary.**

### The replica in this setup
The docker-compose `db-replica` is a second Postgres container with the same schema. In production, this would be a true streaming replica (set up via `pg_basebackup` + `recovery.conf` / `postgresql.conf` `primary_conninfo`). The demo is honest about this distinction in the README.

### Read replica lag trade-off
Streaming replica lag on a well-tuned RDS/GCP Cloud SQL instance is typically < 1 second. For transaction history, this is acceptable. If lag grows (e.g., the replica falls behind during a write spike), we accept slightly stale history — the data is not lost, just delayed. We do not need to implement replica-lag monitoring for this portfolio setup, but in production the rule would be: if `pg_stat_replication.write_lag > 5s`, circuit-break and fall back to primary for history queries too.

---

## Where engineering teams commonly go wrong

**Mistake 1: Routing `SELECT FOR UPDATE` reads to the replica.**
The balance check in `create_payment()` is a `SELECT FOR UPDATE`. If this goes to the replica, it reads a potentially stale balance and may allow a payment that would overdraft the account. All writes *and* all idempotency/balance reads must go to the primary. The replica is only for history/reporting.

**Mistake 2: `LISTEN/NOTIFY` through PgBouncer in transaction mode.**
`LISTEN` requires the connection to remain open so the server can push events. In transaction mode, PgBouncer returns the connection to the pool after each transaction. The notification arrives at the pool connection, not at the Django worker that called `LISTEN`. Events are silently dropped. Any use of `LISTEN/NOTIFY` must use a dedicated, direct connection that bypasses PgBouncer.

**Mistake 3: Setting PgBouncer pool size too high.**
`pool_size = 200` does not mean 200× throughput. Postgres uses one backend process per connection, and each backend competes for CPU, shared memory, and lock slots. Higher pool size beyond the optimal point increases contention and latency. Find the knee of the curve with the load test script — typically `(cores × 2)` for write-heavy OLTP.

**Mistake 4: Not monitoring replica lag.**
Streaming replica lag under normal conditions is < 1 second. During a write spike, it can climb to 10-30 seconds. If your history API is on the replica with 20-second lag, a user who just paid will not see the payment in their history for 20 seconds. This is usually acceptable, but it must be monitored. Add an alert: `pg_stat_replication.write_lag > 5s` → circuit break to primary.

**Mistake 5: Using `CONN_MAX_AGE` in Django as a substitute for PgBouncer.**
`CONN_MAX_AGE=600` reuses connections within a single Django worker process. It does not share connections across workers. 20 workers with `CONN_MAX_AGE=600` still hold 20 open connections, all idle between requests. PgBouncer pools across all processes. They solve different problems; PgBouncer is the right tool for connection count management.

**Mistake 6: Running a single PgBouncer instance in production.**
The `docker-compose.yml` in this repo runs one PgBouncer container — acceptable for development and load testing, but a single point of failure in production. If PgBouncer crashes, all Django workers lose their database path simultaneously. Two production-grade approaches:

- **HAProxy + two PgBouncer instances**: HAProxy health-checks both bouncers and routes traffic to whichever is alive. The Django app connects to HAProxy's VIP. If one bouncer crashes, HAProxy drains it within 1-2 health-check intervals (<5 seconds) and the surviving bouncer handles all traffic.
- **Patroni-managed PgBouncer alongside Postgres HA**: Patroni orchestrates primary/replica failover for Postgres and can reload PgBouncer's `[databases]` config on promotion, ensuring the bouncer always points at the current primary. This is the pattern used by most managed Postgres offerings (RDS Proxy, Cloud SQL Auth Proxy serve the same role).

Neither approach is implemented here because the docker-compose setup is explicitly a development environment. The correct production answer is documented for interview purposes.

## Business impact

- **Connection exhaustion eliminated** — one of the most common causes of payment API outages at growing fintechs. Django can scale horizontally without touching Postgres connection limits.
- **Primary I/O reserved for writes** — the buffer cache on the primary stays warm with write-path data, not history records that are rarely re-read.
- **Horizontal scaling is free** — adding Django pods costs zero additional Postgres connections.
- **Cost reduction** — the primary instance can be smaller because it handles no read-heavy reporting.
- **Replica lag circuit-breaker pattern** — documented and testable before it becomes an incident.

---

## Consequences

| Property | Result |
|---|---|
| Max Postgres connections | Bounded by PgBouncer pool size (25), not by pod count |
| Write consistency | Unaffected — all writes go to primary |
| History read performance | Offloaded to replica, frees primary I/O for writes |
| Session-level features | Not usable via PgBouncer path (LISTEN/NOTIFY must bypass) |
| Operational complexity | +1 service (PgBouncer) + replica sync to maintain |

---

## References

- [PgBouncer docs: pool modes](https://www.pgbouncer.org/config.html)
- [Django: Multiple databases](https://docs.djangoproject.com/en/5.2/topics/db/multi-db/)
- [Postgres: max_connections and memory](https://www.postgresql.org/docs/current/runtime-config-connection.html)
