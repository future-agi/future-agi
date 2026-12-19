"""Primary-pool, independently committed nonce consumption for eval requests."""

import secrets
from collections import defaultdict

from django.db import connections
from django.db.models import Q
from django.db.models.sql import DeleteQuery
from django.db.models.sql.constants import NO_RESULTS


class DurableNonceStore:
    def consume(self, audience, identifier, iat, exp, now):
        if audience != "fa-eval":
            return False
        # A separate wrapper is essential: ATOMIC_REQUESTS or an eval rollback
        # must never roll back nonce consumption. Never borrow the Redis cache.
        connection = connections["default"].copy(alias="envelope_nonce_primary")
        try:
            connection.ensure_connection()
            connection.set_autocommit(True)
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO accounts_envelope_nonce (aud, id, exp) VALUES (%s, %s, %s) "
                    "ON CONFLICT (aud, id) DO NOTHING RETURNING id",
                    [audience, identifier, exp],
                )
                consumed = cursor.fetchone() is not None
                if consumed and secrets.randbelow(100) == 0:
                    self._prune_expired(connection, cursor, int(now) - 300)
            return consumed
        finally:
            connection.close()

    @staticmethod
    def _prune_expired(connection, cursor, cutoff: int) -> None:
        from accounts.models.envelope_nonce import EnvelopeNonce

        cursor.execute(
            "SELECT aud, id FROM accounts_envelope_nonce WHERE exp < %s "
            "ORDER BY exp LIMIT 500",
            [cutoff],
        )
        expired = cursor.fetchall()
        if not expired:
            return
        by_aud: dict[str, list[str]] = defaultdict(list)
        for aud, nonce_id in expired:
            by_aud[aud].append(nonce_id)
        predicate = Q()
        for aud, ids in by_aud.items():
            predicate |= Q(aud=aud, id__in=ids)
        query = DeleteQuery(EnvelopeNonce)
        query.add_q(predicate)
        compiler = query.get_compiler(connection=connection)
        compiler.execute_sql(NO_RESULTS)
