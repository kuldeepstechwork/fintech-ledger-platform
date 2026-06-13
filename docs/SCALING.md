# Scaling Roadmap: From This Repo to Millions of Transactions per Hour

This document describes the forward-looking architecture: what would need to change if this platform needed to handle 5M transactions/hour, and in what order those changes should be made.

**Current state:** A single Django service, one Postgres primary + read replica, PgBouncer pooling, monthly partitioned ledger, WAL archiving.

Estimated throughput at current state: ~3,000-10,000 transactions/hour (on reasonable hardware, limited by single-node Postgres write throughput and Django connection concurrency).

---

## Decision tree: when to reach for each tool

```
Current: ~10K tx/hour
│
├─ Step 1: Vertical scale + connection tuning         → ~50K tx/hour
│   Max PgBouncer pool size, tune work_mem,
│   shared_buffers, checkpoint_completion_target
│
├─ Step 2: Read replica + query routing (done ✓)      → Write path unchanged
│   History/reporting → replica
│   Reduces primary I/O, buys headroom for writes
│
├─ Step 3: Async transaction settlement               → ~200K tx/hour
│   Decouple HTTP response from DB write:
│   API writes to Kafka/SQS, returns 202 Accepted
│   Worker processes the ledger write
│   Idempotency key ensures exactly-once processing
│
├─ Step 4: Postgres partitioning is already in (✓)    → Archival enabled
│   Detach old monthly partitions to archive tables
│   or ship to S3/data warehouse for analytics
│
├─ Step 5: Dedicated analytics replica                → OLTP/OLAP separation
│   Logical replication of transactions table
│   to a separate Postgres instance (or Redshift/BigQuery)
│   OLTP primary never touched by report queries
│
├─ Step 6: Horizontal write sharding                  → ~2M+ tx/hour
│   Shard by account_id (hash or range)
│   Each shard is an independent Postgres instance
│   Application routing layer: account_id → shard
│   Cross-shard transactions require 2-phase commit
│   or saga pattern (new complexity)
│
└─ Step 7: Citus (distributed Postgres)               → ~5M+ tx/hour
    Distribute transactions table across Citus workers
    by distribution key = account_id
    Worker nodes can be added horizontally
    Cross-node writes: Citus handles internally
    Trade-off: limited cross-shard transactions
```

---

## Step 1: Vertical scale + tuning (do this first)

Before sharding anything, maximize single-node throughput. Common wins:

```sql
-- postgresql.conf tuning for a write-heavy ledger
shared_buffers = 8GB                    -- 25% of RAM
wal_buffers = 256MB
checkpoint_completion_target = 0.9     -- spread checkpoint I/O
synchronous_commit = on                -- never compromise durability for payments
max_connections = 100                  -- keep this LOW; let PgBouncer handle the rest
work_mem = 16MB                        -- per sort/hash operation
```

PgBouncer pool size: `(available_cores × 2) + spindle_count` is a rough heuristic. For SSD, `(cores × 2)` is usually right. Run the load test to find the knee of the curve.

---

## Step 3: Async transaction settlement (most impactful next step)

The current synchronous API blocks the HTTP response until:
1. Idempotency key is locked.
2. Accounts are locked (`SELECT FOR UPDATE`).
3. Ledger entries are written.
4. Balances are updated.
5. Idempotency key is marked COMPLETE.

All of this under one database transaction. At high concurrency, this creates hot-row contention on popular accounts.

The async pattern:

```
Client → POST /transactions/     (fast response: 202 Accepted)
              ↓
         Kafka topic: payment.requested
              ↓
         Worker: consume event, execute DB transaction
              ↓
         Kafka topic: payment.settled (or payment.failed)
              ↓
         Client: webhook or polling GET /transactions/{id}/status
```

The idempotency key now covers the event, not the DB transaction. The worker uses the same `SELECT FOR UPDATE` pattern. The API call returns in <10ms regardless of DB load.

**Trade-off:** Eventual consistency. The client gets a 202 before the payment is confirmed. Suitable for most B2B payment flows; not suitable for point-of-sale where the merchant needs immediate confirmation.

---

## Step 6: Sharding (when you need it, you'll know)

When a single Postgres primary cannot sustain the write load, sharding distributes writes across N databases.

**Shard key choice:** `account_id` (not `transaction_id`). Why:
- Transactions always involve two accounts — routing by account keeps both ledger entries for a payment on the same shard.
- All history for an account is on one shard — no cross-shard aggregation for the common case.
- Cross-account payments (different shards) require a distributed transaction (2PC) or a saga — this is the new complexity budget.

**When NOT to shard:**
- When you haven't exhausted vertical scaling.
- When async decoupling would achieve the throughput target more cheaply.
- When your write patterns are already partition-prunable (monthly partitioning already provides physical write separation by time).

---

## Step 7: Citus

[Citus](https://www.citusdata.com/) extends Postgres with a distribution layer. The `transactions` table is distributed by `account_id`:

```sql
SELECT create_distributed_table('transactions', 'account_id');
```

Citus automatically routes writes to the correct worker node and handles co-located joins (transactions for the same account are on the same worker). The Django ORM and DRF code is unchanged — Citus is transparent to the application layer.

**Trade-off:** Cross-shard aggregations (e.g., `SELECT SUM(amount) FROM transactions GROUP BY currency`) require a scatter-gather across all workers. These queries belong on the analytics replica, not the OLTP path.

---

## The decisions already made that support this roadmap

| ADR | Decision | How it supports scaling |
|---|---|---|
| ADR-001 | Append-only ledger | Zero dead tuples → clean WAL → easier sharding |
| ADR-001 | Monthly partitioning | Partition detach for archival; partition key is shard-friendly |
| ADR-001 | Idempotency keys | Works unchanged with async and sharded architecture |
| ADR-002 | PgBouncer | Connection overhead already solved; won't be the bottleneck |
| ADR-002 | Read replica routing | Analytics queries already off the primary |
| ADR-003 | Covering indexes | Index-only scans survive on sharded worker nodes |
| ADR-004 | Append-only design | Reinforces: no VACUUM pressure on the highest-volume table |
| ADR-005 | WAL archiving | Continuous WAL stream is the prerequisite for Citus replication |

---

## Where engineering teams go wrong at scale

### Premature sharding
The most expensive mistake in payments engineering. Teams reach for sharding the moment they see query latency increase, without checking whether the root cause is connection exhaustion, missing indexes, or a long-running transaction blocking autovacuum. Sharding introduces cross-shard transaction complexity, distributed saga patterns, and operational overhead that takes months to stabilize. A well-tuned single Postgres node with PgBouncer handles 50,000+ transactions/hour — most fintechs do not exceed this for years.

**Rule:** Exhaust Steps 1–3 (vertical tuning, read replica, async settlement) before adding infrastructure. Measure the bottleneck; don't guess.

### Skipping async settlement
Teams want synchronous confirmation ("was the payment accepted?") and resist the 202 Accepted pattern. At high concurrency, the synchronous path creates hot-row contention: two payments involving the same high-volume merchant account queue behind each other on the `SELECT FOR UPDATE` lock. At 10,000 concurrent requests to the same account, the queue depth becomes the bottleneck.

The async pattern returns in <10ms regardless of database load. The idempotency key built in ADR-001 makes it safe — the worker that processes the event uses the same `SELECT FOR UPDATE` mechanism and the exactly-once guarantee is preserved.

### Wrong shard key
Teams shard by `transaction_id` (a natural choice, since it's the primary key). Every query for "all transactions for account X" then requires a scatter-gather across all shards. The entire purpose of sharding — locality — is lost. The correct shard key is `account_id`, which keeps all history for an account on one shard and makes the 99th percentile query (history for a single account) a single-shard operation.

### Not separating OLAP from OLTP early enough
Analytics queries ("total payment volume by currency, by month, last 3 years") are full-table scans by nature. Running them on the primary — even with good indexes — evicts write-path data from shared_buffers and causes query plan instability. This should be resolved with logical replication to an analytics instance before it causes a primary performance incident.

### Choosing Citus before exhausting single-node options
Citus is powerful but operationally complex. It requires Postgres expertise to operate, adds a coordination layer for cross-node queries, and locks in the distribution key permanently (changing it requires a table rebuild). It is the right choice when a single node truly cannot sustain write volume. It is the wrong choice as a first response to a performance problem that could be solved with an index or a pool size change.

---

## What this repo does NOT cover (and why)

- **ISO 20022 message format**: The public spec is complex. A generic pacs.008-inspired module would be valuable, but the compliance nuances belong in a dedicated post/repo.
- **Multi-currency FX**: Cross-currency payments require a rate table, settlement currency conversion, and rounding handling. Out of scope here but the ledger schema supports it (currency is per-entry, not per-account).
- **Fraud scoring**: Real-time ML scoring adds a latency budget on the payment path. The async architecture (Step 3) is the prerequisite — score the payment asynchronously before settling.
- **Saga pattern implementation**: Cross-shard payments with compensating transactions are referenced in this doc but not implemented. Adding this would require a message broker and a separate series.
- **Connection pool sizing calculator**: The `(cores × 2)` heuristic is a starting point. The right pool size is empirically measured with the load test script — the README explains how.
