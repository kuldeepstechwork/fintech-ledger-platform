"""
Weekend 1 tests:
  - Idempotency replay: same key + body → same response, no second debit
  - Double-entry invariant: SUM(debits) == SUM(credits) after any payment
  - Insufficient funds: rejected cleanly
  - Currency mismatch: rejected cleanly
  - Missing Idempotency-Key header: 400
"""
import uuid
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from .models import Account, AuditLog, IdempotencyKey, Transaction
from .services import (
    CurrencyMismatchError,
    InsufficientFundsError,
    create_payment,
)


def make_account(name="Alice", balance="1000.00", currency="USD"):
    return Account.objects.create(
        name=name, currency=currency, balance=Decimal(balance)
    )


def make_payment(source, dest, amount="100.00", currency="USD", idem_key=None):
    return create_payment(
        idempotency_key=idem_key or uuid.uuid4(),
        source_account_id=source.id,
        destination_account_id=dest.id,
        amount=Decimal(amount),
        currency=currency,
        metadata={},
    )


class DoubleEntryInvariantTest(TestCase):
    databases = ['default', 'replica']
    def test_payment_creates_two_entries(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")

        result = make_payment(alice, bob, "200.00")

        # Use .using('default') so we see uncommitted test data on the write
        # connection, not the replica connection which is separate at the DBAPI level.
        entries = Transaction.objects.using('default').filter(correlation_id=result["correlation_id"])
        self.assertEqual(entries.count(), 2)
        self.assertEqual(entries.filter(entry_type=Transaction.EntryType.DEBIT).count(), 1)
        self.assertEqual(entries.filter(entry_type=Transaction.EntryType.CREDIT).count(), 1)

    def test_debit_equals_credit(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")

        make_payment(alice, bob, "123.45")
        make_payment(alice, bob, "76.55")

        total_debits = sum(
            t.amount
            for t in Transaction.objects.using('default').filter(entry_type=Transaction.EntryType.DEBIT)
        )
        total_credits = sum(
            t.amount
            for t in Transaction.objects.using('default').filter(entry_type=Transaction.EntryType.CREDIT)
        )
        self.assertEqual(total_debits, total_credits)

    def test_balances_updated_correctly(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "100.00")

        make_payment(alice, bob, "200.00")

        alice.refresh_from_db()
        bob.refresh_from_db()
        self.assertEqual(alice.balance, Decimal("300.00"))
        self.assertEqual(bob.balance, Decimal("300.00"))

    def test_multiple_payments_balance_invariant(self):
        """After N payments, net movement must be zero across all accounts."""
        alice = make_account("Alice", "1000.00")
        bob = make_account("Bob", "1000.00")
        carol = make_account("Carol", "1000.00")

        make_payment(alice, bob, "100.00")
        make_payment(bob, carol, "250.00")
        make_payment(carol, alice, "50.00")

        accounts = Account.objects.filter(id__in=[alice.id, bob.id, carol.id])
        total_balance = sum(a.balance for a in accounts.all())
        self.assertEqual(total_balance, Decimal("3000.00"))


class IdempotencyTest(TestCase):
    databases = ['default', 'replica']
    def test_replay_returns_same_correlation_id(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        key = uuid.uuid4()

        result1 = make_payment(alice, bob, "100.00", idem_key=key)
        result2 = make_payment(alice, bob, "100.00", idem_key=key)

        self.assertEqual(result1["correlation_id"], result2["correlation_id"])

    def test_replay_does_not_double_debit(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        key = uuid.uuid4()

        make_payment(alice, bob, "100.00", idem_key=key)
        make_payment(alice, bob, "100.00", idem_key=key)

        alice.refresh_from_db()
        bob.refresh_from_db()
        self.assertEqual(alice.balance, Decimal("400.00"))
        self.assertEqual(bob.balance, Decimal("100.00"))
        self.assertEqual(Transaction.objects.using('default').count(), 2)

    def test_replay_does_not_create_extra_audit_logs(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        key = uuid.uuid4()

        make_payment(alice, bob, "100.00", idem_key=key)
        make_payment(alice, bob, "100.00", idem_key=key)

        self.assertEqual(AuditLog.objects.using('default').count(), 1)

    def test_key_reuse_with_different_body_raises(self):
        from .services import IdempotencyConflictError

        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        key = uuid.uuid4()

        make_payment(alice, bob, "100.00", idem_key=key)

        with self.assertRaises(IdempotencyConflictError):
            make_payment(alice, bob, "999.00", idem_key=key)


class ServiceValidationTest(TestCase):
    def test_insufficient_funds_rejected(self):
        alice = make_account("Alice", "50.00")
        bob = make_account("Bob", "0.00")

        with self.assertRaises(InsufficientFundsError):
            make_payment(alice, bob, "100.00")

    def test_currency_mismatch_rejected(self):
        alice = Account.objects.create(name="Alice", currency="USD", balance=Decimal("500.00"))
        bob = Account.objects.create(name="Bob", currency="EUR", balance=Decimal("0.00"))

        with self.assertRaises(CurrencyMismatchError):
            make_payment(alice, bob, "100.00", currency="USD")


class TransactionAPITest(TestCase):
    def _post(self, body, idem_key=None):
        return self.client.post(
            "/api/v1/transactions/",
            body,
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=str(idem_key or uuid.uuid4()),
        )

    def test_missing_idempotency_key_returns_400(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        response = self.client.post(
            "/api/v1/transactions/",
            {
                "source_account_id": str(alice.id),
                "destination_account_id": str(bob.id),
                "amount": "100.00",
                "currency": "USD",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_successful_transaction_returns_201(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        response = self._post(
            {
                "source_account_id": str(alice.id),
                "destination_account_id": str(bob.id),
                "amount": "100.00",
                "currency": "USD",
            }
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIn("correlation_id", data)
        self.assertEqual(data["status"], "SETTLED")
        self.assertEqual(len(data["entries"]), 2)

    def test_replay_returns_200(self):
        alice = make_account("Alice", "500.00")
        bob = make_account("Bob", "0.00")
        key = uuid.uuid4()
        body = {
            "source_account_id": str(alice.id),
            "destination_account_id": str(bob.id),
            "amount": "100.00",
            "currency": "USD",
        }
        r1 = self._post(body, idem_key=key)
        r2 = self._post(body, idem_key=key)

        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.json()["correlation_id"], r2.json()["correlation_id"])

    def test_insufficient_funds_returns_422(self):
        alice = make_account("Alice", "10.00")
        bob = make_account("Bob", "0.00")
        response = self._post(
            {
                "source_account_id": str(alice.id),
                "destination_account_id": str(bob.id),
                "amount": "999.00",
                "currency": "USD",
            }
        )
        self.assertEqual(response.status_code, 422)
