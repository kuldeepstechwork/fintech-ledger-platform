"""
Management command: seed_transactions

Generates realistic transaction volume across multiple monthly partitions.
Designed for Weekend 3: EXPLAIN ANALYZE case study.

Usage:
    python manage.py seed_transactions --accounts 100 --transactions 1000000

Strategy:
  - Creates N accounts with randomized starting balances
  - Generates M transaction pairs (debit+credit) using bulk_create in batches
  - Distributes created_at across the past 6 months (spread across partitions)
  - Applies skew: ~20 "hot" accounts receive 60% of transaction volume (realistic)
  - Uses raw SQL bulk insert for speed — bypasses Django ORM overhead on large volumes

At 1M transactions (500K pairs), expect ~3-5 minutes runtime.
"""
import random
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import connection

CURRENCIES = ['USD', 'EUR', 'GBP']
STATUS_WEIGHTS = [('SETTLED', 85), ('PENDING', 10), ('FAILED', 5)]


def weighted_choice(choices):
    total = sum(w for _, w in choices)
    r = random.uniform(0, total)
    for choice, weight in choices:
        r -= weight
        if r <= 0:
            return choice
    return choices[-1][0]


def random_amount():
    # Realistic payment amount distribution: mostly small, some large
    r = random.random()
    if r < 0.7:
        return round(random.uniform(1.00, 500.00), 2)
    elif r < 0.95:
        return round(random.uniform(500.00, 5000.00), 2)
    else:
        return round(random.uniform(5000.00, 50000.00), 2)


def random_past_datetime(days_back=180):
    now = datetime.now(timezone.utc)
    delta = timedelta(seconds=random.randint(0, days_back * 86400))
    return now - delta


class Command(BaseCommand):
    help = "Seed realistic transaction volume for EXPLAIN ANALYZE case study."

    def add_arguments(self, parser):
        parser.add_argument('--accounts', type=int, default=100)
        parser.add_argument('--transactions', type=int, default=100_000,
                            help='Total number of ledger entries (each payment = 2 entries)')
        parser.add_argument('--batch-size', type=int, default=5_000)
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        n_accounts = options['accounts']
        n_entries = options['transactions']
        batch_size = options['batch_size']
        dry_run = options['dry_run']
        n_payments = n_entries // 2

        if dry_run:
            self.stdout.write(f"[dry-run] Would create {n_accounts} accounts + {n_entries} ledger entries")
            return

        self.stdout.write(f"Creating {n_accounts} accounts...")
        account_ids = self._create_accounts(n_accounts)

        # Hot accounts: first 20% receive 60% of volume
        n_hot = max(1, n_accounts // 5)
        hot_accounts = account_ids[:n_hot]
        cold_accounts = account_ids[n_hot:]

        self.stdout.write(f"Seeding {n_payments} payments ({n_entries} ledger entries)...")
        self._seed_transactions(
            account_ids, hot_accounts, cold_accounts,
            n_payments, batch_size
        )

        self.stdout.write(self.style.SUCCESS(
            f"Done. Created {n_accounts} accounts and {n_entries} ledger entries."
        ))
        self.stdout.write("Run this next to see unindexed query plan:")
        self.stdout.write("  python manage.py explain_query --account-id <uuid> --before-index")

    def _create_accounts(self, n):
        with connection.cursor() as cur:
            ids = []
            rows = []
            for _ in range(n):
                aid = uuid.uuid4()
                ids.append(str(aid))
                currency = random.choice(CURRENCIES)
                balance = round(random.uniform(10_000, 1_000_000), 4)
                rows.append(f"('{aid}', 'Account-{str(aid)[:8]}', '{currency}', {balance}, NOW(), NOW(), true)")

            cur.execute(
                "INSERT INTO accounts (id, name, currency, balance, created_at, updated_at, is_active) VALUES "
                + ",".join(rows)
                + " ON CONFLICT DO NOTHING"
            )
        return ids

    def _seed_transactions(self, all_accounts, hot_accounts, cold_accounts, n_payments, batch_size):
        # Create a synthetic idempotency key for seeded data
        with connection.cursor() as cur:
            seed_idem_key = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO idempotency_keys (key, state, request_fingerprint, response_code, created_at) "
                "VALUES (%s, 'COMPLETE', 'seed', 200, NOW())",
                [seed_idem_key]
            )

        buffer = []
        total_written = 0

        for i in range(n_payments):
            correlation_id = str(uuid.uuid4())
            currency = random.choice(CURRENCIES)
            amount = random_amount()
            status = weighted_choice(STATUS_WEIGHTS)
            created_at = random_past_datetime(180)

            # Hot skew: 60% of payments involve a hot account
            if random.random() < 0.6 and hot_accounts:
                src = random.choice(hot_accounts)
                dst = random.choice([a for a in all_accounts if a != src] or cold_accounts)
            else:
                src, dst = random.sample(all_accounts, 2)

            for account_id, entry_type in [(src, 'DEBIT'), (dst, 'CREDIT')]:
                entry_id = str(uuid.uuid4())
                buffer.append((
                    entry_id, correlation_id, account_id, entry_type,
                    str(amount), currency, status, seed_idem_key,
                    '{}', created_at.isoformat(),
                ))

            if len(buffer) >= batch_size:
                self._flush(buffer)
                total_written += len(buffer)
                buffer = []
                self.stdout.write(f"  Written {total_written} entries...", ending='\r')
                self.stdout.flush()

        if buffer:
            self._flush(buffer)
            total_written += len(buffer)

        self.stdout.write(f"\n  Final total: {total_written} entries written")

    def _flush(self, rows):
        with connection.cursor() as cur:
            args = ",".join(
                cur.mogrify(
                    "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    row
                ).decode()
                for row in rows
            )
            cur.execute(
                "INSERT INTO transactions "
                "(id, correlation_id, account_id, entry_type, amount, currency, status, "
                "idempotency_key_id, metadata, created_at) VALUES " + args
            )
