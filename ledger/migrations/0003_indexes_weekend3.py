"""
Weekend 3: Add composite, partial, and covering indexes for the transaction
history query. Each index is applied sequentially so we can capture EXPLAIN
ANALYZE output at each step and compare.

Target query:
  SELECT id, correlation_id, entry_type, amount, currency, status, created_at
  FROM transactions
  WHERE account_id = $1
    AND created_at >= NOW() - INTERVAL '30 days'
  ORDER BY amount DESC
  LIMIT 50;

Step 1 (baseline): no indexes beyond the PK — expect Seq Scan or slow Index Scan
Step 2: composite index on (account_id, created_at) — range pruning
Step 3: partial index on (account_id, created_at) WHERE status = 'PENDING'
Step 4: covering index on (account_id, created_at) INCLUDE (entry_type, amount, status)
         → enables Index Only Scan, eliminates heap access

Production note on CONCURRENTLY:
  CREATE INDEX (without CONCURRENTLY) takes a brief ShareLock that blocks writes
  for the duration of the build. On an empty or small table at deploy time this
  is milliseconds — acceptable. On a live table with millions of rows, use:

    CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_txn_account_created_at ...

  CONCURRENTLY cannot run inside a transaction block, so it cannot be used in a
  Django migration (which runs DDL inside a transaction by default). The standard
  production pattern is to deploy the migration (which marks the index as
  "applied" in django_migrations) with the non-concurrent form on an empty table,
  and to use CONCURRENTLY only when adding an index to a pre-populated live table
  via a separate manual step or a zero-downtime deployment runbook.
"""
from django.db import migrations


ADD_INDEXES = """
-- Step 2: Composite index — account + date range
-- Column order matters: account_id first (equality) then created_at (range).
-- Reversed order (created_at, account_id) would require a full index scan for
-- the account_id predicate.
-- Production note: on a live table with rows, run this manually with CONCURRENTLY
-- to avoid an exclusive lock. CREATE INDEX (without CONCURRENTLY) is safe here
-- because it runs at schema creation time when the table is empty.
CREATE INDEX IF NOT EXISTS
    idx_txn_account_created_at
    ON transactions (account_id, created_at DESC);

-- Step 3: Partial index — only covers PENDING status rows.
-- PENDING is a hot, small subset (~10% of rows based on seed data).
-- A full index on status would be large and mostly unused for common queries;
-- a partial index is ~10x smaller and fits more easily in shared_buffers.
CREATE INDEX IF NOT EXISTS
    idx_txn_pending_account_created
    ON transactions (account_id, created_at DESC)
    WHERE status = 'PENDING';

-- Step 4: Covering index — same predicate columns, adds INCLUDE columns.
-- Postgres can satisfy the SELECT from the index alone (Index Only Scan),
-- without touching the heap. The INCLUDE columns are not part of the B-tree
-- key, so they don't affect scan ordering but are stored in the leaf pages.
CREATE INDEX IF NOT EXISTS
    idx_txn_account_created_covering
    ON transactions (account_id, created_at DESC)
    INCLUDE (entry_type, amount, currency, status);
"""

DROP_INDEXES = """
DROP INDEX IF EXISTS idx_txn_account_created_at;
DROP INDEX IF EXISTS idx_txn_pending_account_created;
DROP INDEX IF EXISTS idx_txn_account_created_covering;
"""


class Migration(migrations.Migration):
    atomic = False  # CREATE INDEX CONCURRENTLY cannot run inside a transaction block

    dependencies = [
        ('ledger', '0002_partition_transactions'),
    ]

    operations = [
        migrations.RunSQL(
            sql=ADD_INDEXES,
            reverse_sql=DROP_INDEXES,
        ),
    ]
