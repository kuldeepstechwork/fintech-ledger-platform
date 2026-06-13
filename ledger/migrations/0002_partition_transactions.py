"""
Convert the transactions table to a RANGE-partitioned table (by created_at, monthly).

Why we do this in a second migration rather than the first:
  Django's ORM creates the initial table as a plain heap. We drop it and
  recreate it as a partitioned table, then create two starter partitions
  (current month + next month). Future partitions should be created by a
  scheduled job (e.g., a management command run on the 25th of each month).

This is intentionally raw SQL — Django does not have first-class support for
declarative Postgres partitioning, and wrapping it in a fake ORM model would
be misleading to readers of the codebase.
"""
from django.db import migrations


CREATE_PARTITIONED_TABLE = """
-- Drop the plain table created by the initial migration
DROP TABLE IF EXISTS transactions CASCADE;

-- Recreate as a partitioned table
-- Note: For a partitioned table, the PRIMARY KEY must include the partition key.
-- We use (id, created_at) as the composite PK so Postgres can enforce uniqueness
-- within each partition.
CREATE TABLE transactions (
    id          UUID            NOT NULL DEFAULT gen_random_uuid(),
    correlation_id  UUID        NOT NULL,
    account_id  UUID            NOT NULL REFERENCES accounts(id),
    entry_type  VARCHAR(6)      NOT NULL,
    amount      NUMERIC(19, 4)  NOT NULL,
    currency    VARCHAR(3)      NOT NULL,
    status      VARCHAR(10)     NOT NULL DEFAULT 'PENDING',
    idempotency_key_id UUID     NOT NULL REFERENCES idempotency_keys(key),
    metadata    JSONB           NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);

-- Indexes on the parent propagate to all partitions automatically
CREATE INDEX idx_txn_account_created  ON transactions (account_id, created_at);
CREATE INDEX idx_txn_correlation      ON transactions (correlation_id);
CREATE INDEX idx_txn_status_created   ON transactions (status, created_at);

-- DEFAULT partition catches any insert whose created_at falls outside the
-- explicitly named monthly partitions below. This prevents insert failures
-- when running on a date outside the pre-created range. Rows land here and
-- can be moved into a proper partition once one is created via the
-- create_transaction_partitions management command.
CREATE TABLE transactions_default PARTITION OF transactions DEFAULT;

-- Starter partitions: current month and next month.
-- A management command (create_transaction_partitions) should run monthly
-- to stay ahead of incoming data.
CREATE TABLE transactions_2026_06 PARTITION OF transactions
    FOR VALUES FROM ('2026-06-01') TO ('2026-07-01');

CREATE TABLE transactions_2026_07 PARTITION OF transactions
    FOR VALUES FROM ('2026-07-01') TO ('2026-08-01');
"""

DROP_PARTITIONED_TABLE = """
DROP TABLE IF EXISTS transactions CASCADE;

CREATE TABLE transactions (
    id              UUID            NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
    correlation_id  UUID            NOT NULL,
    account_id      UUID            NOT NULL REFERENCES accounts(id),
    entry_type      VARCHAR(6)      NOT NULL,
    amount          NUMERIC(19, 4)  NOT NULL,
    currency        VARCHAR(3)      NOT NULL,
    status          VARCHAR(10)     NOT NULL DEFAULT 'PENDING',
    idempotency_key_id UUID         NOT NULL REFERENCES idempotency_keys(key),
    metadata        JSONB           NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);
"""


class Migration(migrations.Migration):
    atomic = False  # CREATE INDEX CONCURRENTLY cannot run inside a transaction block

    dependencies = [
        ('ledger', '0001_initial'),
    ]

    operations = [
        migrations.RunSQL(
            sql=CREATE_PARTITIONED_TABLE,
            reverse_sql=DROP_PARTITIONED_TABLE,
        ),
    ]
