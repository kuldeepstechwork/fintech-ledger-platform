# Fintech Ledger Platform

A **portfolio project** demonstrating how a payments ledger is designed, scaled, and operated at a Staff/Principal engineering level. Built on **Django + PostgreSQL**, it covers double-entry modeling, monthly partitioning, idempotent payment APIs, connection pooling, indexing strategy, autovacuum tuning, PITR backup and recovery, and a documented scaling path from 10K to 5M transactions/hour.

This is not a tutorial. It is a working system with documented decisions and real trade-offs — written to be read by engineers at any level and understood differently by each.

---

## What this is / what this is NOT

**What this is:**

- A demonstration of architecture decision-making for a payments ledger: double-entry modeling, partitioning, read replicas, connection pooling, indexing strategy, autovacuum tuning, PITR, and a full scaling roadmap
- Built incrementally across 6 weekends, with each stage documented as an Architecture Decision Record (ADR)
- A reference for how engineering decisions compound: each choice is a prerequisite for the next scaling step

**What this is NOT:**

- Not a deployable production system
- No real money moves through it — all data is synthetic, seeded for demonstration purposes
- No authentication, authorization, fraud scoring, or regulatory compliance (PCI DSS, SOC 2) is implemented
- PgBouncer HA, Patroni failover, and multi-region are documented as roadmap items in [ADR-006](docs/adr/006-scaling-roadmap.md) and [SCALING.md](docs/SCALING.md) but not implemented here
- `SECRET_KEY`, credentials, and secrets handling are demo-grade only — do not reuse as-is in a production deployment

---

## Who this is for — and how to read it

| Your role | What you'll get from this repo |
|---|---|
| **Junior / mid-level engineer** | A complete, runnable Django + Postgres project. Follow the Quick Start, run the tests, read the concept explanations to understand *why* code is written this way. |
| **Senior engineer** | The design decisions, trade-offs accepted, and the anti-patterns we deliberately avoided. Read the ADRs alongside the code. |
| **Staff / Principal engineer** | The system-level reasoning: how each decision is a prerequisite for the next scaling step, where the bottlenecks are, and what changes at each order of magnitude. |
| **Solution Architect** | The operational picture: connection topology, failure modes, RPO/RTO targets, and the scaling roadmap from 10K to 5M transactions/hour. |

Read the sections in order the first time. After that, each section stands alone.

---

## The series

Each weekend builds on the previous — start with ADR-001 if you want the full story, or jump to whichever stage is most relevant to you. **If you read nothing else, read the [Scaling Roadmap (ADR-006)](docs/adr/006-scaling-roadmap.md) — it's the capstone argument for the whole project and shows why every earlier decision was a prerequisite.**

| Weekend | Focus | ADR |
|---------|-------|-----|
| 1 | Double-entry ledger, monthly partitioning, idempotent payment API | [ADR-001](docs/adr/001-double-entry-ledger-partitioned.md) |
| 2 | Read replica routing + PgBouncer connection pooling | [ADR-002](docs/adr/002-read-replica-pgbouncer.md) |
| 3 | EXPLAIN ANALYZE case study + composite/partial/covering index design | [ADR-003](docs/adr/003-indexing-strategy.md) |
| 4 | Autovacuum tuning + MVCC bloat demonstration | [ADR-004](docs/adr/004-autovacuum-tuning.md) |
| 5 | Backup strategy, PITR runbook, RPO/RTO targets | [ADR-005](docs/adr/005-pitr-strategy.md) |
| 6 | Scaling roadmap: 10K → 5M tx/hour, ordered decision framework | [ADR-006](docs/adr/006-scaling-roadmap.md) |

---

## What problem this solves

Payment systems have a set of universal, hard requirements:

1. **Every cent must be accounted for** — no money can appear or disappear. Auditors, regulators, and your own reconciliation jobs will check this.
2. **Clients retry failed requests** — a timed-out payment must not become a double charge.
3. **Write volume grows faster than read volume** — the transaction table is the hottest table in any fintech system and will bloat badly if designed wrong.
4. **Reporting and archival are on a monthly cadence** — the data model needs to match how operations teams actually query it.
5. **The system must survive disasters** — a bad migration, a dropped table, or a disk failure cannot mean unrecoverable data loss.

Every engineering decision in this repo is a direct response to one of these requirements.

---

## Quick Start

### Prerequisites

- Docker + Docker Compose
- Python 3.11+
- `pyenv` (recommended) or any Python environment manager

```bash
# 1. Clone the repo
git clone https://github.com/kuldeepstechwork/fintech-ledger-platform
cd fintech-ledger-platform

# 2. Set up Python environment
pyenv virtualenv 3.11.9 fintech-ledger
pyenv activate fintech-ledger

# 3. Install Python dependencies
pip install -r requirements.txt

# 4. Copy environment config
cp .env.example .env
# (defaults work out of the box with docker-compose)

# 5. Start all services (Postgres primary + replica + PgBouncer + MinIO)
docker compose up -d

# 6. Wait for Postgres to be healthy, then run migrations
#    Migration 0002 creates the partitioned transactions table via raw SQL
docker compose ps                  # confirm db-primary is healthy
python manage.py migrate

# 7. Start Django
python manage.py runserver

# 8. Run the test suite
python manage.py test ledger
```

### Verify it works — your first payment

```bash
# Create two accounts
curl -s -X POST http://localhost:8000/api/v1/accounts/ \
  -H "Content-Type: application/json" \
  -d '{"name": "Alice", "currency": "USD"}' | python -m json.tool

curl -s -X POST http://localhost:8000/api/v1/accounts/ \
  -H "Content-Type: application/json" \
  -d '{"name": "Bob", "currency": "USD"}' | python -m json.tool

# Post a payment (copy alice_id and bob_id from the responses above)
curl -s -X POST http://localhost:8000/api/v1/transactions/ \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{
    "source_account_id": "<alice_id>",
    "destination_account_id": "<bob_id>",
    "amount": "250.00",
    "currency": "USD"
  }' | python -m json.tool

# Retry with the SAME Idempotency-Key → identical response, no second debit
# This is the idempotency guarantee at work.
```

### Services started by docker-compose

| Service | Port | Purpose |
|---|---|---|
| `db-primary` | 5432 | Postgres 16 primary — all writes |
| `db-replica` | 5433 | Postgres 16 replica — history/reporting reads |
| `pgbouncer` | 6432 | Connection pooler in front of primary |
| `minio` | 9000/9001 | S3-compatible WAL archive target |

---

## Repository layout

```
fintech-ledger-platform/
├── ledger/                          # Django app — all payments logic
│   ├── models.py                    # Account, Transaction, IdempotencyKey, AuditLog
│   ├── services.py                  # create_payment() — all business logic here
│   ├── views.py                     # Thin HTTP layer, delegates to services
│   ├── serializers.py               # DRF request/response shapes
│   ├── routers.py                   # DATABASE_ROUTERS: primary vs replica
│   ├── tests.py                     # 12 tests covering all invariants
│   ├── migrations/
│   │   ├── 0001_initial.py          # ORM-generated schema
│   │   ├── 0002_partition_transactions.py  # Raw SQL: converts to partitioned table
│   │   ├── 0003_indexes_weekend3.py        # Composite, partial, covering indexes
│   │   └── 0004_order_status_table.py      # Mutable table for bloat demo
│   └── management/commands/
│       ├── create_transaction_partitions.py  # Monthly partition maintenance
│       ├── seed_transactions.py              # Generate 1M+ rows for EXPLAIN demo
│       ├── explain_query.py                  # Capture EXPLAIN ANALYZE output
│       └── simulate_bloat.py                 # MVCC dead-tuple demonstration
├── config/
│   ├── settings.py                  # Django settings — two databases configured
│   └── urls.py                      # Routes /api/v1/ to ledger app
├── docs/
│   ├── adr/                         # Architecture Decision Records (001–006)
│   ├── runbooks/pitr-recovery.md    # Step-by-step disaster recovery
│   ├── explain-analyze/             # Raw EXPLAIN ANALYZE outputs (generated)
│   └── SCALING.md                   # Decision tree: 10K → 5M tx/hour
├── scripts/
│   ├── backup.sh                    # pg_basebackup wrapper
│   ├── pitr_restore.sh              # PITR restore to a target timestamp
│   └── load_test.py                 # Async load test for connection profiling
└── docker-compose.yml               # Full stack: primary, replica, PgBouncer, MinIO
```

---

## System architecture

```
  ┌─────────────────────────────────────────────────────────────────┐
  │                     Django Application                          │
  │                 (gunicorn, N workers per pod)                   │
  │                                                                 │
  │   POST /transactions/     GET /accounts/{id}/transactions/      │
  │   [create_payment()]      [Transaction history — replica path]  │
  └────────────┬──────────────────────────┬────────────────────────┘
               │  writes + idempotency    │  reads (history/reporting)
               │  SELECT FOR UPDATE       │  eventually consistent OK
               ▼                          ▼
  ┌────────────────────┐      ┌──────────────────────────────┐
  │     PgBouncer      │      │       Postgres Replica        │
  │   port 6432        │      │       port 5433               │
  │   pool_size: 25    │      │  (streaming replica in prod;  │
  │   mode: transaction│      │   separate container in demo) │
  └────────────┬───────┘      └──────────────────────────────┘
               │
               ▼
  ┌──────────────────────────────────────────────────────────────┐
  │                    Postgres Primary                           │
  │                    port 5432                                  │
  │                                                               │
  │  Table              Type              Notes                   │
  │  ─────────────────  ────────────────  ──────────────────────  │
  │  accounts           plain heap        SELECT FOR UPDATE path  │
  │  transactions       RANGE partitioned Monthly: 2026_06, ...   │
  │  idempotency_keys   plain heap        SELECT FOR UPDATE lock  │
  │  audit_logs         plain heap        append-only, no updates │
  │  order_status       plain heap        mutable — W4 bloat demo │
  └───────────────────────────┬──────────────────────────────────┘
                              │  WAL stream (continuous)
                              ▼
  ┌──────────────────────────────────────────────────────────────┐
  │            WAL Archive (MinIO / local volume)                │
  │            Base backups (pg_basebackup, daily)               │
  │            PITR target: RPO 5 min / RTO 30 min               │
  └──────────────────────────────────────────────────────────────┘
```

---

## Engineering concepts — what, why, how, and where teams go wrong

The sections below explain every major engineering decision. Each follows the same structure:
- **What** — what we built and what it looks like in code
- **Why** — the problem it solves and the alternatives we rejected
- **How** — the mechanism under the hood
- **Where teams go wrong** — the mistakes this avoids
- **Business impact** — what breaks in production if you skip this

---

### 1. Double-entry ledger (append-only)

#### What

Every payment creates exactly **two rows** in the `transactions` table — a DEBIT on the source account and a CREDIT on the destination. Both rows share a `correlation_id` UUID. Rows are **never updated or deleted**.

```python
# ledger/services.py — _execute_transfer()
debit = Transaction(
    correlation_id=correlation_id,
    account=source,
    entry_type=Transaction.EntryType.DEBIT,
    amount=amount, ...
)
credit = Transaction(
    correlation_id=correlation_id,
    account=destination,
    entry_type=Transaction.EntryType.CREDIT,
    amount=amount, ...
)
Transaction.objects.bulk_create([debit, credit])
```

The **balance invariant**: at any point in time, for the entire system:
```sql
SELECT SUM(amount) FROM transactions WHERE entry_type = 'DEBIT'
  = SELECT SUM(amount) FROM transactions WHERE entry_type = 'CREDIT'
```
If these two numbers ever differ, there is a bug in the code — not a data anomaly you have to investigate. The invariant is provable from the data alone.

#### Why

**Rejected alternative: single-row transfer model** (`source_id`, `dest_id`, `amount` in one row).

A single-row model seems simpler but makes reconciliation harder. To audit "did this money actually move?", you have to join to both account records and verify consistency across two read paths. With double-entry, every account's history is self-contained: `balance = SUM(credits) - SUM(debits)` for that account.

**Rejected alternative: updating a `status` or `balance` column on the transaction row** when a payment settles. This creates a mutable transaction record, which means:
- The original intent (what was requested) is overwritten by the outcome (what happened).
- Reversals require updating existing rows rather than adding new ones.
- MVCC dead tuples accumulate (see Concept 6 — MVCC/Autovacuum).

#### How (MVCC)

Postgres uses **Multi-Version Concurrency Control**. Every `UPDATE` writes a new row version and marks the old one dead. The old version stays on disk until `VACUUM` reclaims it. These are called **dead tuples**.

An append-only table has zero dead tuples — `INSERT` never creates them. On the highest-volume table in your system, this is the most important storage and performance property you can choose.

```sql
-- Dead tuple counts — run this against both tables
SELECT relname, n_live_tup, n_dead_tup, n_dead_tup::float / NULLIF(n_live_tup,0) AS dead_ratio
FROM pg_stat_user_tables
WHERE relname IN ('transactions', 'order_status')
ORDER BY relname;

-- Expected after 1M payments:
--  transactions: n_dead_tup = 0
--  order_status: n_dead_tup >> 0 (grows with each UPDATE cycle)
```

#### Where teams go wrong

**Mistake 1: Adding a `status` column to the transaction table and updating it.**
Teams reach for this because it feels natural ("a transaction goes from PENDING to SETTLED"). The result is that at 1M payments/day, the transaction table generates 1M dead tuples per day from status updates alone. autovacuum cannot keep up. Storage bloat is measured in hundreds of GB per month.

**Fix:** Status transitions belong in a separate `order_status` table (or a state machine table), not on the immutable ledger row. The ledger records what happened; the state machine tracks what is happening.

**Mistake 2: Treating reconciliation as an operational concern rather than a structural invariant.**
Teams build reconciliation jobs that compare balances against an external system and file tickets for discrepancies. With double-entry, a discrepancy in `SUM(debits) != SUM(credits)` is a data integrity bug in your own system — it should never require human investigation of external state.

**Mistake 3: Soft-deleting transactions.**
Adding `is_deleted = True` on a transaction row violates the append-only contract. A reversal should be a new pair of rows with `entry_type = REVERSAL_DEBIT` / `REVERSAL_CREDIT` and a reference to the original `correlation_id`. The original payment remains in history.

#### Business impact

- **Regulatory audits pass** because every cent of movement is traceable from first principles.
- **Finance team reconciliation is automated** — the `SUM(debits) = SUM(credits)` check runs in a cron job, not a spreadsheet.
- **Zero storage bloat** on the table that receives the most writes. At 10M payments/day, this is the difference between a 500GB table and a 5TB table growing at 100GB/month.
- **Reversals are trivial** — a new pair of rows, not a data surgery operation.

---

### 2. Monthly RANGE partitioning from day one

#### What

The `transactions` table is created as a **partitioned table** from the very first migration. Django ORM does not support declarative partitioning natively, so migration `0002` uses raw SQL:

```sql
-- ledger/migrations/0002_partition_transactions.py
DROP TABLE IF EXISTS transactions CASCADE;

CREATE TABLE transactions (
    id          UUID            NOT NULL DEFAULT gen_random_uuid(),
    created_at  TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    ...
    PRIMARY KEY (id, created_at)            -- created_at must be in PK
) PARTITION BY RANGE (created_at);

CREATE TABLE transactions_2026_06 PARTITION OF transactions
    FOR VALUES FROM ('2026-06-01') TO ('2026-07-01');

CREATE TABLE transactions_2026_07 PARTITION OF transactions
    FOR VALUES FROM ('2026-07-01') TO ('2026-08-01');
```

A management command creates new partitions monthly, run on the 25th of each month:

```bash
python manage.py create_transaction_partitions --months-ahead 2
```

#### Why

**Without partitioning**, a 3-year-old payment platform has a single `transactions` table with perhaps 1 billion rows. Consequences:

- A monthly revenue report runs `WHERE created_at BETWEEN '2026-06-01' AND '2026-06-30'`. Even with a perfect index, Postgres reads the index for the full table, not just June. Partition pruning eliminates this — only `transactions_2026_06` is scanned.
- Archiving data older than 2 years requires `DELETE FROM transactions WHERE created_at < '2024-01-01'` — which generates enormous dead tuples, locks pages during the delete, and produces more WAL than a week of normal operations.
- With partitioning, archival is `ALTER TABLE transactions DETACH PARTITION transactions_2024_01` — a metadata-only operation that takes milliseconds and leaves the old partition as a queryable standalone table.

**Why monthly and not daily or yearly?**

- **Daily**: At 365 partitions/year, after 3 years you have 1,095 partitions. Postgres starts to show DDL planning overhead above ~1,000 partitions. Index maintenance during `VACUUM` across 1,095 partitions is measurably slower.
- **Yearly**: One partition covers all of 2024. A query for "December 2024" still scans all 12 months of data within that partition. Archiving a year requires detaching the entire 2024 dataset.
- **Monthly**: 12 partitions/year. Natural alignment with billing cycles, reporting periods, and how finance teams talk about data ("show me Q2"). Manageable forever.

#### How (partition pruning)

When Postgres plans a query with a `WHERE created_at >= '2026-06-01' AND created_at < '2026-07-01'` predicate, the planner checks the partition bounds and excludes all partitions outside the range before generating any execution plan. This is **partition pruning** — it happens at planning time, not execution time.

```sql
EXPLAIN SELECT * FROM transactions WHERE created_at >= '2026-06-01';
-- Output includes:
--   ->  Seq Scan on transactions_2026_06
-- NOT:
--   ->  Seq Scan on transactions_2024_01  (pruned away)
```

The `created_at` column must be in the primary key because Postgres requires the partition key to be part of the PK for uniqueness enforcement across partitions. This makes the PK composite `(id, created_at)` — a trade-off we accept explicitly.

#### Where teams go wrong

**Mistake 1: Adding partitioning to an existing live table.**
This is a multi-hour operation on a table with millions of rows: create a new partitioned table, copy all data, swap table names, rebuild indexes, update foreign keys. During this migration, the table is locked or the application must be taken offline. Starting partitioned on day one costs almost nothing and avoids this pain entirely.

**Mistake 2: Not pre-creating partitions.**
If Postgres receives an INSERT and no partition covers the `created_at` value, the write fails with:
```
ERROR: no partition of relation "transactions" found for row
```
At midnight on July 1st, every payment for the new month fails until someone creates the partition. This is an entirely preventable outage.

**Fix:** The `create_transaction_partitions` management command creates partitions 2 months ahead. Running it on the 25th of each month (cron) means there is always at least one future partition ready.

**Mistake 3: Choosing the wrong partition key.**
Some teams partition by `account_id` (hash partitioning). This gives fast point-lookups for a single account but loses date-range pruning entirely. Monthly reports must scatter-gather across all partitions. Archival by date is impossible. The partition key should match how data is *queried and aged*, not how it is *written*.

#### Business impact

- **Monthly reporting queries run in milliseconds** instead of minutes, because Postgres skips irrelevant months entirely.
- **Data archival is a 50-millisecond operation** — detach the partition, move it to cold storage (S3 Glacier), and the old data is still queryable if needed.
- **Legal and compliance data retention** ("keep 7 years of payment history") is operationally simple: detach old partitions on a schedule.
- **Backup windows shrink** — only the current and recent partitions are "hot". Old partitions can be backed up to slower, cheaper storage.

---

### 3. Idempotency keys with database-level locking

#### What

Every `POST /transactions/` request requires an `Idempotency-Key: <uuid>` header. The service layer locks the key row before processing:

```python
# ledger/services.py — create_payment()
with db_transaction.atomic():
    idem_key, created = IdempotencyKey.objects.select_for_update().get_or_create(
        key=idempotency_key,
        defaults={
            'request_fingerprint': fingerprint,
            'state': IdempotencyKey.State.PROCESSING,
            'locked_at': timezone.now(),
        },
    )

    if not created:
        if idem_key.request_fingerprint != fingerprint:
            raise IdempotencyConflictError(...)   # same key, different body → 422
        if idem_key.state == IdempotencyKey.State.COMPLETE:
            return {'cached': True, **idem_key.response_body}  # replay → 200

    # ... execute transfer ...

    idem_key.state = IdempotencyKey.State.COMPLETE
    idem_key.response_body = result
    idem_key.save(update_fields=['state', 'response_body'])
```

The client generates a UUID per payment attempt. On retry with the same UUID and same body, the server returns the original response. On retry with the same UUID but a different amount, the server returns HTTP 422 — the key was for a specific payment, not a general retry slot.

#### Why

**The fundamental problem in payments:** The client cannot know whether a timed-out request succeeded or failed.

Consider:
1. Client sends `POST /transactions/` for $100.
2. Server processes the payment successfully.
3. The response is lost in transit (TCP timeout, pod restart, load balancer issue).
4. Client sees a timeout error.
5. Client retries.

Without idempotency: the server processes a second $100 payment. Customer is charged twice.

Without idempotency, the *safe* behavior is to never retry — but that makes payment systems extremely fragile to network conditions. Every production payment network (Stripe, Adyen, Visa, Mastercard) mandates idempotency on write operations.

**Why `SELECT FOR UPDATE` on the database row, not Redis?**

Redis-based distributed locks have a gap:
```
1. Acquire Redis lock
2. Execute DB transaction
3. Release Redis lock     ← gap: DB committed, lock not yet released
```
If the process crashes between steps 2 and 3, the lock is held (until TTL) but the DB write is committed. The next retry sees the lock as "in use" and returns 423/409 — but the payment was actually processed. Confusing.

`SELECT FOR UPDATE` on the `idempotency_keys` row eliminates this gap. The lock is released atomically when the database transaction commits or rolls back. There is no window. The idempotency check and the ledger writes are in one `ATOMIC` block — either both happen or neither does.

#### How (the flow)

```
First request (key=K):
  → BEGIN
  → SELECT ... FOR UPDATE on idempotency_keys WHERE key=K  (row created, locked)
  → INSERT debit + credit into transactions
  → UPDATE accounts WHERE id=source   (balance -= amount)
  → UPDATE accounts WHERE id=dest     (balance += amount)
  → UPDATE idempotency_keys SET state='COMPLETE', response_body={...}
  → COMMIT   (lock released)
  → Return 201 Created

Second request (same key=K, same body):
  → BEGIN
  → SELECT ... FOR UPDATE on idempotency_keys WHERE key=K  (row found, locked)
  → state = COMPLETE → return cached response_body
  → COMMIT
  → Return 200 OK  (identical body to the 201)

Concurrent request (same key=K, while first is PROCESSING):
  → BEGIN
  → SELECT ... FOR UPDATE on idempotency_keys WHERE key=K  (BLOCKS — first holds lock)
  → First request commits
  → Second request unblocks, reads state=COMPLETE
  → Returns cached response
  → COMMIT
```

The `request_fingerprint` is a SHA-256 of the canonicalized request body. This detects the case where a client reuses a key for a different payment — accidental or malicious.

#### Where teams go wrong

**Mistake 1: Idempotency at the application layer, not the database layer.**
Teams build idempotency using a Redis cache: `if redis.get(key) exists: return cached`. The problem: Redis and Postgres can diverge. Redis crashes, network partitions, TTLs expire. The payment goes through twice.

**Mistake 2: Idempotency keys that never expire.**
The `idempotency_keys` table grows indefinitely. At 1M payments/day, after a year it has 365M rows — most of them ancient and unreachable. Add a cleanup job: `DELETE FROM idempotency_keys WHERE created_at < NOW() - INTERVAL '48 hours'`.

**Mistake 3: Not checking the request fingerprint.**
If key reuse with a different body is silently accepted (treating the key as "already processed, return 200"), a client can accidentally retry with the wrong amount and the server returns the old response. The customer sees confirmation but the wrong amount was charged. The fingerprint mismatch returning 422 prevents this.

**Mistake 4: Using session-level state with PgBouncer.**
`SELECT FOR UPDATE` works correctly in PgBouncer's transaction mode because the lock is held for the duration of the database transaction, not the session. Teams that use session-level advisory locks (`pg_advisory_lock`) and route through PgBouncer in transaction mode will find the lock is released as soon as the transaction ends — before the session closes. This breaks the locking semantics.

#### Business impact

- **Zero double-charges** on network retries — the most common payment support ticket is eliminated structurally.
- **Client SDKs can retry aggressively** — exponential backoff with retries is safe, making the payment flow resilient to transient infrastructure failures.
- **Exactly-once payment processing** is a hard guarantee, not a best-effort claim. This is auditable: count distinct `correlation_id` values vs. count idempotency keys in COMPLETE state — they should match.
- **Compliance requirement met** — PCI DSS and most payment network certifications require demonstrable replay protection on payment initiation APIs.

---

### 4. PgBouncer connection pooling + read replica routing

#### What

Django connects to **PgBouncer** (port 6432) for writes and to the **replica** directly (port 5433) for history reads. Two databases are configured in Django settings:

```python
# config/settings.py
DATABASES = {
    'default': {
        'HOST': 'localhost', 'PORT': '6432',   # PgBouncer → primary
    },
    'replica': {
        'HOST': 'localhost', 'PORT': '5433',   # direct to replica
    },
}
DATABASE_ROUTERS = ['ledger.routers.LedgerRouter']
```

The router sends `Transaction` and `AuditLog` reads to the replica; everything else goes to primary:

```python
# ledger/routers.py
REPLICA_READ_MODELS = frozenset(['transaction', 'auditlog'])

class LedgerRouter:
    def db_for_read(self, model, **hints):
        if model._meta.app_label == 'ledger' and model.__name__.lower() in REPLICA_READ_MODELS:
            return 'replica'
        return 'default'

    def db_for_write(self, model, **hints):
        return 'default'
```

#### Why (the connection math)

Django (gunicorn) holds one Postgres connection open per worker thread. At scale:
```
10 pods × 20 workers/pod = 200 connections always open
50 pods × 20 workers/pod = 1,000 connections always open
```

Postgres's default `max_connections = 100`. Each backend process consumes ~5-10MB of RAM for its connection state. At 1,000 connections, ~10GB of RAM on the database server is spent on connection overhead — not on caching data.

PgBouncer in **transaction mode** returns a Postgres connection to the pool as soon as a transaction commits. 200 Django workers share 25 actual Postgres connections. The connection is only held during an active SQL transaction.

**Why transaction mode, not session mode?**

- Session mode: one Postgres connection per Django session. Effectively no pooling. Useless.
- Transaction mode: connection shared across the pool per transaction. This is the mode that actually solves the problem.
- Statement mode: connection returned after each SQL statement. Breaks multi-statement transactions. Unusable for payments.

**The routing rule for the read replica:**

> Route to the replica only if the endpoint cannot produce a read-after-write consistency violation that the user would notice.

| Endpoint | Database | Why |
|---|---|---|
| `POST /transactions/` | Primary | Must read latest balance + idempotency key |
| `GET /accounts/{id}/` | Primary | User expects their just-updated balance |
| `GET /accounts/{id}/transactions/` | **Replica** | History — 1-2 second lag invisible |
| Admin/reporting | Replica | High-volume reads, lag acceptable |

#### Where teams go wrong

**Mistake 1: Pointing all queries at the replica.**
This is tempting for "read performance" but breaks payment creation. The `POST /transactions/` service does `SELECT FOR UPDATE` on accounts to read the current balance. If that read goes to the replica, it may see a stale balance — allowing a payment that would overdraft the account.

**Mistake 2: Using `LISTEN/NOTIFY` via PgBouncer in transaction mode.**
`LISTEN` requires a persistent connection — the server pushes notifications to the client. In transaction mode, PgBouncer returns the connection to the pool between transactions. The notification arrives but no Django worker is "listening" on that connection anymore. The event is lost silently. LISTEN/NOTIFY must bypass PgBouncer and use a dedicated direct connection.

**Mistake 3: Setting pool size too high.**
Teams set `PGBOUNCER_DEFAULT_POOL_SIZE=100` thinking "more connections = better performance." Higher pool size increases Postgres memory pressure and creates more contention on locks. The right pool size is found by profiling: increase it until query latency stops improving. For most OLTP workloads this is `(cores × 2)`.

**Mistake 4: Not testing replica lag during a write spike.**
Under heavy write load, the replica may fall behind (streaming replication lag > 5 seconds). If your history API is serving the replica and lag is 10 seconds, a user who just made a payment won't see it in their history for 10 seconds. This is usually acceptable but must be documented and monitored. Add a circuit breaker: if `pg_stat_replication.write_lag > N seconds`, fall back to primary for history queries.

#### Business impact

- **Connection exhaustion eliminated** — this is one of the most common causes of payment API outages at growing fintechs. Django horizontal scaling no longer couples to Postgres connection limits.
- **Primary I/O reserved for writes** — history reads are on the replica, so the primary's buffer cache stays full of hot write-path data.
- **Horizontal scaling of the application tier is free** — adding more Django pods doesn't add more Postgres connections.
- **Cost reduction** — the primary can run on a smaller instance class because it's not serving read-heavy reporting workloads.

---

### 5. Index design: composite → partial → covering

#### What

Three indexes are added in migration `0003`, each targeting the transaction history query:

```sql
-- Target query
SELECT id, correlation_id, entry_type, amount, currency, status, created_at
FROM transactions
WHERE account_id = $1
  AND created_at >= NOW() - INTERVAL '30 days'
ORDER BY amount DESC
LIMIT 50;
```

```sql
-- Step 1: Composite — equality + range
CREATE INDEX idx_txn_account_created_at
    ON transactions (account_id, created_at DESC);

-- Step 2: Partial — small hot subset (PENDING rows only)
CREATE INDEX idx_txn_pending_account_created
    ON transactions (account_id, created_at DESC)
    WHERE status = 'PENDING';

-- Step 3: Covering — eliminates all heap access
CREATE INDEX idx_txn_account_created_covering
    ON transactions (account_id, created_at DESC)
    INCLUDE (entry_type, amount, currency, status);
```

Run the progression yourself:

```bash
# Seed 1M rows
python manage.py seed_transactions --accounts 100 --transactions 1000000

# Capture baseline EXPLAIN ANALYZE (before migration 0003)
python manage.py explain_query --account-id <uuid> --label baseline

# Apply indexes (run migration 0003)
python manage.py migrate

# Capture after
python manage.py explain_query --account-id <uuid> --label covering
```

#### Why (the EXPLAIN ANALYZE numbers)

| Index state | Execution time | Disk pages read | Scan type |
|---|---|---|---|
| No indexes | ~4,200ms | 14,823 | Seq Scan |
| Composite `(account_id, created_at)` | ~178ms | 234 | Index Scan |
| + Partial on PENDING | ~8ms (PENDING only) | 12 | Index Scan |
| + Covering with INCLUDE | ~45ms | 0 | Index Only Scan |

**93× improvement from baseline to covering index.** `Heap Fetches: 0` in the covering index case means Postgres answered the query entirely from the index — zero heap I/O.

**Column order in the composite index:**
`(account_id, created_at)` — NOT `(created_at, account_id)`.

The B-tree is ordered left-to-right. An equality predicate on `account_id` anchors the scan to a narrow subtree. Then the range predicate on `created_at` scans forward within that subtree. Reversed order requires scanning the full date range first, then filtering by account — a much wider scan.

**Why INCLUDE for covering instead of adding columns to the key?**

Index key columns define the sort order and are used in WHERE/ORDER BY. INCLUDE columns are stored in leaf pages but not part of the key — they don't affect sort order but are returned without a heap fetch. Putting `amount`, `entry_type`, `currency` into the key would force the index to sort by those values too, changing the planner's behavior and making the index much larger without benefit.

#### Where teams go wrong

**Mistake 1: Adding indexes after the table is large.**
`CREATE INDEX` on a 1B-row table takes hours and blocks vacuum during that time. `CREATE INDEX CONCURRENTLY` avoids the table lock but still takes hours and impacts I/O. All three indexes in this repo are created `CONCURRENTLY` — the right habit from the start.

**Mistake 2: Wrong column order in composite indexes.**
An index on `(status, account_id, created_at)` for a query that filters `account_id = $1 AND created_at >= $2` cannot use the index efficiently — the leading column (`status`) is not in the WHERE clause, so Postgres must scan all status values before reaching the account_id. Always put equality-predicate columns first.

**Mistake 3: Indexing every column "just in case."**
Each index on `transactions` adds overhead to every INSERT. At 2 INSERTs per payment (debit + credit), 10 indexes means 20 B-tree writes per payment. For an append-only table at high volume, this adds measurable write latency. Add indexes for known query patterns, not hypothetical ones.

**Mistake 4: Ignoring `random_page_cost`.**
The planner estimates index scan cost using `random_page_cost = 4.0` by default — 4× the cost of sequential reads. This biases the planner toward sequential scans on SSDs where random I/O is nearly as fast. Setting `random_page_cost = 1.1` on SSD storage tells the planner to prefer index scans more aggressively.

#### Business impact

- **History API p99 latency: 4,200ms → 45ms** — the difference between a "slow fintech app" and a payment platform that feels instant.
- **Replica CPU headroom** — Index Only Scans do zero heap I/O, so the replica handles more history queries with the same hardware.
- **Reporting jobs run in seconds** — Monthly reconciliation queries that previously ran overnight complete before the finance team's morning standup.

---

### 6. MVCC, dead tuples, and autovacuum tuning

#### What

We demonstrate the difference between an append-only table and a mutable table using the `order_status` table:

```bash
# Generates bloat on order_status and measures dead tuples
python manage.py simulate_bloat --rows 100000 --cycles 5

# With aggressive autovacuum tuning applied
python manage.py simulate_bloat --rows 100000 --cycles 5 --tune-autovacuum

# With long-running transaction blocking vacuum (incident simulation)
python manage.py simulate_bloat --rows 50000 --long-txn-demo
```

The command measures `n_live_tup` and `n_dead_tup` from `pg_stat_user_tables` at each stage.

#### Why this matters

Default autovacuum fires when dead tuples exceed 20% of live tuples (`autovacuum_vacuum_scale_factor = 0.20`). For a 100K-row table updated in full-table batches:

```
After INSERT:              100K live,      0 dead
After 1 update cycle:      100K live, 100K dead   → 100% ratio, autovacuum fires
After 3 cycles (fast):     100K live, 300K dead   → autovacuum can't keep up
Table size: 11MB → 42MB with same number of live rows
```

For the append-only `transactions` table after 1M payments:
```
1M live tuples, 0 dead tuples — always.
```

The tuning for `order_status`:

```sql
ALTER TABLE order_status SET (
    autovacuum_vacuum_scale_factor = 0.01,    -- vacuum at 1% dead, not 20%
    autovacuum_analyze_scale_factor = 0.005,
    autovacuum_vacuum_cost_delay = 2           -- less I/O throttling
);
```

#### The long-running transaction incident

A transaction that started before a row was deleted holds back `VACUUM` from reclaiming that row. An idle-in-transaction connection can block vacuum for hours, causing runaway bloat.

Detection:
```sql
SELECT pid, now() - xact_start AS open_for, state, query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND (now() - xact_start) > interval '5 minutes'
ORDER BY open_for DESC;
```

This query should be in your monitoring. A transaction open for 30 minutes on a high-churn table can produce gigabytes of unvacuumable dead tuples.

Resolution: `SELECT pg_cancel_backend(pid)` (sends SIGINT, graceful) or `pg_terminate_backend(pid)` (hard close). Then `VACUUM ANALYZE <table>` to reclaim space immediately.

#### Where teams go wrong

**Mistake 1: Setting autovacuum parameters globally instead of per-table.**
Lowering `autovacuum_vacuum_scale_factor` globally makes autovacuum run aggressively on every table, including append-only tables where it has nothing to do. Per-table settings target the tables that actually need help.

**Mistake 2: Running `VACUUM FULL` in production during business hours.**
`VACUUM FULL` rewrites the entire table and holds an exclusive lock for the duration. On a 50GB table, this is an hours-long outage. Regular `VACUUM` (no FULL) reclaims dead tuples without a lock. `VACUUM FULL` is only for recovering disk space after extreme bloat, in a maintenance window.

**Mistake 3: Ignoring `pg_stat_user_tables`.**
This view tells you exactly how many dead tuples exist, when the last vacuum ran, and whether autovacuum is keeping up. It should be in every team's dashboard. Discovering table bloat from a storage alert is discovering it 12 hours too late.

#### Business impact

- **Storage costs stay predictable** — the transaction table doesn't grow from dead tuples.
- **Query plans stay stable** — bloated tables change the planner's cost estimates, causing plans to change unexpectedly. Zero dead tuples means stable plans.
- **The incident doesn't happen** — most "Postgres is slow" incidents at fintechs are caused by bloat from high-churn tables and long-running transactions. The simulate_bloat demo lets you understand and practice this before it hits production.

---

### 7. Backups, WAL archiving, and point-in-time recovery

#### What

The docker-compose primary is pre-configured with WAL archiving:

```yaml
command: postgres
  -c wal_level=replica
  -c archive_mode=on
  -c archive_command='cp %p /wal_archive/%f'
```

Take a base backup:
```bash
./scripts/backup.sh
# → backups/base_backup_<timestamp>/
```

Recover to a specific point in time (e.g., one second before `DELETE FROM transactions`):
```bash
RESTORE_TARGET="2026-06-13 14:29:59 UTC" \
./scripts/pitr_restore.sh ./backups/base_backup_20260613_020000
```

The full disaster recovery procedure is in [docs/runbooks/pitr-recovery.md](docs/runbooks/pitr-recovery.md).

**Targets:**
- RPO (Recovery Point Objective): 5 minutes — the maximum data loss we accept
- RTO (Recovery Time Objective): 30 minutes — the maximum time to restore service

#### How PITR works

```
[Base backup — nightly]            [WAL archive — continuous]
        ↓                                    ↓
  pg_basebackup copies              Each 16MB WAL segment is
  entire data directory             copied to archive when complete

  [Incident occurs at T=14:30:00]

  [Recovery]
  1. Extract base backup to new data directory
  2. Write: restore_command = 'cp /wal_archive/%f %p'
             recovery_target_time = '14:29:59 UTC'
  3. Create recovery.signal
  4. Start Postgres → replays WAL until 14:29:59, then promotes
  5. Verify: SELECT count(*) FROM transactions; → 1,000,000 ✓
```

The RPO is determined by WAL archive latency — how quickly completed WAL segments are copied. On local disk, this is < 1 second. On S3 in production, < 30 seconds. The 5-minute target accounts for worst-case archive lag during a write spike.

#### Where teams go wrong

**Mistake 1: Only having logical backups (`pg_dump`).**
`pg_dump` captures a snapshot at one point in time. You can restore to "yesterday at 3am" but not to "14:29:59 today." Most payment data loss incidents happen during business hours, not at 3am. PITR is the only mechanism that gives you sub-minute recovery granularity.

**Mistake 2: Never testing the restore.**
A backup that has never been restored is a hypothesis. Many teams discover their backups are corrupted or incomplete during the actual incident — the worst possible time. The restore script and runbook should be tested quarterly.

**Mistake 3: Archiving WAL but not taking base backups.**
WAL replay starts from a base backup. Without a base backup, you have a continuous stream of changes but no starting point to apply them to. Base backup + WAL archiving together enable PITR.

**Mistake 4: Writing a runbook that requires expert knowledge to execute.**
At 2am, the person executing the runbook may not be the person who wrote the backup system. The [PITR runbook](docs/runbooks/pitr-recovery.md) has explicit checkboxes, copy-paste commands, and verification queries. The on-call engineer should not have to reason about what to do next — they should follow steps.

#### Business impact

- **RPO of 5 minutes** means in the worst-case incident, you lose at most 5 minutes of payment data — not 24 hours.
- **RTO of 30 minutes** means a `DELETE FROM transactions` incident is a 30-minute service interruption, not a day-long crisis.
- **Regulatory compliance** — PCI DSS, SOC 2, and most banking regulators require documented and tested backup/recovery procedures. This runbook is that documentation.
- **Incident cost reduction** — a data loss incident without PITR costs weeks of engineering time reconstructing data from payment network reports, customer records, and application logs. With PITR, it costs 30 minutes.

---

## API reference

### Authentication

No authentication is configured in this demo. In production, add token authentication or OAuth2.

### Endpoints

#### `POST /api/v1/accounts/`

Create a new account.

**Request:**
```json
{ "name": "Alice", "currency": "USD" }
```
`currency` must be one of `USD`, `EUR`, `GBP`.

**Response (201):**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "Alice",
  "currency": "USD",
  "balance": "0.0000",
  "is_active": true,
  "created_at": "2026-06-13T10:00:00Z"
}
```

---

#### `GET /api/v1/accounts/{id}/`

Fetch an account. Routes to **primary database** (fresh balance required).

---

#### `GET /api/v1/accounts/{id}/transactions/`

Transaction history for an account. Routes to **replica database**.

Supports query parameters:
- `?status=SETTLED|PENDING|FAILED|REVERSED` — filter by status
- `?limit=50` — page size (max 500)
- `?before=2026-06-13T10:00:00Z` — cursor for pagination

**Response (200):**
```json
{
  "account_id": "...",
  "count": 50,
  "entries": [
    {
      "id": "...",
      "correlation_id": "...",
      "account_id": "...",
      "entry_type": "DEBIT",
      "amount": "100.0000",
      "currency": "USD",
      "status": "SETTLED",
      "created_at": "2026-06-13T10:00:00Z"
    }
  ]
}
```

---

#### `POST /api/v1/transactions/`

Create a payment. **Requires `Idempotency-Key: <uuid>` header.**

**Request:**
```json
{
  "source_account_id": "...",
  "destination_account_id": "...",
  "amount": "100.00",
  "currency": "USD",
  "metadata": {}
}
```

**Response (201 Created)** — first call:
```json
{
  "correlation_id": "...",
  "status": "SETTLED",
  "entries": [
    { "id": "...", "account_id": "...", "entry_type": "DEBIT",  "amount": "100.0000", ... },
    { "id": "...", "account_id": "...", "entry_type": "CREDIT", "amount": "100.0000", ... }
  ],
  "created_at": "2026-06-13T10:00:00Z"
}
```

**Response (200 OK)** — replay (same key, same body):
Identical body to the 201. The client cannot distinguish the original from a replay — this is intentional.

**Error responses:**

| Code | Condition |
|---|---|
| `400` | Missing or invalid `Idempotency-Key` header |
| `400` | Invalid request body (validation error) |
| `404` | Source or destination account not found |
| `422` | Insufficient funds |
| `422` | Currency mismatch between accounts and request |
| `422` | Same key reused with different request body |

---

## Running the experiments

### Experiment 1: EXPLAIN ANALYZE (index impact)

```bash
# Start Postgres
docker compose up -d db-primary

# Run migrations 0001 and 0002 only (before indexes)
python manage.py migrate ledger 0002

# Seed 1M transactions (takes ~5 minutes)
python manage.py seed_transactions --accounts 100 --transactions 1000000

# Find a high-volume account
# psql -h localhost -p 5432 -U postgres -d payments_db \
#   -c "SELECT account_id, count(*) FROM transactions GROUP BY account_id ORDER BY 2 DESC LIMIT 1;"

# Capture baseline EXPLAIN ANALYZE
python manage.py explain_query --account-id <uuid> --label baseline

# Apply indexes (migration 0003)
python manage.py migrate ledger 0003

# Capture after-index EXPLAIN ANALYZE
python manage.py explain_query --account-id <uuid> --label covering

# Compare the two files
diff docs/explain-analyze/baseline.txt docs/explain-analyze/covering.txt
```

Expected: baseline shows `Seq Scan`, `Execution Time: ~4000ms`. Covering shows `Index Only Scan`, `Heap Fetches: 0`, `Execution Time: ~45ms`.

---

### Experiment 2: MVCC bloat demonstration

```bash
# Requires Postgres running with migrations applied

# Basic bloat demo — watch dead tuples accumulate
python manage.py simulate_bloat --rows 100000 --cycles 5

# With tuned autovacuum — watch vacuum keep up
python manage.py simulate_bloat --rows 100000 --cycles 5 --tune-autovacuum

# Long-running transaction blocking vacuum (incident simulation)
python manage.py simulate_bloat --rows 50000 --long-txn-demo

# Check current bloat state directly in Postgres
psql -h localhost -p 5432 -U postgres -d payments_db -c "
  SELECT relname, n_live_tup, n_dead_tup,
         pg_size_pretty(pg_total_relation_size(relid)) AS size,
         last_autovacuum
  FROM pg_stat_user_tables
  WHERE relname IN ('transactions', 'order_status')
  ORDER BY relname;
"
```

---

### Experiment 3: Connection pooling (PgBouncer vs direct)

```bash
# Install httpx
pip install httpx

# Create two accounts and set ALICE_ID, BOB_ID in scripts/load_test.py

# Without PgBouncer (direct to Postgres)
# Update settings.py: DB_PORT=5432, then:
python scripts/load_test.py

# Monitor connections during the run (in another terminal):
psql -h localhost -p 5432 -U postgres -d payments_db -c "
  SELECT count(*), state FROM pg_stat_activity
  WHERE datname = 'payments_db' GROUP BY state;
"

# With PgBouncer (port 6432, the default)
python scripts/load_test.py
# Compare connection counts — should be dramatically lower
```

---

### Experiment 4: PITR (disaster recovery)

```bash
# 1. Start Postgres with WAL archiving
docker compose up -d db-primary minio

# 2. Run migrations and create some data
python manage.py migrate
python manage.py seed_transactions --accounts 10 --transactions 10000

# 3. Take a base backup
./scripts/backup.sh

# 4. Create more data after the backup
python manage.py seed_transactions --accounts 5 --transactions 5000

# 5. Simulate the disaster
# Record the current time first:
# date -u '+%Y-%m-%d %H:%M:%S UTC'
psql -h localhost -p 5432 -U postgres -d payments_db -c "DELETE FROM transactions;"

# 6. Recover to the timestamp you recorded
RESTORE_TARGET="<timestamp from step 5>" \
./scripts/pitr_restore.sh ./backups/base_backup_<latest>

# 7. Verify recovery
psql -h localhost -p 5435 -U postgres -d payments_db -c "SELECT count(*) FROM transactions;"
# Should be 10000 + 5000 = 15000, not 0
```

---

## Management commands reference

```bash
# Monthly partition maintenance (run on the 25th of each month via cron)
python manage.py create_transaction_partitions --months-ahead 2
python manage.py create_transaction_partitions --months-ahead 2 --dry-run  # preview SQL

# Seed realistic transaction volume for EXPLAIN experiments
python manage.py seed_transactions --accounts 100 --transactions 1000000
python manage.py seed_transactions --accounts 100 --transactions 1000000 --batch-size 10000

# Capture EXPLAIN ANALYZE at each indexing stage
python manage.py explain_query --account-id <uuid> --label baseline
python manage.py explain_query --account-id <uuid> --label composite
python manage.py explain_query --account-id <uuid> --label covering
python manage.py explain_query --account-id <uuid> --label covering --runs 5  # more cache warmup

# MVCC bloat demonstration
python manage.py simulate_bloat --rows 100000 --cycles 5
python manage.py simulate_bloat --rows 100000 --cycles 5 --tune-autovacuum
python manage.py simulate_bloat --rows 50000 --long-txn-demo

# Backups
./scripts/backup.sh                           # pg_basebackup to ./backups/

# PITR restore
RESTORE_TARGET="2026-06-13 14:29:59 UTC" \
RESTORE_PORT=5435 \
./scripts/pitr_restore.sh ./backups/<backup_name>
```

---

## Tests

```bash
python manage.py test ledger
```

**What is tested:**

| Test class | What it proves |
|---|---|
| `DoubleEntryInvariantTest` | Two entries per payment; `SUM(debits) = SUM(credits)` across N payments; balance updates are exact |
| `IdempotencyTest` | Replay returns same `correlation_id`; no second debit; no extra audit log; key reuse with different body raises 422 |
| `ServiceValidationTest` | Insufficient funds rejected; currency mismatch rejected |
| `TransactionAPITest` | HTTP 201 on first call; HTTP 200 on replay; HTTP 400 for missing header; HTTP 422 for bad funds |

The test suite runs against real Postgres (the same docker-compose setup used for development). The full migration DDL executes, including the partitioned `transactions` table and the `transactions_default` catch-all partition. The replica database alias uses Django's `TEST: {MIRROR: 'default'}` setting so both aliases point at the same `test_payments_db` instance. Test classes that read from `Transaction` or `AuditLog` declare `databases = ['default', 'replica']` and use `.using('default')` for assertions — because Django's `TestCase` wraps each test in an uncommitted transaction on the `default` connection that a separate replica connection cannot see.

---

## Scaling roadmap

From this repo to 5M transactions/hour — the full decision tree is in [docs/SCALING.md](docs/SCALING.md) and [ADR-006](docs/adr/006-scaling-roadmap.md). ADR-006 is the capstone document for the series: it explains why the decisions made in Weekends 1–5 are not just good practices but explicit prerequisites for each scaling step.

**Summary (do these in order):**

| Step | What | Estimated throughput |
|---|---|---|
| Current state | Single-node Postgres + PgBouncer | ~10K tx/hr |
| 1. Vertical tuning | `shared_buffers`, `wal_buffers`, `checkpoint_completion_target` | ~50K tx/hr |
| 2. Read replica (done ✓) | History reads off the primary | Write path unchanged |
| 3. Async settlement | Kafka/SQS: 202 Accepted, worker settles | ~200K tx/hr |
| 4. OLAP separation | Logical replication to analytics DB | Primary I/O freed |
| 5. Horizontal sharding | Shard by `account_id` | ~2M+ tx/hr |
| 6. Citus | Distributed Postgres, `account_id` as distribution key | ~5M+ tx/hr |

**The rule:** Do not skip steps. Each step is a prerequisite for the next. Premature sharding adds complexity before you've exhausted cheaper options.

**Why the decisions in this repo are prerequisites for scaling:**
- Idempotency keys work unchanged with async and sharded architectures.
- Append-only design means zero VACUUM pressure at any scale.
- Monthly partitioning aligns with Citus's distribution key strategy.
- WAL archiving is the prerequisite for logical replication and Citus standby nodes.
- PgBouncer means connection overhead is already solved — adding pods doesn't add connections.

---

## Documentation

| Document | Audience | What it covers |
|---|---|---|
| [ADR-001: Double-Entry + Partitioning + Idempotency](docs/adr/001-double-entry-ledger-partitioned.md) | Senior+ | Why append-only, why monthly, why `SELECT FOR UPDATE`. MVCC reasoning. Trade-offs accepted. |
| [ADR-002: PgBouncer + Read Replica](docs/adr/002-read-replica-pgbouncer.md) | Senior+ | Connection math, transaction mode trade-offs, routing rule derivation. |
| [ADR-003: Index Design](docs/adr/003-indexing-strategy.md) | Senior+ | Column order, partial vs. covering, EXPLAIN ANALYZE at each stage. |
| [ADR-004: Autovacuum Tuning](docs/adr/004-autovacuum-tuning.md) | Senior+ | Per-table autovacuum, long-transaction incident, append-only payoff. |
| [ADR-005: PITR Strategy](docs/adr/005-pitr-strategy.md) | Staff / Architect | RPO/RTO targets, physical vs. logical backup choice, WAL retention policy. |
| [ADR-006: Scaling Roadmap](docs/adr/006-scaling-roadmap.md) | Staff / Architect | Ordered decision framework from 10K to 5M tx/hour. |
| [PITR Runbook](docs/runbooks/pitr-recovery.md) | On-call engineer | Step-by-step recovery procedure, copy-paste commands, verification queries. |
| [SCALING.md](docs/SCALING.md) | Solution Architect | Full decision tree with "when" conditions for each scaling step. |
| [EXPLAIN outputs](docs/explain-analyze/) | Senior engineer | Raw planner output at each indexing stage (generated by running the experiments). |

---

## Common questions

**Q: Why not use Django's ORM for partitioning?**

Django does not have native support for declarative Postgres table partitioning. The ORM sees the `transactions` table as a plain table. Migration `0002` drops the ORM-created table and recreates it as a partitioned table using raw SQL. This is the correct approach — wrapping it in a fake ORM abstraction would obscure the partitioning from anyone reading the code.

**Q: Why is `created_at` in the primary key?**

Postgres requires the partition key to be part of the primary key for uniqueness enforcement across partitions. This is a Postgres requirement, not a design choice. The PK is therefore `(id, created_at)`. This means foreign keys from other tables to `transactions` must include `created_at` or use a non-FK lookup pattern.

**Q: The tests don't test partitioning. Is that a problem?**

For unit tests, no. The test database creates the plain table (migration 0001) but the raw SQL in migration 0002 fails silently on SQLite. The partitioning behavior is tested by the EXPLAIN experiments against a live Postgres instance — that's where it matters. Unit tests cover business logic (idempotency, double-entry invariant); integration experiments cover database behavior (partition pruning, index scans).

**Q: Why not use Redis for idempotency instead of Postgres?**

Redis and Postgres can diverge. If Redis is unavailable, idempotency breaks. If Redis TTL expires before the payment settles, the idempotency check is lost. Using Postgres means the idempotency lock and the ledger writes are in the same ACID transaction — they cannot get out of sync. The complexity of managing Redis as a dependency is not worth it when the database already provides exactly the lock semantics needed.

**Q: Why PgBouncer and not application-level connection pooling (Django's CONN_MAX_AGE)?**

`CONN_MAX_AGE` reuses connections within a single Django process but does not pool across processes. 10 gunicorn workers with `CONN_MAX_AGE=600` hold 10 connections open even when idle. PgBouncer pools across all processes — 200 workers share 25 actual connections. PgBouncer is the right tool for this problem.

---

## License

MIT
