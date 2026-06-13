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

    # After tuning planner GUCs (random_page_cost, effective_cache_size):
    python manage.py explain_query --account-id <uuid> --label post-planner-tuning --show-stats

Output files land in docs/explain-analyze/<label>.txt
The --show-stats flag appends a pg_stats snapshot so you can correlate the
planner's row estimates with the actual column statistics it used.
"""
from pathlib import Path

from django.core.management.base import BaseCommand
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

# Columns the planner uses to estimate selectivity for our query.
STATS_QUERY = """
SELECT
    attname                                        AS column,
    n_distinct,
    correlation,
    null_frac,
    array_length(most_common_vals::text[], 1)      AS mcv_count,
    array_length(histogram_bounds::text[], 1)      AS histogram_buckets,
    most_common_freqs[1]                           AS top_val_frequency
FROM pg_stats
WHERE schemaname = 'public'
  AND tablename  = 'transactions'
  AND attname IN ('account_id', 'created_at', 'status', 'amount')
ORDER BY attname;
"""

PLANNER_GCUS_QUERY = """
SELECT name, setting, unit
FROM pg_settings
WHERE name IN (
    'random_page_cost', 'seq_page_cost',
    'cpu_tuple_cost', 'cpu_index_tuple_cost',
    'effective_cache_size', 'default_statistics_target'
)
ORDER BY name;
"""


class Command(BaseCommand):
    help = "Run EXPLAIN ANALYZE on the history query and save output."

    def add_arguments(self, parser):
        parser.add_argument('--account-id', required=True)
        parser.add_argument('--label', default='output',
                            help='Filename label (e.g. baseline, composite, covering)')
        parser.add_argument('--runs', type=int, default=3,
                            help='Number of runs to warm the cache before capturing output')
        parser.add_argument('--show-stats', action='store_true',
                            help='Append pg_stats snapshot and planner GUCs to the output file')

    def handle(self, *args, **options):
        account_id = options['account_id']
        label = options['label']
        runs = options['runs']
        show_stats = options['show_stats']

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        with connection.cursor() as cur:
            # Warm the cache so buffer hits reflect steady-state, not cold start
            for _ in range(runs - 1):
                cur.execute(TARGET_QUERY, {'account_id': account_id})
                cur.fetchall()

            # Capture EXPLAIN ANALYZE
            cur.execute(
                f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {TARGET_QUERY}",
                {'account_id': account_id}
            )
            plan_lines = [row[0] for row in cur.fetchall()]

            stats_lines = []
            if show_stats:
                # Column statistics — what the planner sees when estimating rows
                cur.execute(STATS_QUERY)
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall()
                stats_lines.append("\n\n--- pg_stats snapshot (columns used by this query) ---")
                stats_lines.append(f"{'column':<20} " + "  ".join(f"{c:<22}" for c in cols[1:]))
                for row in rows:
                    stats_lines.append(
                        f"{row[0]:<20} " + "  ".join(f"{str(v):<22}" for v in row[1:])
                    )

                # Planner GUCs — the cost constants that drove plan selection
                cur.execute(PLANNER_GCUS_QUERY)
                stats_lines.append("\n--- Planner GUCs (cost model constants) ---")
                for name, setting, unit in cur.fetchall():
                    stats_lines.append(f"  {name:<30} = {setting} {unit or ''}")
                stats_lines.append(
                    "\n  Interpretation:\n"
                    "  random_page_cost / seq_page_cost = break-even selectivity for index vs seq scan.\n"
                    "  Default 4.0/1.0 → planner prefers seq scan above ~10% selectivity.\n"
                    "  SSD recommended: random_page_cost = 1.1 → prefers index scan below ~50% selectivity.\n"
                    "  effective_cache_size: hint to planner about OS + PG buffer cache — affects\n"
                    "  whether random I/O is expected to be cache-resident (reducing its penalty)."
                )

        output = "\n".join(plan_lines) + "\n".join(stats_lines)
        output_path = OUTPUT_DIR / f"{label}.txt"
        output_path.write_text(output)
        self.stdout.write(self.style.SUCCESS(f"Plan saved to {output_path}"))

        # Print summary lines to stdout
        for line in plan_lines:
            if any(k in line for k in ('Planning Time', 'Execution Time', 'Seq Scan', 'Index')):
                self.stdout.write(f"  {line.strip()}")

        if show_stats:
            self.stdout.write(self.style.WARNING("\n  pg_stats / GUCs appended to output file. Key things to check:"))
            self.stdout.write("  - 'n_distinct' for account_id: should be negative (unique-ish). If positive and small, histogram is coarse.")
            self.stdout.write("  - 'histogram_buckets': more buckets = finer selectivity estimates = more accurate row counts in EXPLAIN.")
            self.stdout.write("  - 'random_page_cost': if set to 4.0 and storage is SSD, the planner is penalizing index scans too heavily.")
