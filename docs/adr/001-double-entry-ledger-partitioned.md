# ADR 001 — Double-Entry Ledger + Monthly Partitioning + Idempotency Keys for Payment Transactions

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  

---

## Context

We are building a payment processing platform that must:

1. Record every money movement with an auditable, tamper-evident history.
2. Handle high write volume without causing table bloat that degrades query performance over time.
3. Survive client retries (network timeouts, dropped connections) without double-posting funds.
4. Support month-by-month reporting and archival with minimal query complexity.

The core design decisions are: **double-entry ledger** (append-only), **monthly RANGE partitioning**, and **idempotency keys with SELECT FOR UPDATE serialization**.

---

## Decision 1 — Append-Only Double-Entry Ledger

### What we chose
Every payment creates exactly **two rows** in the `transactions` table:
- A **DEBIT** entry on the source account (`entry_type = 'DEBIT'`)
- A **CREDIT** entry on the destination account (`entry_type = 'CREDIT'`)

Both rows share a `correlation_id` UUID that groups them as one logical payment. Rows are **never updated or deleted** after being written (append-only).

### Why not a single-row "transfer" model?
A single-row model (`source → dest, amount`) is simpler to read but conflates two account perspectives into one row. With double-entry:
- Balance for any account is always `SUM(credits) - SUM(debits)` — auditable from first principles.
- Any reconciliation discrepancy (total debits ≠ total credits) is immediately visible as data corruption, not a business logic bug.
- Reversal is a new pair of rows, not a negative update — the original transfer is preserved in history.

### Why append-only matters for Postgres (MVCC / dead tuples)
Postgres uses **Multi-Version Concurrency Control**: every `UPDATE` keeps the old row version (a "dead tuple") alongside the new one until `VACUUM` reclaims it. A table with frequent updates accumulates dead tuples that:
- Bloat table and index size.
- Slow sequential scans and index lookups (more pages to read).
- Require aggressive `VACUUM` tuning to stay ahead of bloat.

An **append-only** ledger has effectively zero dead tuples. `INSERT` never creates a dead tuple; only `DELETE` and `UPDATE` do. This means:
- `autovacuum` is a no-op on the transaction table.
- Storage stays predictable as volume grows.
- `EXPLAIN ANALYZE` on balance queries shows stable I/O costs over time.

### Trade-offs accepted
- Balance reads require a `SUM` aggregation (mitigated by caching balance on the `accounts` table, updated atomically in the same transaction).
- Slightly more storage per payment (two rows instead of one).

---

## Decision 2 — Monthly RANGE Partitioning on `created_at`

### What we chose
The `transactions` table is a **partitioned table** in Postgres, using `PARTITION BY RANGE (created_at)` with one partition per calendar month (e.g., `transactions_2026_06`, `transactions_2026_07`).

### Why partition at all?
At scale, a single unpartitioned transaction table becomes:
- Slow to query for date-range reports (all data in one heap, full index scan even with a B-tree index).
- Slow to archive or purge (deleting rows from a heap is expensive and bloat-inducing).
- A single point of lock contention for DDL changes.

With partitioning:
- Postgres can **prune partitions** for date-range queries — a report for June 2026 reads only `transactions_2026_06`, not the entire table.
- **Archival = detaching a partition**: `ALTER TABLE transactions DETACH PARTITION transactions_2024_01` moves the January 2024 data to a standalone table in milliseconds, with no row movement.
- Indexes are smaller (per-partition), making index scans faster.

### Why monthly, not by year or by account?
- **Yearly**: partitions grow too large; partition pruning for monthly reports still scans a full year.
- **Daily**: too many partitions (Postgres recommends staying under ~1000); DDL overhead for partition management becomes significant.
- **Monthly**: natural fit for billing cycles and reporting periods; manageable partition count (12/year × N years); aligns with how operations teams think about data.
- **By account** (hash partitioning): better for point lookups by account ID but loses date-range pruning entirely — bad for reporting, archival, and the append-only write pattern.

### Partition maintenance
A management command (`create_transaction_partitions`) is run on the 25th of each month to pre-create the next two months' partitions. Pre-creation matters: if Postgres receives a write and no partition covers the value, the insert fails with `no partition of relation "transactions" found for row`.

### Trade-offs accepted
- `created_at` must be part of the primary key (Postgres requirement for partitioned tables), making the PK composite `(id, created_at)`.
- Django ORM does not manage partitions natively; partition creation is via raw SQL in a migration and the management command.
- Foreign key references to `transactions` from other tables require including `created_at` in the FK or using an alternative lookup pattern.

---

## Decision 3 — Idempotency Keys with SELECT FOR UPDATE

### What we chose
Every `POST /transactions/` request requires an **`Idempotency-Key: <uuid>`** header. The server:
1. Acquires a `SELECT FOR UPDATE` lock on the `idempotency_keys` row.
2. If `state = COMPLETE`, returns the cached response immediately (replay).
3. If the row doesn't exist, creates it (`state = PROCESSING`), executes the transfer, then marks it `COMPLETE` and stores the response.
4. If the same key is submitted with a different request body (different `request_fingerprint`), returns HTTP 422.

### Why idempotency keys are necessary
Payment APIs face a fundamental problem: **the client cannot know whether a failed request was processed or not**. A timeout could mean:
- The request never reached the server → safe to retry.
- The server processed it but the response was lost → retrying would double-charge.

Without idempotency keys, the safe answer is "never retry" — which makes payment systems fragile. With idempotency keys, the client retries freely and the server guarantees exactly-once execution.

### Why SELECT FOR UPDATE (not application-level locking)
Using a database-level advisory lock or application-level cache (Redis) introduces distributed state. `SELECT FOR UPDATE` on the `idempotency_keys` row:
- Is atomic with the transaction that writes the ledger entries — no window where the key is "unlocked" between check and write.
- Automatically releases when the transaction commits or rolls back.
- Serializes concurrent requests with the same key at the database layer, which is already the serialization point for the balance update.

The idempotency check and the ledger writes share one `ATOMIC` database transaction, so there is no partial state possible.

### Trade-offs accepted
- Adds one `SELECT FOR UPDATE` + one `UPDATE` per request on the hot path.
- `idempotency_keys` table grows without bound; old keys should be pruned after a retention window (e.g., 24 hours).
- The fingerprint check (SHA-256 of the request body) means key reuse with a different amount returns an error rather than silently applying the new amount — this is intentional and matches Stripe's behavior.

---

## Where engineering teams commonly go wrong

### On double-entry

**Mistake: Adding a `status` column to the transaction row and updating it.**
Teams reach for this because it models the real workflow ("a payment goes PENDING → SETTLED"). The outcome: at 1M payments/day, the transaction table generates 1M dead tuples per day from status updates. autovacuum cannot keep up. After 30 days, storage has ballooned by tens of GB of dead data that is invisible to queries but occupies real pages.

**Fix:** Status transitions belong in a separate mutable table (`order_status`). The ledger records immutable facts; status tracks current state. Never conflate the two.

**Mistake: Soft-deleting transactions** with `is_deleted = True`. This also generates dead tuples and breaks the append-only contract. A reversal should be a new pair of rows (REVERSAL_DEBIT + REVERSAL_CREDIT) referencing the original `correlation_id`. The original payment stays in history forever.

**Mistake: Not checking the double-entry invariant automatically.** Teams build reconciliation jobs that compare against external systems. With double-entry, `SUM(debits) != SUM(credits)` is a bug in your own code — it should alert and page, not require a manual investigation.

### On partitioning

**Mistake: Adding partitioning to an existing large table.**
This is a multi-hour migration with a lock or a complex live migration (create new table, copy data, swap names, rebuild FKs). On a 500M-row table this is an all-day event. Starting partitioned on day one costs almost nothing.

**Mistake: Not pre-creating partitions.**
An INSERT with a `created_at` value that has no matching partition fails immediately with `ERROR: no partition of relation "transactions" found for row`. This is an outage at midnight on the first of each month. The `create_transaction_partitions` management command prevents this.

**Mistake: Choosing the wrong partition key.**
Partitioning by `account_id` (hash) gives fast point-lookups but destroys date-range pruning. Monthly reports scatter-gather across all partitions. Archival is impossible without a date range. Partition by the column that drives both queries and aging — `created_at`.

### On idempotency

**Mistake: Redis-based idempotency without atomic coupling to the DB write.**
Redis and Postgres can diverge. Redis TTL can expire mid-payment. Redis can be unavailable. The key–payment relationship must be atomic — use `SELECT FOR UPDATE` in the same transaction as the ledger writes.

**Mistake: Idempotency keys that never expire.**
At 1M payments/day, the `idempotency_keys` table grows by 1M rows/day. After a year: 365M rows. Add a cleanup job: `DELETE FROM idempotency_keys WHERE created_at < NOW() - INTERVAL '48 hours'`.

---

## Business impact

| Decision | Business outcome |
|---|---|
| Append-only ledger | Regulatory audits pass; finance reconciliation is automated; storage grows predictably |
| Zero dead tuples | No storage bloat at scale; query plans stay stable; autovacuum has nothing to do |
| Monthly partitioning | Monthly reports run in milliseconds; archival is a metadata operation; data retention is a schedule |
| Idempotency keys | Zero double-charges on network retries; client SDKs can retry aggressively; PCI compliance |
| `SELECT FOR UPDATE` | Atomic idempotency — no race condition between check and write; no Redis dependency |

---

## Consequences

| Property | Result |
|---|---|
| Auditable history | Complete — every state is in the ledger; nothing is overwritten |
| Write throughput | High — append-only, no dead-tuple bloat |
| Date-range queries | Efficient — partition pruning eliminates irrelevant months |
| Archival | Cheap — `DETACH PARTITION` is metadata-only |
| Retry safety | Guaranteed — idempotency keys + SELECT FOR UPDATE |
| Reconciliation | Trivial — `SUM(debits) = SUM(credits)` invariant |

---

## References

- Postgres docs: [Table Partitioning](https://www.postgresql.org/docs/current/ddl-partitioning.html)
- Postgres docs: [MVCC](https://www.postgresql.org/docs/current/mvcc.html)
- Stripe engineering: [Idempotency](https://stripe.com/blog/idempotency)
- Martin Fowler: [Accounting Patterns](https://martinfowler.com/apsupp/accounting.pdf)
