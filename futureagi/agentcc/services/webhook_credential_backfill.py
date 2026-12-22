"""Move webhook credentials saved before encryption into the encrypted columns.

A webhook saved before encrypted storage holds its headers and signing secret
only in the clear ``headers`` and ``secret`` columns (storage version 0, both
encrypted columns empty). Reads fall back to those columns for such a row.
This backfill gives each one its encrypted copy and storage version 1, so
reads, delivery and updates use the encrypted columns from then on.

- Batched and resumable: primary-key pages, each locked and committed on its
  own, so a large table is never held in one long transaction.
- Idempotent: only rows still in the pre-encryption state are written, and
  the UPDATE re-checks that state, so a row a live request converted in the
  meantime is left alone. Running it again changes nothing.
- Safe for a live deployment: the clear columns are NOT changed here, so the
  previous release (which already reads version 1 rows from the encrypted
  columns) keeps working, and the reverse needs no data change.
- Every value is decrypted and compared before its row is written.
- Without a stable encryption key (none set, made up for this process, or
  malformed) nothing is written: a row encrypted under a throwaway key could
  not be read after a restart. The rows keep reading from the clear columns;
  run ``manage.py agentcc_encrypt_webhook_credentials`` once a key is set.
- A row with no address is skipped: encrypted values are bound to the
  webhook's address. Its owner sets the address and enters the values again.
- Headers in a shape delivery cannot send are kept exactly, in the
  migration-only encrypted form; delivery then asks for them to be entered
  again, as it does today for that row.

Output is counts only: never an id, address, header name or value.
"""

import json
from collections import Counter
from typing import Any

from django.db import transaction

from agentcc.services import webhook_credential_storage as codec
from agentcc.services.webhook_headers import UnsupportedHeaders, header_map

BATCH_SIZE = 250
REFUSAL = "Webhook credential backfill refused"


class BackfillRefused(Exception):
    """A value did not read back as written. Carries no value or cause."""

    def __init__(self):
        super().__init__(REFUSAL)


def key_problem():
    """Why this process cannot encrypt for every process, or None."""
    from model_hub.services.key_at_rest import key_problem as integration_key_problem

    return integration_key_problem()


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


def _legacy_rows(model):
    return model._base_manager.filter(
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
        raise BackfillRefused()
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


def encrypt_legacy_webhook_credentials(model, *, using="default", write=print):
    """Encrypt every pre-encryption webhook row of ``model``; return the counts.

    ``model`` is the AgentccWebhook class, historical (from a migration) or
    current. ``write`` receives count-only lines.
    """
    rows = model._base_manager.using(using)
    legacy = _legacy_rows(model).using(using)
    counts: Counter[str] = Counter()
    if not legacy.exists():
        return counts
    problem = key_problem()
    if problem is not None:
        counts["left_without_key"] = legacy.count()
        write(
            "Webhook credentials: "
            f"{counts['left_without_key']} saved before encryption were left "
            "as they were because the integration encryption key "
            f"{problem}. Set INTEGRATION_ENCRYPTION_KEY and run "
            "`manage.py agentcc_encrypt_webhook_credentials`."
        )
        return counts
    last_pk = None
    try:
        while True:
            with transaction.atomic(using=using):
                batch = legacy.order_by("pk")
                if last_pk is not None:
                    batch = batch.filter(pk__gt=last_pk)
                batch = list(batch.select_for_update()[:BATCH_SIZE])
                if not batch:
                    break
                for row in batch:
                    if not _is_legacy(row):
                        counts["changed_meanwhile"] += 1
                    elif type(row.url) is not str or not row.url:
                        counts["skipped_no_address"] += 1
                    else:
                        _convert(rows, row, counts)
                last_pk = batch[-1].pk
    except BackfillRefused:
        raise
    except codec.WebhookCredentialStorageError:
        # Closed code only: no value, id or driver detail crosses this line.
        raise BackfillRefused() from None
    write(
        "Webhook credentials: "
        f"converted {counts['converted']}; "
        f"needs re-entry {counts['needs_reentry']}; "
        f"skipped with no address {counts['skipped_no_address']}; "
        f"changed meanwhile {counts['changed_meanwhile']}."
    )
    return counts
