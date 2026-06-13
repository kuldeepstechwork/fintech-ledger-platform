"""
Management command: create_transaction_partitions

Creates monthly partitions for the transactions table N months ahead.
Run this on the 25th of each month (e.g., via cron or a periodic task).

Usage:
    python manage.py create_transaction_partitions --months-ahead 2
"""
from datetime import date
from dateutil.relativedelta import relativedelta
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = "Pre-create monthly partitions for the transactions table."

    def add_arguments(self, parser):
        parser.add_argument(
            '--months-ahead',
            type=int,
            default=2,
            help='Number of future months to ensure partitions exist for.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Print SQL without executing.',
        )

    def handle(self, *args, **options):
        months_ahead = options['months_ahead']
        dry_run = options['dry_run']

        today = date.today().replace(day=1)

        for i in range(months_ahead + 1):
            month_start = today + relativedelta(months=i)
            month_end = month_start + relativedelta(months=1)
            partition_name = f"transactions_{month_start.strftime('%Y_%m')}"

            sql = (
                f"CREATE TABLE IF NOT EXISTS {partition_name} "
                f"PARTITION OF transactions "
                f"FOR VALUES FROM ('{month_start.isoformat()}') TO ('{month_end.isoformat()}');"
            )

            if dry_run:
                self.stdout.write(sql)
            else:
                with connection.cursor() as cursor:
                    cursor.execute(sql)
                self.stdout.write(
                    self.style.SUCCESS(f"Ensured partition: {partition_name}")
                )
