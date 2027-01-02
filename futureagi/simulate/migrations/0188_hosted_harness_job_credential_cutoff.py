"""Add monotonic credentials_revoked_through cutoff and batched automatic backfill."""

from __future__ import annotations

from django.db import migrations, models, transaction
from django.db.models import F
from django.db.models.functions import Greatest

BATCH_SIZE = 500
HARNESS_SCHEMA_VERSION = "futureagi.harness-job.v1"
WAITING_STATES = frozenset({"received", "queued"})
ENDED_RERUN_STATES = frozenset({"failed", "canceled"})


def _needs_cutoff_backfill(state: str, attempt: int, payload: object) -> bool:
    if attempt < 1:
        return False
    if state in WAITING_STATES:
        return True
    if state not in ENDED_RERUN_STATES:
        return False
    if not isinstance(payload, dict):
        return False
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return False
    cycle_start = metadata.get("attempt_cycle_start")
    if isinstance(cycle_start, bool) or not isinstance(cycle_start, int):
        return False
    return cycle_start == attempt + 1


def backfill_harness_credential_cutoffs(apps, schema_editor) -> None:
    """Backfill credentials_revoked_through in 500-row keyset-paginated batches."""
    db_alias = schema_editor.connection.alias
    HostedHarnessJob = apps.get_model("simulate", "HostedHarnessJob")

    last_pk = None
    while True:
        qs = HostedHarnessJob._base_manager.using(db_alias).filter(
            schema_version=HARNESS_SCHEMA_VERSION,
            current_attempt_number__gte=1,
            state__in=tuple(WAITING_STATES | ENDED_RERUN_STATES),
        )
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)
        batch = list(
            qs.order_by("pk").only(
                "pk",
                "state",
                "current_attempt_number",
                "credentials_revoked_through",
                "payload",
            )[:BATCH_SIZE]
        )
        if not batch:
            break

        last_pk = batch[-1].pk
        to_revoke = [
            row.pk
            for row in batch
            if row.credentials_revoked_through < row.current_attempt_number
            and _needs_cutoff_backfill(
                row.state, row.current_attempt_number, row.payload
            )
        ]
        if to_revoke:
            with transaction.atomic(using=db_alias):
                HostedHarnessJob._base_manager.using(db_alias).filter(
                    pk__in=to_revoke
                ).update(
                    credentials_revoked_through=Greatest(
                        F("credentials_revoked_through"),
                        F("current_attempt_number"),
                    )
                )

        if len(batch) < BATCH_SIZE:
            break


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:simulate_hosted_harness_job"],
    "mitigation": (
        "Non-atomic migration (atomic=False) adding integer NOT NULL DEFAULT 0 "
        "(PG11+ instant metadata-only DDL), a NOT VALID check constraint, and a "
        "monotonic trigger, then backfilling matching rows via indexed pk__gt "
        "keyset pagination in 500-row chunks with idempotent Greatest() updates."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12696#discussion_r4971505467",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    # Non-atomic so the DDL runs cleanly and the 500-row keyset backfill commits
    # each chunk in its own short transaction without locking the whole table.
    atomic = False

    dependencies = [
        ("simulate", "0187_chatmessage_receipt_ordinal"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                ALTER TABLE simulate_hosted_harness_job
                    ADD COLUMN IF NOT EXISTS credentials_revoked_through integer NOT NULL DEFAULT 0;
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'harness_credential_cutoff_nonnegative'
                    ) THEN
                        ALTER TABLE simulate_hosted_harness_job
                            ADD CONSTRAINT harness_credential_cutoff_nonnegative
                            CHECK (credentials_revoked_through >= 0) NOT VALID;
                    END IF;
                END
                $$;
            """,
            reverse_sql="""
                ALTER TABLE simulate_hosted_harness_job
                    DROP CONSTRAINT IF EXISTS harness_credential_cutoff_nonnegative;
                ALTER TABLE simulate_hosted_harness_job
                    DROP COLUMN IF EXISTS credentials_revoked_through;
            """,
            state_operations=[
                migrations.AddField(
                    model_name="hostedharnessjob",
                    name="credentials_revoked_through",
                    field=models.PositiveIntegerField(
                        db_default=0, default=0, editable=False
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            sql="""
                CREATE OR REPLACE FUNCTION simulate_keep_harness_credential_cutoff()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.credentials_revoked_through := GREATEST(
                        OLD.credentials_revoked_through, NEW.credentials_revoked_through
                    );
                    RETURN NEW;
                END;
                $$;
                DROP TRIGGER IF EXISTS keep_harness_credential_cutoff
                    ON simulate_hosted_harness_job;
                CREATE TRIGGER keep_harness_credential_cutoff
                BEFORE UPDATE OF credentials_revoked_through
                ON simulate_hosted_harness_job
                FOR EACH ROW WHEN (
                    NEW.credentials_revoked_through < OLD.credentials_revoked_through
                ) EXECUTE FUNCTION simulate_keep_harness_credential_cutoff();
            """,
            reverse_sql="""
                DROP TRIGGER IF EXISTS keep_harness_credential_cutoff
                    ON simulate_hosted_harness_job;
                DROP FUNCTION IF EXISTS simulate_keep_harness_credential_cutoff();
            """,
        ),
        migrations.RunPython(
            backfill_harness_credential_cutoffs,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
