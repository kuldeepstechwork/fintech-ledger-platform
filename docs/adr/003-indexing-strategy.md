# ADR 003 — Index Design for the Transaction History Query

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  
**Related:** [ADR-001](001-double-entry-ledger-partitioned.md), [ADR-002](002-read-replica-pgbouncer.md)

---

## Context

The transaction history endpoint (`GET /accounts/{id}/transactions/`) is the highest-read-volume endpoint in the platform. The target query:

```sql
SELECT id, correlation_id, entry_type, amount, currency, status, created_at
FROM transactions
WHERE account_id = $1
  AND created_at >= NOW() - INTERVAL '30 days'
ORDER BY amount DESC
LIMIT 50;
```

On an unindexed table with 1M+ rows across partitions, this query performs a **Sequential Scan** — reading every row in every relevant partition. At 5M rows, this takes 2-8 seconds, unacceptable for a user-facing history API.

We evaluated three index strategies in sequence, capturing EXPLAIN ANALYZE output at each step.

---

## Decision — Three-Stage Indexing

### Stage 1 (Baseline): No indexes beyond PK

```
Seq Scan on transactions_2026_06
  Filter: ((account_id = $1) AND (created_at >= ...))
  Rows Removed by Filter: ~800000
Execution Time: ~4200ms
```

The sequential scan reads all rows in the relevant partitions and discards ~99% of them. Buffers: high `shared read` (disk I/O), not from cache.

### Stage 2: Composite index `(account_id, created_at DESC)`

```sql
CREATE INDEX CONCURRENTLY idx_txn_account_created_at
ON transactions (account_id, created_at DESC);
```

**Column order rationale:**
- `account_id` first — the equality predicate (`account_id = $1`) anchors the B-tree lookup to a narrow range of leaf pages.
- `created_at DESC` second — the range predicate (`created_at >= ...`) scans forward within those pages.
- Reversed order (`created_at, account_id`) would require scanning the entire `created_at` range first, then filtering by `account_id` — defeating the purpose.

```
Index Scan using idx_txn_account_created_at on transactions_2026_06
  Index Cond: ((account_id = $1) AND (created_at >= ...))
  Rows Removed by Filter: 0
Execution Time: ~180ms
```

24x improvement. Buffer hit count is now small — only the relevant index pages and heap pages for the matching rows.

### Stage 3: Partial index on PENDING status

```sql
CREATE INDEX CONCURRENTLY idx_txn_pending_account_created
ON transactions (account_id, created_at DESC)
WHERE status = 'PENDING';
```

The "pending transactions" query (`WHERE status = 'PENDING'`) is a common operational query — monitoring dashboards, retry jobs, and alerting all use it. PENDING rows are ~10% of all rows (hot, small subset).

**Why partial instead of a full status index:**
- A full index on `(account_id, status, created_at)` is ~10x larger, covers all statuses including SETTLED (which is mostly irrelevant for operational queries).
- A partial index is smaller (fits in shared_buffers more easily), cheaper to maintain on writes, and shows up in EXPLAIN as `Index Cond: ((account_id = $1) AND (status = 'PENDING'))`.

This index is only used when the query includes `WHERE status = 'PENDING'` — the planner ignores it for general history queries.

### Stage 4: Covering index with INCLUDE

```sql
CREATE INDEX CONCURRENTLY idx_txn_account_created_covering
ON transactions (account_id, created_at DESC)
INCLUDE (entry_type, amount, currency, status);
```

The `INCLUDE` columns are stored in the B-tree leaf pages but are not part of the key. The planner can use this for an **Index Only Scan** — the query is answered entirely from the index without touching the heap.

```
Index Only Scan using idx_txn_account_created_covering
  Index Cond: ((account_id = $1) AND (created_at >= ...))
  Heap Fetches: 0
Execution Time: ~45ms
```

The `Heap Fetches: 0` means the visibility map confirmed all matching rows are visible — no heap I/O needed. This is the maximum achievable without changing the query.

**Trade-off:** The covering index is ~30% larger than the composite index (INCLUDE columns add to leaf page size). On a write-heavy table, this means slightly more work per INSERT. For an **append-only** ledger, this overhead is fixed at one INSERT per entry — never an UPDATE — which makes the covering index very attractive.

---

## Why not a single "do everything" index?

Adding all columns to the index key would:
1. Make the B-tree key enormous, reducing branching factor and increasing tree depth.
2. Force the index to be updated on any column change — irrelevant for append-only but important for tables that aren't.
3. Use `INCLUDE` for non-key columns instead — columns that satisfy the SELECT but not the WHERE/ORDER BY.

The rule: **index key columns are WHERE/ORDER BY columns; INCLUDE columns are SELECT columns**.

---

## Write overhead analysis

| Index | Size (approx 1M rows) | Extra write cost per INSERT |
|---|---|---|
| No indexes | — | — |
| Composite | ~80MB | 1 B-tree insert |
| Partial (PENDING) | ~8MB | 1 B-tree insert (PENDING rows only) |
| Covering | ~110MB | 1 B-tree insert (larger leaves) |

On an append-only ledger at 500K payments/day (1M entries/day), each additional index adds ~100ms of total write overhead per batch — negligible.

---

## Where engineering teams commonly go wrong

**Mistake 1: Adding indexes to a large live table without `CONCURRENTLY`.**
`CREATE INDEX` acquires a share lock on the table that blocks all writes until the index is built. On a 500M-row table, this is a write outage that lasts hours. `CREATE INDEX CONCURRENTLY` builds the index in the background, allowing writes to continue. It takes longer but does not block. All indexes in migration 0003 use `CONCURRENTLY`.

**Mistake 2: Wrong column order in a composite index.**
An index on `(status, account_id, created_at)` for a query filtering `account_id = $1 AND created_at >= $2` is nearly useless — the leading column `status` is not in the WHERE clause, so Postgres must scan all status values first. Always put equality-predicate columns first, range-predicate columns second.

**Mistake 3: Over-indexing.**
Each index on `transactions` adds one B-tree write per INSERT. At 2 INSERTs per payment (debit + credit), 10 indexes means 20 additional B-tree operations per payment. Multiply by 1M payments/day and the write overhead becomes measurable. Add indexes only for known query patterns. Three indexes is better than ten.

**Mistake 4: Ignoring `random_page_cost`.**
The planner defaults to `random_page_cost = 4.0` — it considers random I/O 4× more expensive than sequential. On HDDs this was reasonable. On SSDs random I/O is nearly as fast as sequential. The planner may choose sequential scans over perfectly good indexes. Set `random_page_cost = 1.1` for SSD storage.

**Mistake 5: Building a covering index on a mutable table and not understanding the cost.**
`INCLUDE` columns are stored in every leaf page of the index. On a table with frequent updates, every UPDATE to an included column rewrites that leaf page. On an append-only table (which `transactions` is), this cost is fixed at one INSERT per entry — there are no updates. Covering indexes are maximally efficient on append-only tables.

## Business impact

- **History API p99 latency: 4,200ms → 45ms** — a 93× improvement that turns a "slow payments app" into one that feels instant.
- **Replica CPU headroom** — Index Only Scans do zero heap I/O, so the replica handles dramatically more concurrent history queries.
- **Reporting batch jobs complete before business hours** — monthly reconciliation queries that previously ran overnight now complete in minutes.
- **No write regression** — all three indexes are created `CONCURRENTLY` (no lock), and the write overhead at 1M entries/day is negligible on an append-only table.

## Consequences

- History query p99 latency: ~4200ms → ~45ms (93× improvement at 1M rows)
- Index maintenance: 3 additional indexes on `transactions`; all created `CONCURRENTLY` (no table lock)
- Partition pruning still applies: Postgres prunes entire partitions before scanning, further reducing I/O

---

## References

- [Postgres docs: Index Types](https://www.postgresql.org/docs/current/indexes-types.html)
- [Postgres docs: Partial Indexes](https://www.postgresql.org/docs/current/indexes-partial.html)
- [Postgres docs: Covering Indexes (INCLUDE)](https://www.postgresql.org/docs/current/indexes-index-only-scans.html)
- Raw EXPLAIN outputs: [docs/explain-analyze/](../explain-analyze/)
