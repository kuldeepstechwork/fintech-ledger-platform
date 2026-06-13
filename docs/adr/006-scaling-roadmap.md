# ADR 006 (Synthesis) — Scaling Roadmap: From This Repo to 5M Transactions/Hour

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  
**Builds on:** ADR-001 through ADR-005

---

## Context

This document is a synthesis of the full series: what was built, why it was built in this order, and what the roadmap looks like for orders-of-magnitude more scale.

This is not a plan to implement all of these steps. It is a documented framework for reasoning about *when* to reach for each tool, grounded in the system that was actually built.

---

## Current state (post-Weekend-6)

**What's built:**
- Append-only double-entry ledger (partitioned monthly)
- Idempotent `POST /transactions/` API with `SELECT FOR UPDATE` serialization
- PgBouncer connection pooling in transaction mode
- Read replica routing for history queries
- Composite, partial, and covering indexes on the history query
- WAL archiving + PITR scripts + tested runbook
- 1M+ row seed dataset with EXPLAIN ANALYZE at each index stage
- Autovacuum tuning demo with bloat measurement

**Estimated throughput:** 3,000-10,000 transactions/hour on a single Postgres node with a single Django process, limited by:
1. Single-node Postgres write throughput (~5,000-15,000 writes/second, depending on hardware)
2. Connection saturation (addressed by PgBouncer)
3. Synchronous HTTP response (blocked on DB transaction)

---

## Decision framework: ordered steps

Each step below is ordered by: (impact on throughput) vs. (complexity introduced). The principle is **delay complexity until you can measure it paying off**.

### Step 1: Vertical scale + `postgresql.conf` tuning
**When:** Before anything else. A single well-tuned Postgres instance on appropriate hardware handles 50K+ tx/hour for most workloads.  
**Complexity:** Low (config file changes, no code changes).  
**Risk:** None.

### Step 2: Read replica routing (done ✓)
**When:** When the primary's I/O is dominated by reads, not writes.  
**Complexity:** Low (Django DATABASE_ROUTERS).  
**Risk:** Read-after-write consistency — solved by the routing rule in ADR-002.

### Step 3: Async transaction settlement
**When:** HTTP response time is unacceptable at high write concurrency, OR when hot-row contention on popular accounts blocks the DB.  
**Complexity:** Medium (message queue, consumer workers, webhook/polling API).  
**Risk:** Eventual consistency contract change — clients get 202 instead of 201 with final status.

### Step 4: OLAP separation (logical replication)
**When:** Analytics/reporting queries are measurably impacting primary OLTP performance, even with replicas.  
**Complexity:** Medium (logical replication setup, separate analytics DB).  
**Risk:** Replication lag for analytics (acceptable for batch reporting).

### Step 5: Horizontal sharding by account_id
**When:** Step 1-3 exhausted; single-node write throughput is the bottleneck.  
**Complexity:** High (routing layer, cross-shard 2PC or saga pattern).  
**Risk:** Cross-account payments require distributed transactions — significant complexity budget.

### Step 6: Citus
**When:** Sharding by account_id is proven necessary and the operational overhead of N separate Postgres instances is too high.  
**Complexity:** High (Citus cluster management, distribution key locked in).  
**Risk:** Cross-shard aggregations become scatter-gather; some query patterns break.

---

## Why this order matters

The order is not arbitrary. Each step is a prerequisite for the next:
- You cannot productively shard until you've exhausted single-node tuning — premature sharding adds complexity without headroom to debug it.
- You cannot do async settlement without idempotency keys — and those were built in ADR-001.
- You cannot do OLAP separation without WAL archiving — and that was built in ADR-005.
- You cannot do Citus without partitioning being already in place — Citus uses the same partition infrastructure.

The decisions in ADR-001 through ADR-005 were not just "good practices." They were the prerequisites for every scaling step in this roadmap.

---

## Where engineering teams go wrong at this level

**Mistake 1: Treating scaling as a separate phase.**
Teams build the system first, then "add scalability later." But idempotency keys, partitioning, and WAL archiving are architectural properties that cannot be retrofitted cheaply. Adding partitioning to a 500M-row live table is a multi-day migration event. Adding idempotency keys to a payment API that's already in production requires client SDK changes and a flag day. These must be built from the start.

**Mistake 2: Not having the "when to shard" conversation before it's urgent.**
The decision to shard is ideally made at 30% of the single-node capacity ceiling — when there's room to plan, migrate, and test. Making it at 95% capacity is a crisis. The decision tree in this ADR gives the "when" condition for each step. The team should know where they are in this progression at all times.

**Mistake 3: Optimizing for the wrong bottleneck.**
A "slow payments API" could be caused by: connection exhaustion (fix: PgBouncer), missing indexes (fix: EXPLAIN ANALYZE), table bloat (fix: VACUUM + append-only design), hot-row contention (fix: async settlement), or genuine throughput limits (fix: sharding). Sharding is the most expensive fix and solves only the last problem. Measure first.

**Mistake 4: Conflating write throughput with read throughput.**
The problem at each scale level is different. At 50K tx/hr, the bottleneck is usually read volume on the primary (fix: read replica). At 200K tx/hr, it's write concurrency (fix: async settlement). At 2M tx/hr, it's single-node write throughput (fix: sharding). The same symptom ("the API is slow") has different root causes at different scales.

## Business impact

- **Technology decisions made in this repo prevent the need for emergency architectural changes** at 10×, 100×, and 1,000× current volume — each decision is a prerequisite for the next scaling step.
- **The scaling roadmap is a product conversation**, not just a technical one. "We can handle 200K tx/hr with async settlement" is a product decision about whether to use synchronous or asynchronous payment confirmation. Having this conversation early — before it's urgent — is an engineering leadership responsibility.
- **Premature sharding is the most expensive architectural mistake** in payments engineering. Teams that shard prematurely spend 6-12 months stabilizing distributed transaction handling, cross-shard saga patterns, and distributed monitoring — work that PgBouncer + async settlement could have deferred by 2-3 years.
- **Each step in the decision tree is independently justifiable** — PgBouncer has value even without a read replica; the read replica has value even without async settlement. You can stop at any point and have a production-worthy system.

## What this proves

An architect who can articulate this ordered framework — with the specific "when" condition for each step — is demonstrating:
1. They understand the bottleneck at each stage (connection pressure → read/write imbalance → write concurrency → single-node limits → cross-node limits).
2. They have a preference ordering that minimizes premature complexity.
3. Their prior decisions were deliberate prerequisites, not coincidental choices.

That is the difference between "I know Postgres" and "I can design a payments platform."

---

## References

- Full scaling document: [docs/SCALING.md](../SCALING.md)
- [ADR-001](001-double-entry-ledger-partitioned.md): Foundation — append-only + partitioning + idempotency
- [ADR-002](002-read-replica-pgbouncer.md): Connection pooling + read replica routing
- [ADR-003](003-indexing-strategy.md): Index design for the history query
- [ADR-004](004-autovacuum-tuning.md): Autovacuum and the append-only payoff
- [ADR-005](005-pitr-strategy.md): Backup strategy and PITR
