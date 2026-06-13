"""
Read/Write database router for the ledger app.

Routing rule (applied across the whole project):
  - All writes (INSERT/UPDATE/DELETE) → primary
  - History/reporting reads from the ledger app → replica
  - Everything else (auth, sessions, admin) → primary

Why this split?
  - The transaction creation path (POST /transactions/) reads the source/dest
    accounts via SELECT FOR UPDATE — this MUST go to the primary. Stale replica
    reads here could let a transfer proceed with an out-of-date balance.
  - The transaction history path (GET /accounts/{id}/transactions/) only needs
    eventually-consistent data — a few seconds of replica lag is acceptable for
    a history view. This is read-heavy and benefits most from offloading.

Rule for adding new endpoints: if the user will see data they just created
(write-then-read in the same request/session), route to primary.
"""

REPLICA_READ_MODELS = frozenset([
    'transaction',
    'auditlog',
])


class LedgerRouter:
    def db_for_read(self, model, **hints):
        if model._meta.app_label == 'ledger' and model.__name__.lower() in REPLICA_READ_MODELS:
            return 'replica'
        return 'default'

    def db_for_write(self, model, **hints):
        return 'default'

    def allow_relation(self, obj1, obj2, **hints):
        # Both databases share identical schemas (primary + replica)
        return True

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        # Only run migrations on the primary
        return db == 'default'
