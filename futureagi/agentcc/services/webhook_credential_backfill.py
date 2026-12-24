"""Move webhook credentials saved before encryption into the encrypted columns.

A webhook saved before encrypted storage holds its headers and signing secret
only in the clear ``headers`` and ``secret`` columns (storage version 0, both
encrypted columns empty). Reads fall back to those columns for such a row.
This backfill gives each one its encrypted copy and storage version 1, so
reads, delivery and updates use the encrypted columns from then on.

It runs in the ``post-rollout`` phase of ``reconcile_oss_upgrade_data`` (and in
``all`` on a standalone install, where the API is stopped), never in a
migration. v1.68.0 and earlier read and write only the clear columns. A
migration runs while pods of that release may still serve: an edit one of them
made to a converted row would reach only the clear columns, and this release
would keep the old encrypted value, or refuse the row if its address changed.

- Batched and resumable: primary-key pages, each locked and committed on its
  own, so a large table is never held in one long transaction.
- Idempotent: only rows still in the pre-encryption state are written, and
  the UPDATE re-checks that state, so a row a live request converted in the
  meantime is left alone. Running it again changes nothing.
- The clear columns are NOT changed here.
- Every value is decrypted and compared before its row is written. A row that
  fails keeps its clear values and is counted; the others still convert.
- The caller must check ``key_problem`` first: a row encrypted under a key made
  up for one process could not be read after a restart.
- A row with no address is skipped: encrypted values are bound to the
  webhook's address. Its owner sets the address and enters the values again.
- Headers in a shape delivery cannot send are kept exactly, in the
  migration-only encrypted form; delivery then asks for them to be entered
  again, as it does today for that row.

The result is counts only: never an id, address, header name or value.
"""

import json
from collections import Counter
from typing import Any

from django.db import connections, transaction

from agentcc.models.webhook import AgentccWebhook
from agentcc.services import webhook_credential_storage as codec
from agentcc.services.webhook_headers import UnsupportedHeaders, header_map

BATCH_SIZE = 250


def key_problem():
    """Why this process cannot encrypt for every process, or None."""
    from model_hub.services.key_at_rest import key_problem as integration_key_problem

    return integration_key_problem()


def encrypted_columns_present(*, using="default") -> bool:
    """False on a database migrated only to before encrypted storage."""
    connection = connections[using]
    table = AgentccWebhook._meta.db_table
    with connection.cursor() as cursor:
        if table not in connection.introspection.table_names(cursor):
            return False
        columns = {
            column.name
            for column in connection.introspection.get_table_description(cursor, table)
        }
    return {
        "encrypted_headers",
        "encrypted_secret",
        "credential_storage_version",
    } <= columns


def _blob(value):
    if type(value) is memoryview:
        return value.tobytes()
    return value


def _is_legacy(row):
    return (
        row.credential_storage_version == 0
        and not _blob(row.encrypted_headers)
        and not _blob(row.encrypted_secret)
    )


def legacy_rows(*, using="default"):
    """Every webhook, soft-deleted ones included, still in the clear-text state."""
    return AgentccWebhook._base_manager.using(using).filter(
        credential_storage_version=0,
        encrypted_headers=b"",
        encrypted_secret=b"",
    )


def _context(row, field):
    return codec.StorageContext(str(row.organization_id), str(row.pk), field, row.url)


def _encrypt_field(row, field, original):
    """Return (ciphertext, preserved) for one clear value."""
    trusted = _context(row, field)
    material: dict[str, Any] | str
    if field == "headers":
        try:
            material = header_map(original)
        except UnsupportedHeaders:
            return codec.preserve_for_migration(trusted, original), True
    elif type(original) is str:
        material = original
    else:
        return codec.preserve_for_migration(trusted, original), True
    ciphertext = codec.encrypt_for_storage(trusted, material)
    recovered = codec.decrypt_for_delivery(
        trusted, storage_version=codec.STORAGE_VERSION, ciphertext=ciphertext
    )
    if json.dumps(recovered) != json.dumps(material):
        raise codec.WebhookCredentialStorageError(codec.ErrorCode.VERIFICATION_FAILED)
    return ciphertext, False


def _verify_preserved(row, field, original, ciphertext):
    codec.verify_preserved_for_migration(
        _context(row, field),
        original,
        storage_version=codec.STORAGE_VERSION,
        ciphertext=ciphertext,
    )


def _convert(rows, row, counts):
    values = {}
    needs_reentry = False
    for field in ("headers", "secret"):
        original = getattr(row, field)
        ciphertext, preserved = _encrypt_field(row, field, original)
        if preserved:
            _verify_preserved(row, field, original, ciphertext)
            needs_reentry = True
        values["encrypted_" + field] = ciphertext
    values["credential_storage_version"] = codec.STORAGE_VERSION
    # Re-check the pre-encryption state in the UPDATE itself.
    changed = rows.filter(
        pk=row.pk,
        credential_storage_version=0,
        encrypted_headers=b"",
        encrypted_secret=b"",
    ).update(**values)
    if changed == 1:
        counts["converted"] += 1
        counts["needs_reentry"] += int(needs_reentry)
    else:
        counts["changed_meanwhile"] += 1


def encrypt_legacy_webhook_credentials(*, using="default") -> Counter[str]:
    """Encrypt every pre-encryption webhook row; return the counts."""
    rows = AgentccWebhook._base_manager.using(using)
    legacy = legacy_rows(using=using)
    counts: Counter[str] = Counter()
    last_pk = None
    while True:
        with transaction.atomic(using=using):
            page = legacy.order_by("pk")
            if last_pk is not None:
                page = page.filter(pk__gt=last_pk)
            batch = list(page.select_for_update()[:BATCH_SIZE])
            if not batch:
                return counts
            for row in batch:
                if not _is_legacy(row):
                    counts["changed_meanwhile"] += 1
                elif type(row.url) is not str or not row.url:
                    counts["skipped_no_address"] += 1
                else:
                    try:
                        _convert(rows, row, counts)
                    except codec.WebhookCredentialStorageError:
                        # Raised before the row is written, with a closed code only.
                        counts["failed"] += 1
            last_pk = batch[-1].pk
