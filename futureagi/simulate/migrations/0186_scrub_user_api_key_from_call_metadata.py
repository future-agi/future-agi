"""Automatically scrub legacy plaintext user_api_key values from simulate call metadata."""

from __future__ import annotations

from django.db import migrations, transaction

BATCH_SIZE = 500


def _scrub_json_key_keyset(model, field_name: str, db_alias: str) -> int:
    """Walk matching rows by indexed primary-key keyset in 500-row chunks.

    Each batch commits in its own short transaction via queryset ``.update()``
    so ``updated_at`` and model signals are untouched and no table-wide lock
    is held on 100M+ row tables.
    """
    scrubbed = 0
    last_pk = None
    has_key_filter = {f"{field_name}__has_key": "user_api_key"}

    while True:
        qs = model._base_manager.using(db_alias).filter(**has_key_filter)
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)
        batch = list(qs.order_by("pk").only("pk", field_name)[:BATCH_SIZE])
        if not batch:
            break

        last_pk = batch[-1].pk
        with transaction.atomic(using=db_alias):
            for row in batch:
                raw = getattr(row, field_name)
                if not isinstance(raw, dict) or "user_api_key" not in raw:
                    continue
                cleaned = dict(raw)
                cleaned.pop("user_api_key", None)
                model._base_manager.using(db_alias).filter(pk=row.pk).update(
                    **{field_name: cleaned}
                )
                scrubbed += 1

        if len(batch) < BATCH_SIZE:
            break

    return scrubbed


def scrub_user_api_key_from_call_metadata(apps, schema_editor) -> None:
    db_alias = schema_editor.connection.alias
    CreateCallExecution = apps.get_model("simulate", "CreateCallExecution")
    CallExecution = apps.get_model("simulate", "CallExecution")

    _scrub_json_key_keyset(CreateCallExecution, "metadata", db_alias)
    _scrub_json_key_keyset(CallExecution, "call_metadata", db_alias)


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_createcallexecution",
        "postgres:simulate_call_execution",
    ],
    "mitigation": (
        "Non-atomic migration (atomic=False) walking only rows with user_api_key "
        "via indexed primary-key keyset pagination (pk__gt) in 500-row batches; "
        "each chunk commits in its own short transaction via .update(), holds no "
        "table-wide lock, and is strictly idempotent on re-run."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12696#discussion_r4971505453",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    # Non-atomic so each 500-row keyset batch commits on its own without holding
    # a table-wide lock and preserves progress if interrupted.
    atomic = False

    dependencies = [
        ("simulate", "0185_harnesssourcescenariogeneration_billing_and_resume"),
    ]

    operations = [
        migrations.RunPython(
            scrub_user_api_key_from_call_metadata,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
