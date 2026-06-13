"""
Transaction service — the only place that writes to accounts and transactions.
All business logic lives here, not in views or models.
"""
import hashlib
import json
import uuid
from decimal import Decimal

from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.utils import timezone

from .models import Account, AuditLog, IdempotencyKey, Transaction


class InsufficientFundsError(Exception):
    pass


class AccountNotFoundError(Exception):
    pass


class CurrencyMismatchError(Exception):
    pass


class IdempotencyConflictError(Exception):
    """Raised when the same key is used with a different request body."""
    pass


def _fingerprint(data: dict) -> str:
    canonical = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def create_payment(
    *,
    idempotency_key: uuid.UUID,
    source_account_id: uuid.UUID,
    destination_account_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    metadata: dict,
    actor: str = 'api',
) -> dict:
    """
    Execute a double-entry payment transfer.

    Idempotency contract:
      1. Lock (or create) the IdempotencyKey row.
      2. If COMPLETE → return cached response.
      3. If PROCESSING → another request is in flight, return 409.
      4. Otherwise execute the transfer inside a savepoint.
      5. Mark key COMPLETE and cache the response.

    The SELECT FOR UPDATE on IdempotencyKey is the serialization point.
    Two concurrent requests with the same key will queue here; the second
    will see PROCESSING and return 409 rather than double-posting.
    """
    request_data = {
        'source_account_id': str(source_account_id),
        'destination_account_id': str(destination_account_id),
        'amount': str(amount),
        'currency': currency,
    }
    fingerprint = _fingerprint(request_data)

    with db_transaction.atomic():
        # SELECT FOR UPDATE only locks an existing row — it cannot prevent two
        # simultaneous first-requests from both falling through to INSERT.
        # Catch the resulting IntegrityError (duplicate PK) and re-fetch the
        # winner's row so the losing request follows the "already exists" path.
        try:
            idem_key, created = IdempotencyKey.objects.select_for_update().get_or_create(
                key=idempotency_key,
                defaults={
                    'request_fingerprint': fingerprint,
                    'state': IdempotencyKey.State.PROCESSING,
                    'locked_at': timezone.now(),
                },
            )
        except IntegrityError:
            idem_key = IdempotencyKey.objects.select_for_update().get(key=idempotency_key)
            created = False

        if not created:
            if idem_key.request_fingerprint != fingerprint:
                raise IdempotencyConflictError(
                    "Idempotency key reused with a different request body."
                )
            if idem_key.state == IdempotencyKey.State.COMPLETE:
                return {'cached': True, **idem_key.response_body}
            # PROCESSING means another request holds the lock — shouldn't reach
            # here under normal conditions due to SELECT FOR UPDATE serialisation.
            raise IdempotencyConflictError("Request is still being processed.")

        # --- actual transfer ---
        try:
            result = _execute_transfer(
                idem_key=idem_key,
                source_id=source_account_id,
                dest_id=destination_account_id,
                amount=amount,
                currency=currency,
                metadata=metadata,
                actor=actor,
            )
        except Exception:
            idem_key.state = IdempotencyKey.State.FAILED
            idem_key.save(update_fields=['state'])
            raise

        idem_key.state = IdempotencyKey.State.COMPLETE
        idem_key.response_code = 201
        idem_key.response_body = result
        idem_key.save(update_fields=['state', 'response_code', 'response_body'])

    return result


def _execute_transfer(
    *,
    idem_key: IdempotencyKey,
    source_id: uuid.UUID,
    dest_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    metadata: dict,
    actor: str,
) -> dict:
    # Lock both accounts in a consistent order to prevent deadlocks
    account_ids = sorted([str(source_id), str(dest_id)])
    accounts = {
        str(a.id): a
        for a in Account.objects.select_for_update().filter(id__in=account_ids)
    }

    if str(source_id) not in accounts:
        raise AccountNotFoundError(f"Source account {source_id} not found.")
    if str(dest_id) not in accounts:
        raise AccountNotFoundError(f"Destination account {dest_id} not found.")

    source = accounts[str(source_id)]
    destination = accounts[str(dest_id)]

    if source.currency != currency or destination.currency != currency:
        raise CurrencyMismatchError(
            f"Account currency does not match transfer currency {currency}."
        )
    if source.balance < amount:
        raise InsufficientFundsError(
            f"Insufficient funds: balance {source.balance}, requested {amount}."
        )

    correlation_id = uuid.uuid4()
    now = timezone.now()

    debit = Transaction(
        correlation_id=correlation_id,
        account=source,
        entry_type=Transaction.EntryType.DEBIT,
        amount=amount,
        currency=currency,
        status=Transaction.Status.SETTLED,
        idempotency_key=idem_key,
        metadata=metadata,
    )
    credit = Transaction(
        correlation_id=correlation_id,
        account=destination,
        entry_type=Transaction.EntryType.CREDIT,
        amount=amount,
        currency=currency,
        status=Transaction.Status.SETTLED,
        idempotency_key=idem_key,
        metadata=metadata,
    )
    Transaction.objects.bulk_create([debit, credit])

    # Update cached balances
    source.balance -= amount
    source.save(update_fields=['balance', 'updated_at'])
    destination.balance += amount
    destination.save(update_fields=['balance', 'updated_at'])

    AuditLog.objects.create(
        entity_type='Transaction',
        entity_id=str(correlation_id),
        action='payment.settled',
        actor=actor,
        after={
            'source_account_id': str(source_id),
            'destination_account_id': str(dest_id),
            'amount': str(amount),
            'currency': currency,
        },
    )

    return {
        'correlation_id': str(correlation_id),
        'status': Transaction.Status.SETTLED,
        'entries': [
            {
                'id': str(debit.id),
                'account_id': str(source_id),
                'entry_type': Transaction.EntryType.DEBIT,
                'amount': str(amount),
                'currency': currency,
                'status': Transaction.Status.SETTLED,
                'created_at': debit.created_at.isoformat() if debit.created_at else now.isoformat(),
            },
            {
                'id': str(credit.id),
                'account_id': str(dest_id),
                'entry_type': Transaction.EntryType.CREDIT,
                'amount': str(amount),
                'currency': currency,
                'status': Transaction.Status.SETTLED,
                'created_at': credit.created_at.isoformat() if credit.created_at else now.isoformat(),
            },
        ],
        'created_at': now.isoformat(),
    }
