"""Scrub legacy secret-bearing failed API-column cells in 500-row keyset batches."""

from __future__ import annotations

import json
import re

from django.db import migrations, transaction
from django.db.models import Q
from django.utils import timezone

BATCH_SIZE = 500
LEGACY_FAILURE_FINGERPRINT = {"response_status": 400}
LEGACY_FAILURE_JSON_STR = json.dumps(LEGACY_FAILURE_FINGERPRINT)
TARGET_COLUMN_SOURCES = ("api_call", "conditional")

# Frozen migration-local classifier mirroring model_hub.utils.api_column_errors
# so this historical migration never imports mutable runtime services.
_LEGACY_HTTP_RE = re.compile(
    r"^(?:(\d{3})\s+(?:Client|Server)\s+Error|HTTP\s+(\d{3}))\b"
)
_BODY_LIMIT_RE = re.compile(r"URL body exceeds\b", re.IGNORECASE)
_TIMEOUT_RE = re.compile(r"timed out|Timeout", re.IGNORECASE)
_TLS_RE = re.compile(r"SSLError|CERTIFICATE_VERIFY_FAILED")
_CONNECTION_RE = re.compile(
    r"NewConnectionError|Max retries exceeded|Connection refused|"
    r"Failed to resolve|Name or service not known"
)
_JSON_RE = re.compile(r"Expecting value|JSONDecodeError")
_FIXED_API_MESSAGES = {
    "The selected secret was not found.": "secret_unavailable",
    "This address cannot be called from a dataset column.": "address_refused",
    "The API host could not be resolved.": "host_not_resolved",
    "The API URL cannot contain a user name or password; send them in a header.": "url_credentials",
    "A header name or value contains a line break.": "request_invalid",
    "The API URL must be an http or https address with a host.": "request_invalid",
}


def _classify_legacy_text(text: str | None) -> dict[str, object]:
    raw = (text or "").strip()
    if raw in _FIXED_API_MESSAGES:
        return {"reason": raw, "error_code": _FIXED_API_MESSAGES[raw]}
    http_match = _LEGACY_HTTP_RE.match(raw)
    if http_match:
        code = int(http_match.group(1) or http_match.group(2))
        return {
            "reason": f"The API returned HTTP {code}.",
            "error_code": "http_error",
            "response_status": code,
        }
    if _TIMEOUT_RE.search(raw):
        return {"reason": "The API did not respond in time.", "error_code": "timeout"}
    if _TLS_RE.search(raw):
        return {
            "reason": "Could not establish a secure (TLS) connection to the API host.",
            "error_code": "tls_error",
        }
    if _CONNECTION_RE.search(raw):
        return {
            "reason": "Could not connect to the API host.",
            "error_code": "connection_error",
        }
    if _JSON_RE.search(raw):
        return {
            "reason": "The API response was not valid JSON.",
            "error_code": "invalid_json",
        }
    if _BODY_LIMIT_RE.search(raw):
        return {
            "reason": "The API response was too large.",
            "error_code": "response_too_large",
        }
    return {
        "reason": "Unexpected error while calling the API.",
        "error_code": "unexpected",
    }


def _is_legacy_failure_value_infos(raw_infos: object) -> bool:
    if isinstance(raw_infos, dict):
        return raw_infos == LEGACY_FAILURE_FINGERPRINT
    if isinstance(raw_infos, str):
        try:
            decoded = json.loads(raw_infos)
        except (ValueError, TypeError):
            return False
        return isinstance(decoded, dict) and decoded == LEGACY_FAILURE_FINGERPRINT
    return False


def _legacy_failure_q() -> Q:
    return Q(value_infos=LEGACY_FAILURE_JSON_STR) | Q(
        value_infos=LEGACY_FAILURE_FINGERPRINT
    )


def _reconcile_completed_columns(Cell, Column, db_alias, column_ids, now) -> None:
    """Move affected Completed columns to PartialCompleted or Failed.

    Runs inside the same transaction as the batch's cell update, so an
    interrupted run never leaves committed error cells under a Completed
    column. Unconverted legacy failure cells still read status=pass, so they
    are not counted as passes: a column whose legacy cells span several
    batches gets its final status on the first batch that touches it.
    Running/Queued columns are left alone.
    """
    completed_cols = list(
        Column._base_manager.using(db_alias)
        .filter(pk__in=column_ids, status="Completed")
        .only("pk", "status")
    )
    for col in completed_cols:
        has_pass = (
            Cell._base_manager.using(db_alias)
            .filter(column_id=col.pk, deleted=False, status="pass")
            .exclude(_legacy_failure_q())
            .exists()
        )
        new_status = "PartialCompleted" if has_pass else "Failed"
        Column._base_manager.using(db_alias).filter(
            pk=col.pk, status="Completed"
        ).update(status=new_status, updated_at=now)


def backfill_api_column_failed_cells(apps, schema_editor) -> None:
    """Convert legacy pass-with-error-text API cells in 500-row keyset batches."""
    db_alias = schema_editor.connection.alias
    Cell = apps.get_model("model_hub", "Cell")
    Column = apps.get_model("model_hub", "Column")

    last_pk = None
    fingerprint_q = _legacy_failure_q()

    while True:
        qs = (
            Cell._base_manager.using(db_alias)
            .filter(
                column__source__in=TARGET_COLUMN_SOURCES,
                status="pass",
            )
            .filter(fingerprint_q)
        )
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)

        batch = list(
            qs.order_by("pk").only("pk", "column_id", "value", "value_infos", "status")[
                :BATCH_SIZE
            ]
        )
        if not batch:
            break

        last_pk = batch[-1].pk
        now = timezone.now()
        to_update = []
        batch_column_ids = set()
        for cell in batch:
            if not _is_legacy_failure_value_infos(cell.value_infos):
                continue
            classified = _classify_legacy_text(cell.value)
            classified["migrated"] = "legacy_pass_error"
            cell.value = None
            cell.status = "error"
            cell.value_infos = json.dumps(classified)
            cell.updated_at = now
            to_update.append(cell)
            batch_column_ids.add(cell.column_id)

        if to_update:
            # Cells and their columns' statuses commit together, per batch.
            with transaction.atomic(using=db_alias):
                Cell._base_manager.using(db_alias).bulk_update(
                    to_update,
                    ["value", "status", "value_infos", "updated_at"],
                    batch_size=BATCH_SIZE,
                )
                _reconcile_completed_columns(
                    Cell, Column, db_alias, sorted(batch_column_ids), now
                )

        if len(batch) < BATCH_SIZE:
            break


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_cell",
        "postgres:model_hub_column",
    ],
    "mitigation": (
        "Non-atomic migration (atomic=False) walking only matching api_call and "
        "conditional status=pass legacy failure cells via indexed pk__gt keyset "
        "pagination in 500-row chunks; each batch commits its bulk_update together "
        "with the status of the affected Completed columns, so an interrupted run "
        "never leaves converted cells under a Completed column; strictly idempotent."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12696#discussion_r4971505474",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    # Non-atomic so each 500-row keyset batch commits independently without
    # holding a table-wide lock across model_hub_cell.
    atomic = False

    dependencies = [
        ("model_hub", "0134_provider_key_auth_email_claim"),
    ]

    operations = [
        migrations.RunPython(
            backfill_api_column_failed_cells,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
