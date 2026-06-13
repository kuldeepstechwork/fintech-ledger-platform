"""
Weekend 4: Create an OrderStatus table to demonstrate MVCC bloat.

This table is deliberately mutable (status updates happen frequently) to
contrast with the append-only Transaction ledger. The comparison proves
that the Weekend 1 design decision was intentional and measurable.
"""
from django.db import migrations


CREATE_ORDER_STATUS = """
CREATE TABLE IF NOT EXISTS order_status (
    id          BIGSERIAL PRIMARY KEY,
    order_id    UUID NOT NULL,
    status      VARCHAR(20) NOT NULL DEFAULT 'CREATED',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata    JSONB NOT NULL DEFAULT '{}'
);

CREATE INDEX idx_order_status_order_id ON order_status (order_id);
CREATE INDEX idx_order_status_status   ON order_status (status);
"""

DROP_ORDER_STATUS = "DROP TABLE IF EXISTS order_status CASCADE;"


class Migration(migrations.Migration):
    dependencies = [
        ('ledger', '0003_indexes_weekend3'),
    ]

    operations = [
        migrations.RunSQL(
            sql=CREATE_ORDER_STATUS,
            reverse_sql=DROP_ORDER_STATUS,
        ),
    ]
