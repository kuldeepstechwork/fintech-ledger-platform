"""
Management command: explain_query

Runs EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) on the target transaction history
query and saves the output to docs/explain-analyze/.

Usage:
    # Before adding indexes:
    python manage.py explain_query --account-id <uuid> --label baseline

    # After adding each index:
    python manage.py explain_query --account-id <uuid> --label composite
    python manage.py explain_query --account-id <uuid> --label partial
    python manage.py explain_query --account-id <uuid> --label covering

Output files land in docs/explain-analyze/<label>.txt
"""
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

OUTPUT_DIR = Path(__file__).resolve().parents[4] / 'docs' / 'explain-analyze'

TARGET_QUERY = """
SELECT id, correlation_id, entry_type, amount, currency, status, created_at
FROM transactions
WHERE account_id = %(account_id)s
  AND created_at >= NOW() - INTERVAL '30 days'
ORDER BY amount DESC
LIMIT 50
"""


class Command(BaseCommand):
    help = "Run EXPLAIN ANALYZE on the history query and save output."

    def add_arguments(self, parser):
        parser.add_argument('--account-id', required=True)
        parser.add_argument('--label', default='output',
                            help='Filename label (e.g. baseline, composite, covering)')
        parser.add_argument('--runs', type=int, default=3,
                            help='Number of runs to warm the cache before capturing output')

    def handle(self, *args, **options):
        account_id = options['account_id']
        label = options['label']
        runs = options['runs']

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        with connection.cursor() as cur:
            # Warm the cache
            for _ in range(runs - 1):
                cur.execute(TARGET_QUERY, {'account_id': account_id})
                cur.fetchall()

            # Capture EXPLAIN ANALYZE
            cur.execute(
                f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {TARGET_QUERY}",
                {'account_id': account_id}
            )
            plan_lines = [row[0] for row in cur.fetchall()]

        output_path = OUTPUT_DIR / f"{label}.txt"
        output_path.write_text("\n".join(plan_lines))
        self.stdout.write(self.style.SUCCESS(f"Plan saved to {output_path}"))

        # Print summary line (Planning + Execution time)
        for line in plan_lines:
            if 'Planning Time' in line or 'Execution Time' in line or 'Seq Scan' in line or 'Index' in line:
                self.stdout.write(f"  {line.strip()}")
