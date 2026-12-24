"""Batched, idempotent sealing and rollback-unsealing for OrgApiKey.secret_key."""

from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, models, transaction
from django.db.models.functions import Cast

from accounts import api_secrets
from accounts.models.user import OrgApiKey
from accounts.services.org_api_key_secret import (
    _is_valid_hash_shape,
    decrypt_secret_key,
    encrypt_secret_key,
    has_api_secret_pepper,
    is_encrypted_secret,
    require_persistent_encryption_key,
)
from integrations.services.credentials import EncryptionKeyNotConfigured

DEFAULT_BATCH_SIZE = 500
MAX_BACKFILL_PASSES = 3


def seal_columns_present(*, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Return True when migration 0044 columns exist on accounts_orgapikey."""
    conn = connections[using]
    table = OrgApiKey._meta.db_table
    with conn.cursor() as cursor:
        if table not in conn.introspection.table_names(cursor):
            return False
        columns = {
            col.name for col in conn.introspection.get_table_description(cursor, table)
        }
    return {"secret_key", "secret_key_hash", "secret_key_hint"}.issubset(columns)


def _require_seal_columns(using: str) -> None:
    if not seal_columns_present(using=using):
        raise CommandError(
            "accounts_orgapikey is missing secret_key_hash/secret_key_hint; "
            "apply accounts migration 0044_orgapikey_seal_secret_key first."
        )


def _raw_rows_qs(using: str):
    return OrgApiKey._base_manager.using(using).annotate(
        _raw_secret_key=Cast("secret_key", models.TextField())
    )


def inspect_status(
    *, using: str = DEFAULT_DB_ALIAS, batch_size: int = DEFAULT_BATCH_SIZE
) -> dict[str, int]:
    """Count OrgApiKey seal/hash/hint states without mutating rows."""
    counts = {
        "total": 0,
        "sealed": 0,
        "legacy_plaintext": 0,
        "undecryptable": 0,
        "missing_hash": 0,
        "rehash_needed": 0,
        "missing_hint": 0,
        "needs_hash_or_hint": 0,
    }
    try:
        pepper_ready = has_api_secret_pepper()
    except api_secrets.ApiSecretConfigError:
        pepper_ready = False

    after = None
    qs = _raw_rows_qs(using).order_by("pk")
    while True:
        batch = list(
            (qs.filter(pk__gt=after) if after is not None else qs).values_list(
                "pk", "_raw_secret_key", "secret_key_hash", "secret_key_hint"
            )[:batch_size]
        )
        if not batch:
            break
        for _pk, raw_secret, stored_hash, stored_hint in batch:
            counts["total"] += 1
            if not raw_secret:
                continue
            needs_meta = False
            if is_encrypted_secret(raw_secret):
                counts["sealed"] += 1
                plain = decrypt_secret_key(raw_secret)
                if plain is None:
                    counts["undecryptable"] += 1
                    continue
            else:
                counts["legacy_plaintext"] += 1
                plain = raw_secret

            expected_hint = api_secrets.secret_hint(plain)
            if stored_hint != expected_hint:
                counts["missing_hint"] += 1
                needs_meta = True
            if not stored_hash:
                counts["missing_hash"] += 1
                needs_meta = True
            elif pepper_ready:
                verdict = (
                    api_secrets.verify_secret(stored_hash, "", plain)
                    if _is_valid_hash_shape(stored_hash)
                    else api_secrets.Verdict(False)
                )
                if not verdict.ok or verdict.needs_rehash:
                    counts["rehash_needed"] += 1
                    needs_meta = True
            if needs_meta:
                counts["needs_hash_or_hint"] += 1
        after = batch[-1][0]
    return counts


def check_status(
    *, using: str = DEFAULT_DB_ALIAS, batch_size: int = DEFAULT_BATCH_SIZE
) -> tuple[dict[str, int], str | None]:
    """Inspect status and return an error message when pending rows block rollout.

    When ``FI_API_SECRET_PEPPER`` is unset, returns ``(counts, None)`` so
    unconfigured local installs pass. When configured with fewer than
    ``MIN_PEPPER_LENGTH`` characters, raises ``ApiSecretConfigError``.
    """
    pepper_configured = has_api_secret_pepper()
    counts = inspect_status(using=using, batch_size=batch_size)
    if not pepper_configured:
        return counts, None
    pending_keys = (
        "legacy_plaintext",
        "missing_hash",
        "rehash_needed",
        "missing_hint",
        "undecryptable",
    )
    failing = [f"{key}={counts[key]}" for key in pending_keys if counts[key] > 0]
    if failing:
        return (
            counts,
            "OrgApiKey seal/hash check failed (" + ", ".join(failing) + "). "
            "Run `python manage.py seal_org_api_keys` to seal and hash remaining keys.",
        )
    return counts, None


def _run_backfill_pass(
    *, batch_size: int, using: str
) -> tuple[int, int, int, int, int]:
    sealed = 0
    rehashed = 0
    hints_updated = 0
    updated = 0
    undecryptable = 0

    conn = connections[using]
    after = None
    while True:
        with transaction.atomic(using=using):
            qs = _raw_rows_qs(using).order_by("pk")
            if conn.features.has_select_for_update:
                qs = qs.select_for_update()
            rows = list(
                (qs.filter(pk__gt=after) if after is not None else qs).values_list(
                    "pk", "_raw_secret_key", "secret_key_hash", "secret_key_hint"
                )[:batch_size]
            )
            if not rows:
                break
            for pk, raw_secret, stored_hash, stored_hint in rows:
                if not raw_secret:
                    continue
                if is_encrypted_secret(raw_secret):
                    plain = decrypt_secret_key(raw_secret)
                    if plain is None:
                        undecryptable += 1
                        continue
                    new_secret = None
                else:
                    plain = raw_secret
                    new_secret = encrypt_secret_key(plain, strict=True)

                verdict = (
                    api_secrets.verify_secret(stored_hash, "", plain)
                    if stored_hash and _is_valid_hash_shape(stored_hash)
                    else api_secrets.Verdict(False)
                )
                new_hash = (
                    api_secrets.hash_secret(plain)
                    if (not stored_hash or not verdict.ok or verdict.needs_rehash)
                    else None
                )
                expected_hint = api_secrets.secret_hint(plain)
                new_hint = expected_hint if stored_hint != expected_hint else None

                assignments: list[str] = []
                params: list[Any] = []
                if new_secret is not None:
                    assignments.append("secret_key = %s")
                    params.append(new_secret)
                    sealed += 1
                if new_hash is not None:
                    assignments.append("secret_key_hash = %s")
                    params.append(new_hash)
                    rehashed += 1
                if new_hint is not None:
                    assignments.append("secret_key_hint = %s")
                    params.append(new_hint)
                    hints_updated += 1
                if assignments:
                    params.append(pk)
                    # Literal UPDATE keeps sealed ciphertext exact (no Field re-wrap).
                    with conn.cursor() as cursor:
                        cursor.execute(
                            f"UPDATE accounts_orgapikey SET {', '.join(assignments)} WHERE id = %s",
                            params,
                        )
                    updated += 1
            after = rows[-1][0]

    return sealed, rehashed, hints_updated, updated, undecryptable


def run_backfill(
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    using: str = DEFAULT_DB_ALIAS,
    max_passes: int = MAX_BACKFILL_PASSES,
) -> dict[str, Any]:
    """Seal legacy plaintext OrgApiKey rows and backfill hashes/hints in batches.

    Re-scans up to ``max_passes`` times until a pass makes zero updates so rows
    inserted concurrently behind the keyset cursor converge in one invocation.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if max_passes < 1:
        raise ValueError("max_passes must be at least 1")
    require_persistent_encryption_key()
    api_secrets.peppers()

    sealed = 0
    rehashed = 0
    hints_updated = 0
    updated = 0
    undecryptable = 0

    for _ in range(max_passes):
        p_sealed, p_rehashed, p_hints, p_updated, p_undecryptable = _run_backfill_pass(
            batch_size=batch_size, using=using
        )
        sealed += p_sealed
        rehashed += p_rehashed
        hints_updated += p_hints
        updated += p_updated
        undecryptable = p_undecryptable
        if p_updated == 0:
            break

    return {
        "status": "sealed" if updated else "clean",
        "sealed": sealed,
        "rehashed": rehashed,
        "hints_updated": hints_updated,
        "updated": updated,
        "undecryptable": undecryptable,
    }


def run_reverse(
    *, batch_size: int = DEFAULT_BATCH_SIZE, using: str = DEFAULT_DB_ALIAS
) -> dict[str, Any]:
    """Unseal ``enc::`` OrgApiKey secrets back to plaintext before downgrade.

    The hash goes too. A row with a hash is only ever checked against it, and
    ``helm rollback`` to a chart without ``FI_API_SECRET_PEPPER`` deletes the
    pepper it was made with: the next upgrade would refuse every key until its
    post-rollout step. Without a hash, both versions accept the plaintext.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    unsealed = 0
    undecryptable = 0
    conn = connections[using]
    # The columns are already gone when migration 0044 was reversed first.
    has_hash = seal_columns_present(using=using)
    fields = ["pk", "_raw_secret_key"] + (["secret_key_hash"] if has_hash else [])
    clear_hash = ", secret_key_hash = NULL" if has_hash else ""
    after = None
    while True:
        with transaction.atomic(using=using):
            qs = _raw_rows_qs(using).order_by("pk")
            if conn.features.has_select_for_update:
                qs = qs.select_for_update()
            rows = list(
                (qs.filter(pk__gt=after) if after is not None else qs).values_list(
                    *fields
                )[:batch_size]
            )
            if not rows:
                break
            for pk, raw_secret, *stored_hash in rows:
                if not raw_secret:
                    continue
                sealed = is_encrypted_secret(raw_secret)
                if not sealed and not any(stored_hash):
                    continue
                plain = decrypt_secret_key(raw_secret) if sealed else raw_secret
                if plain is None:
                    undecryptable += 1
                    continue
                with conn.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE accounts_orgapikey SET secret_key = %s{clear_hash} WHERE id = %s",
                        [plain, pk],
                    )
                if sealed:
                    unsealed += 1
            after = rows[-1][0]

    return {
        "status": "unsealed_with_errors"
        if undecryptable
        else ("unsealed" if unsealed else "clean"),
        "unsealed": unsealed,
        "undecryptable": undecryptable,
    }


class Command(BaseCommand):
    help = "Backfill or reverse-unseal OrgApiKey.secret_key encryption and hashes."

    def add_arguments(self, parser):
        parser.add_argument(
            "--status",
            action="store_true",
            help="Report seal/hash/hint status without modifying any rows.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Alias for --status: report pending rows without modifying data.",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help=(
                "Read-only status gate: exit non-zero when FI_API_SECRET_PEPPER is "
                "configured and any key remains unsealed, unhashed, stale, missing a "
                "hint, or undecryptable."
            ),
        )
        parser.add_argument(
            "--reverse",
            action="store_true",
            help="Restore plaintext secret_key values before downgrading schema 0044.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"Rows per transaction batch (default: {DEFAULT_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Django database alias (default: default).",
        )

    def handle(self, *args, **options):
        using = options.get("database") or DEFAULT_DB_ALIAS
        batch_size = int(options.get("batch_size") or DEFAULT_BATCH_SIZE)
        if options.get("check"):
            if options.get("reverse"):
                raise CommandError("--check cannot be combined with --reverse.")
            _require_seal_columns(using)
            try:
                summary, error_msg = check_status(using=using, batch_size=batch_size)
            except api_secrets.ApiSecretConfigError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(json.dumps(summary, sort_keys=True))
            if error_msg:
                raise CommandError(error_msg)
            return
        if options.get("status") or options.get("dry_run"):
            _require_seal_columns(using)
            summary = inspect_status(using=using, batch_size=batch_size)
            self.stdout.write(json.dumps(summary, sort_keys=True))
            return
        try:
            if options.get("reverse"):
                summary = run_reverse(batch_size=batch_size, using=using)
                self.stdout.write(json.dumps(summary, sort_keys=True))
                if summary["undecryptable"] > 0:
                    raise CommandError(
                        f"Failed to unseal {summary['undecryptable']} undecryptable OrgApiKey row(s); "
                        "restore previous INTEGRATION_ENCRYPTION_KEY before rolling back."
                    )
                return
            _require_seal_columns(using)
            summary = run_backfill(batch_size=batch_size, using=using)
            self.stdout.write(json.dumps(summary, sort_keys=True))
            if summary["undecryptable"] > 0:
                raise CommandError(
                    f"Encountered {summary['undecryptable']} undecryptable OrgApiKey row(s)."
                )
        except (
            EncryptionKeyNotConfigured,
            api_secrets.ApiSecretConfigError,
            ValueError,
        ) as exc:
            raise CommandError(str(exc)) from exc
