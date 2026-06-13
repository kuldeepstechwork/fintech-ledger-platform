import uuid
from decimal import Decimal
from django.db import models


class Account(models.Model):
    class Currency(models.TextChoices):
        USD = 'USD', 'US Dollar'
        EUR = 'EUR', 'Euro'
        GBP = 'GBP', 'British Pound'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.USD)
    # Balance is derived from ledger entries, but cached here for fast reads.
    # Updated atomically via SELECT FOR UPDATE in the transaction service.
    balance = models.DecimalField(max_digits=19, decimal_places=4, default=Decimal('0.0000'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = 'accounts'

    def __str__(self):
        return f"{self.name} ({self.currency})"


class IdempotencyKey(models.Model):
    """
    Stores the first response for a given client-supplied key so that retries
    return the identical response without re-executing the transaction logic.
    Classic pattern in payments: the client generates a UUID per request and
    includes it as a header; the server locks this row before processing.
    """

    class State(models.TextChoices):
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETE = 'COMPLETE', 'Complete'
        FAILED = 'FAILED', 'Failed'

    key = models.UUIDField(primary_key=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PROCESSING)
    # Fingerprint of the request body — mismatched fingerprint = 422
    request_fingerprint = models.CharField(max_length=64)
    # Cached serialized response returned verbatim on replay
    response_code = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    locked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'idempotency_keys'

    def __str__(self):
        return f"{self.key} [{self.state}]"


class Transaction(models.Model):
    """
    Append-only double-entry ledger. Each payment creates exactly two rows:
    one DEBIT from the source account and one CREDIT to the destination.
    Rows are NEVER updated or deleted after creation — this is the core contract.

    The `status` field is set once at INSERT time and never changed:
      - Sync payments  → INSERT as SETTLED
      - Async payments → INSERT as PENDING; on settlement, INSERT a new SETTLED pair
      - Reversals      → INSERT a new REVERSED pair referencing the original correlation_id
    A status UPDATE on an existing row violates append-only and creates MVCC dead tuples.

    The underlying Postgres table is RANGE-partitioned by created_at (monthly).
    Defined via raw SQL in the migration — Django sees a plain unpartitioned table.
    """

    class EntryType(models.TextChoices):
        DEBIT = 'DEBIT', 'Debit'
        CREDIT = 'CREDIT', 'Credit'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'      # written at INSERT for async flows (not updated)
        SETTLED = 'SETTLED', 'Settled'      # written at INSERT for sync flows
        FAILED = 'FAILED', 'Failed'         # written at INSERT when payment fails atomically
        REVERSED = 'REVERSED', 'Reversed'   # a new row pair (not an update) referencing original correlation_id

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Groups the debit+credit pair that form one logical payment
    correlation_id = models.UUIDField(db_index=True)
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='entries')
    entry_type = models.CharField(max_length=6, choices=EntryType.choices)
    # Positive for both debit and credit; sign is conveyed by entry_type
    amount = models.DecimalField(max_digits=19, decimal_places=4)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    idempotency_key = models.ForeignKey(
        IdempotencyKey, on_delete=models.PROTECT, related_name='transactions'
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'transactions'
        indexes = [
            models.Index(fields=['account', 'created_at']),
            models.Index(fields=['correlation_id']),
            models.Index(fields=['status', 'created_at']),
        ]

    def __str__(self):
        return f"{self.entry_type} {self.amount} {self.currency} on {self.account}"


class AuditLog(models.Model):
    """
    Immutable audit trail — one row per significant state change.
    Written explicitly by the service layer; never via model signals.
    """

    id = models.BigAutoField(primary_key=True)
    entity_type = models.CharField(max_length=50)
    entity_id = models.CharField(max_length=36)
    action = models.CharField(max_length=100)
    actor = models.CharField(max_length=255, default='system')
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'audit_logs'
        indexes = [
            models.Index(fields=['entity_type', 'entity_id']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        return f"AuditLog {self.entity_type}/{self.entity_id} {self.action}"
