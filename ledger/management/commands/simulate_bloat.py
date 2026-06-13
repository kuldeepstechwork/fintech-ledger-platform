"""
Management command: simulate_bloat

Demonstrates MVCC dead-tuple accumulation on a mutable table (order_status)
vs. the append-only transaction ledger.

What it does:
  1. Inserts N rows into order_status
  2. Performs M update cycles (simulating status transitions: CREATED → PROCESSING → SETTLED)
  3. Reports dead tuple counts via pg_stat_user_tables at each stage
  4. Optionally simulates a long-running transaction that blocks VACUUM
  5. Shows autovacuum catching up (or not) with default vs. tuned settings

Usage:
    # Basic bloat demo
    python manage.py simulate_bloat --rows 100000 --cycles 5

    # With long-running transaction incident
    python manage.py simulate_bloat --rows 50000 --long-txn-demo

    # Compare with tuned autovacuum
    python manage.py simulate_bloat --rows 100000 --cycles 5 --tune-autovacuum
"""
import time
import uuid

from django.core.management.base import BaseCommand
from django.db import connection


STATUS_TRANSITIONS = ['CREATED', 'PROCESSING', 'RISK_CHECK', 'SETTLED']


def measure_bloat(cursor, table_name):
    cursor.execute("""
        SELECT
            n_live_tup,
            n_dead_tup,
            pg_size_pretty(pg_total_relation_size(%s)) AS total_size,
            last_autovacuum,
            last_autoanalyze
        FROM pg_stat_user_tables
        WHERE relname = %s
    """, [table_name, table_name])
    row = cursor.fetchone()
    if row:
        return {
            'live': row[0],
            'dead': row[1],
            'size': row[2],
            'last_autovacuum': row[3],
            'last_autoanalyze': row[4],
        }
    return {}


class Command(BaseCommand):
    help = "Demonstrate MVCC dead-tuple bloat on mutable vs append-only tables."

    def add_arguments(self, parser):
        parser.add_argument('--rows', type=int, default=50_000)
        parser.add_argument('--cycles', type=int, default=3,
                            help='Number of full status transition cycles')
        parser.add_argument('--long-txn-demo', action='store_true',
                            help='Simulate a long-running transaction blocking VACUUM')
        parser.add_argument('--tune-autovacuum', action='store_true',
                            help='Apply aggressive autovacuum settings to order_status')

    def handle(self, *args, **options):
        rows = options['rows']
        cycles = options['cycles']

        self.stdout.write("=" * 60)
        self.stdout.write("MVCC Bloat Demonstration")
        self.stdout.write("=" * 60)

        if options['tune_autovacuum']:
            self._tune_autovacuum()

        # Step 1: Insert rows
        self.stdout.write(f"\n[1] Inserting {rows:,} rows into order_status...")
        order_ids = self._insert_orders(rows)
        self._report_bloat('order_status', 'After INSERT')

        # Step 2: Run update cycles
        for cycle in range(1, cycles + 1):
            status = STATUS_TRANSITIONS[cycle % len(STATUS_TRANSITIONS)]
            self.stdout.write(f"\n[2.{cycle}] Updating all rows → status='{status}'...")
            self._update_status(order_ids, status)
            self._report_bloat('order_status', f'After UPDATE cycle {cycle}')

        # Step 3: Contrast with transactions table
        self.stdout.write("\n[3] Contrast: append-only transactions table")
        self._report_bloat('transactions', 'Transactions table (append-only)')

        if options['long_txn_demo']:
            self._long_transaction_demo(order_ids)

        self.stdout.write("\n[4] Manual VACUUM and re-measure...")
        with connection.cursor() as cur:
            cur.execute("VACUUM ANALYZE order_status")
        self._report_bloat('order_status', 'After VACUUM ANALYZE')

        self.stdout.write(self.style.SUCCESS("\n✓ Demo complete. See output above for dead tuple comparison."))
        self.stdout.write("\nKey insight:")
        self.stdout.write("  order_status dead tuples: MANY (each UPDATE leaves a dead version)")
        self.stdout.write("  transactions dead tuples:  ~0  (append-only, no UPDATEs)")

    def _insert_orders(self, n):
        ids = [str(uuid.uuid4()) for _ in range(n)]
        with connection.cursor() as cur:
            batch = 5000
            for i in range(0, n, batch):
                chunk = ids[i:i+batch]
                values = ",".join(f"('{oid}', 'CREATED')" for oid in chunk)
                cur.execute(f"INSERT INTO order_status (order_id, status) VALUES {values}")
        return ids

    def _update_status(self, order_ids, new_status):
        with connection.cursor() as cur:
            # Update in batches to be realistic
            batch = 5000
            for i in range(0, len(order_ids), batch):
                chunk = order_ids[i:i+batch]
                placeholders = ",".join(["%s"] * len(chunk))
                cur.execute(
                    f"UPDATE order_status SET status = %s, updated_at = NOW() "
                    f"WHERE order_id IN ({placeholders})",
                    [new_status] + chunk
                )

    def _report_bloat(self, table, label):
        with connection.cursor() as cur:
            stats = measure_bloat(cur, table)
        if stats:
            self.stdout.write(
                f"  [{label}]\n"
                f"    Live tuples:     {stats['live']:>10,}\n"
                f"    Dead tuples:     {stats['dead']:>10,}\n"
                f"    Table size:      {stats['size']}\n"
                f"    Last autovacuum: {stats['last_autovacuum'] or 'never'}"
            )

    def _long_transaction_demo(self, order_ids):
        self.stdout.write("\n[INCIDENT] Simulating long-running transaction blocking VACUUM...")
        self.stdout.write("  Opening a transaction and holding it for 15 seconds...")
        self.stdout.write("  (In production this would be: a report query, an idle connection,")
        self.stdout.write("   or a forgotten BEGIN without COMMIT)")

        with connection.cursor() as holder:
            holder.execute("BEGIN")
            holder.execute("SELECT 1")  # holds a transaction ID, prevents VACUUM on dead tuples

            # While the transaction is open, do more updates (generating more dead tuples)
            self.stdout.write("  Generating dead tuples while long transaction is open...")
            self._update_status(order_ids[:1000], 'RISK_CHECK')
            self._report_bloat('order_status', 'During long transaction (VACUUM blocked)')

            # Detect it
            with connection.cursor() as detector:
                detector.execute("""
                    SELECT pid, now() - pg_stat_activity.xact_start AS duration, state, query
                    FROM pg_stat_activity
                    WHERE (now() - pg_stat_activity.xact_start) > interval '1 second'
                      AND state != 'idle'
                    ORDER BY duration DESC LIMIT 5
                """)
                rows = detector.fetchall()
                self.stdout.write("\n  Long-running transactions detected:")
                for row in rows:
                    self.stdout.write(f"    PID {row[0]}: {row[1]} | {row[2]} | {row[3][:60]}")

            holder.execute("ROLLBACK")

        self.stdout.write("  Long transaction closed (ROLLBACK).")
        self.stdout.write("  VACUUM can now proceed.")

    def _tune_autovacuum(self):
        self.stdout.write("\n[CONFIG] Applying aggressive autovacuum to order_status...")
        with connection.cursor() as cur:
            cur.execute("""
                ALTER TABLE order_status SET (
                    autovacuum_vacuum_scale_factor = 0.01,   -- vacuum when 1% of rows are dead (default 20%)
                    autovacuum_analyze_scale_factor = 0.005, -- analyze when 0.5% of rows changed
                    autovacuum_vacuum_cost_delay = 2         -- reduce delay between vacuum rounds (ms)
                )
            """)
        self.stdout.write("  autovacuum_vacuum_scale_factor: 0.01 (was 0.20)")
        self.stdout.write("  autovacuum_vacuum_cost_delay: 2ms (was 20ms)")
