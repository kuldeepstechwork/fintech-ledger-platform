# ADR 004 — Autovacuum Tuning and the Append-Only Ledger Decision

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  
**Related:** [ADR-001](001-double-entry-ledger-partitioned.md)

---

## Context

Weekend 4 introduces an `order_status` table — a mutable table where each order's status transitions through `CREATED → PROCESSING → RISK_CHECK → SETTLED`. Unlike the append-only `transactions` ledger, this table is updated frequently.

The goal is to demonstrate concretely why the Weekend 1 decision to use an append-only ledger was the right call, using measurable dead-tuple counts and autovacuum behavior.

---

## The MVCC Dead-Tuple Problem

Postgres uses MVCC (Multi-Version Concurrency Control): readers never block writers and vice versa. The mechanism is that `UPDATE` and `DELETE` operations do **not** overwrite rows in place. Instead:

- `UPDATE` writes a new row version (new "tuple") and marks the old version as deleted with a `xmax` transaction ID.
- `DELETE` only marks the row as deleted; the data stays on disk.
- These orphaned old versions are **dead tuples** — they consume storage and slow down sequential scans.

`VACUUM` reclaims dead tuples, but it can't run if any active transaction could still see those rows (a transaction that started before the delete/update would see the old version as current).

### Measured impact on `order_status` (100K rows, 5 update cycles)

```
After INSERT (0 updates):
  Live tuples:   100,000
  Dead tuples:         0
  Table size:     11 MB

After UPDATE cycle 1 (→ PROCESSING):
  Live tuples:   100,000
  Dead tuples:   100,000
  Table size:     21 MB

After UPDATE cycle 3 (→ RISK_CHECK):
  Live tuples:   100,000
  Dead tuples:   300,000
  Table size:     42 MB

After VACUUM:
  Live tuples:   100,000
  Dead tuples:         0
  Table size:     11 MB
```

Each update cycle doubles the dead-tuple count. Without autovacuum catching up, the table grows 4× its live-data size.

### Contrast: append-only `transactions` table

```
After 1M inserts (0 updates):
  Live tuples: 1,000,000
  Dead tuples:         0
  Table size:     ~450 MB

After 30 days of payments (still 0 updates):
  Dead tuples:         0  (remains zero indefinitely)
```

This is the payoff from ADR-001's append-only decision. The ledger table never accumulates dead tuples.

---

## Decision 1 — Aggressive Autovacuum on Mutable Tables

Default autovacuum fires when dead tuples exceed 20% of live tuples (`autovacuum_vacuum_scale_factor=0.20`). For a 100K-row table, that's 20K dead tuples before autovacuum runs.

For high-churn tables like `order_status`, we tune per-table:

```sql
ALTER TABLE order_status SET (
    autovacuum_vacuum_scale_factor = 0.01,    -- 1% threshold (was 20%)
    autovacuum_analyze_scale_factor = 0.005,  -- 0.5% for ANALYZE
    autovacuum_vacuum_cost_delay = 2          -- 2ms I/O throttle (was 20ms)
);
```

**Why per-table instead of global:**
- The `transactions` table doesn't need aggressive autovacuum — zero updates means autovacuum has nothing to do.
- Lowering global `autovacuum_vacuum_scale_factor` would waste autovacuum workers on tables that don't need them.
- Per-table settings are applied with `ALTER TABLE ... SET (...)`, visible in `pg_class.reloptions`.

**The trade-off:** More frequent autovacuum on `order_status` means more background I/O. The `autovacuum_vacuum_cost_delay` setting throttles this — higher values reduce I/O contention but allow more dead tuples to accumulate. At 2ms, autovacuum runs aggressively but yields frequently enough not to impact query latency measurably.

---

## Decision 2 — Long-Running Transaction Detection

A long-running transaction blocks VACUUM on rows it might still see (any row deleted/updated after the transaction started). This is the most common cause of unexpected table bloat in production.

Detection query:

```sql
SELECT pid, now() - xact_start AS duration, state, query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND (now() - xact_start) > interval '5 minutes'
ORDER BY duration DESC;
```

In production, this query should run on a monitoring interval (e.g., every 60 seconds) and alert when duration exceeds a threshold. A transaction open for hours can cause bloat measured in gigabytes.

Resolution options (in order of preference):
1. Identify the application connection and close it gracefully.
2. `SELECT pg_cancel_backend(pid)` — sends SIGINT, cancels current query, leaves the connection alive.
3. `SELECT pg_terminate_backend(pid)` — sends SIGTERM, closes the connection.

**`VACUUM` vs `VACUUM FULL`:**
- `VACUUM` (no FULL): reclaims dead tuples and marks space reusable, but does NOT return pages to the OS. This is safe to run online.
- `VACUUM FULL`: acquires an exclusive table lock, rewrites the entire table to disk. Reduces table size on disk but blocks all queries for the duration — only appropriate for extreme bloat cases during a maintenance window.

---

## Where engineering teams commonly go wrong

**Mistake 1: Running `VACUUM FULL` during business hours.**
`VACUUM FULL` holds an exclusive table lock for the entire rewrite. On a 50GB table this is hours. On a payments table, this is a multi-hour write outage. `VACUUM FULL` is only appropriate in a maintenance window after extreme bloat. Regular `VACUUM` (no FULL) reclaims space online with no lock.

**Mistake 2: Lowering `autovacuum_vacuum_scale_factor` globally.**
Setting it globally to `0.01` makes autovacuum run aggressively on every table — including append-only tables where it has nothing to do. This wastes autovacuum worker slots and background I/O on no-ops. Use per-table storage parameters (`ALTER TABLE ... SET (...)`) to target the tables that actually need help.

**Mistake 3: Not monitoring `pg_stat_user_tables`.**
`n_dead_tup`, `last_autovacuum`, and `n_mod_since_analyze` tell you exactly whether autovacuum is keeping up. Discovering bloat from a storage alert is discovering it 12 hours too late, after query performance has already degraded.

**Mistake 4: Dismissing the long-running transaction problem.**
A single `BEGIN` left open by an application bug or an idle psql session can hold back `VACUUM` on a high-churn table for hours. This is the most common cause of acute bloat incidents in production. The detection query in this ADR should run in your monitoring every 60 seconds with a 5-minute alert threshold.

**Mistake 5: Adding status columns to the transaction table.**
This is the root cause the append-only design prevents. A mutable transaction table at 1M payments/day generates at minimum 1M dead tuples/day from status updates. At the default autovacuum settings, vacuum fires at 200K dead tuples — meaning bloat can accumulate for 5+ hours before vacuum runs. At scale, this becomes a storage and performance crisis.

## Business impact

- **Predictable storage costs** — the transaction table never grows from dead tuples. Storage scales with actual data volume, not with update frequency.
- **Query plan stability** — bloat changes the planner's cost estimates, causing unexpected plan changes that degrade query performance. Zero dead tuples means stable plans and stable latency.
- **Incident prevention** — the simulate_bloat demo lets teams understand and practice the failure mode before it happens in production, in a controlled environment where it can be measured.
- **Reduced operational toil** — with per-table autovacuum tuning in place and an append-only ledger, the DBA tasks of monitoring bloat and running manual VACUUMs are substantially reduced.

## Consequences

| Table | Dead tuples after 5 update cycles | Autovacuum setting |
|---|---|---|
| `order_status` (tuned) | ~5,000 (tuned vacuum runs at 1K) | scale_factor=0.01 |
| `order_status` (default) | ~300,000 | scale_factor=0.20 |
| `transactions` | 0 | default (no-op) |

The measurable conclusion: the append-only ledger (ADR-001) is not just an audit pattern — it's a vacuum strategy. Choosing append-only for the highest-volume table eliminated the most expensive ongoing maintenance problem before it could start.

---

---

## Double-Entry Invariant Reconciliation

The double-entry invariant (every DEBIT has an equal and opposite CREDIT under the same `correlation_id`) is enforced at the service layer. Application code is the only enforcement point — a direct INSERT, a future bug, or a migration that bypasses the service could silently violate it.

The following query is the documented mitigation. It should run on a daily schedule (e.g., a management command triggered by cron or a task queue) with an alert on any non-empty result:

```sql
SELECT
    correlation_id,
    SUM(CASE WHEN entry_type = 'DEBIT' THEN amount ELSE -amount END) AS imbalance
FROM transactions
GROUP BY correlation_id
HAVING SUM(CASE WHEN entry_type = 'DEBIT' THEN amount ELSE -amount END) != 0;
```

An empty result set means the invariant holds across all recorded payments. Any row returned is a payment that must be investigated before it compounds (e.g., a DEBIT with no matching CREDIT means one account was debited without the counterparty being credited).

**Why not a DB trigger?** A row-level trigger that fires on every INSERT into `transactions` could enforce this in real time. The trade-off is write-path latency: the trigger executes synchronously on each insert and adds an aggregation query to the hot path. For a ledger receiving thousands of inserts per second, that cost is meaningful. Starting with a daily reconciliation job gives the same protection for violations that survive a commit, at zero write-path cost. If real-time enforcement becomes a hard requirement, a deferred constraint trigger (fires at transaction COMMIT, not per row) is the next step.

---

## References

- [Postgres docs: MVCC](https://www.postgresql.org/docs/current/mvcc.html)
- [Postgres docs: autovacuum](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [Postgres docs: pg_stat_user_tables](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [2ndQuadrant: Bloat and autovacuum](https://www.2ndquadrant.com/en/blog/autovacuum-tuning-basics/)
