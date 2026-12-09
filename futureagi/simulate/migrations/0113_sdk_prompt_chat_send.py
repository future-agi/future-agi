import uuid

from django.db import migrations, models
from django.db.models import deletion


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint", "index"],
    "tables": ["postgres:simulate_sdkpromptchatsend", "postgres:simulate_call_execution"],
    "mitigation": (
        "Forward creates the empty PostgreSQL table simulate_sdkpromptchatsend: "
        "id (uuid NOT NULL primary key; Django supplies uuid4, no SQL default), "
        "operation_digest (varchar(64) NOT NULL UNIQUE), payload_digest (varchar(64) NOT NULL), "
        "lease_expires_at (timestamp with time zone NOT NULL), response (jsonb NULL), and "
        "call_execution_id (uuid NOT NULL, deferrable initially deferred FK to "
        "simulate_call_execution.id; Django on_delete=CASCADE). The primary key and unique "
        "constraint have backing indexes; Django also creates a varchar_pattern_ops index on "
        "operation_digest and an index on call_execution_id. Forward reads and writes no "
        "application rows. The FK DDL locks the registered high-volume simulate_call_execution "
        "table and can block writes until the migration commits. The gate detects no risk for "
        "CreateModel on a new empty table. Reverse drops the table and its replay state for "
        "keyed SDK sends. After a down/up, a retry with an already-completed Idempotency-Key "
        "is treated as a new send if the call still accepts sends; it can be sent and billed "
        "again. Reverse only when no keyed SDK prompt chat sends are within their 1800 s lease "
        "or retry window. At most one row per keyed SDK send; rows are cascade-deleted with "
        "their call execution. No age-based retention cleanup exists today; rows live as long "
        "as their call execution. Rehearse with a reference-scale call-execution table and "
        "verify that snapshot restore preserves replay state."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [("simulate", "0112_merge_public_v1591")]

    operations = [
        migrations.CreateModel(
            name="SDKPromptChatSend",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("operation_digest", models.CharField(max_length=64, unique=True)),
                ("payload_digest", models.CharField(max_length=64)),
                ("lease_expires_at", models.DateTimeField()),
                ("response", models.JSONField(null=True)),
                (
                    "call_execution",
                    models.ForeignKey(on_delete=deletion.CASCADE, to="simulate.callexecution"),
                ),
            ],
        ),
    ]
