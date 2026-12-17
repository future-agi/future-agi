from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY can't run inside a transaction, and lets every run
    # read and write the slot table while it builds. A failed build leaves an
    # invalid idx_sandbox_slot_released_owner: drop it before running this again.
    atomic = False

    dependencies = [
        ("simulate", "0190_sandboxslot_stale_wait_alerted_for"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="sandboxslot",
            index=models.Index(
                fields=["kind", "owner_id", "-released_at"],
                condition=Q(deleted=False, state="released"),
                name="idx_sandbox_slot_released_owner",
            ),
        ),
    ]
