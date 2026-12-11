import django.contrib.postgres.operations
from django.db import migrations, models


class Migration(migrations.Migration):
    """Index each org's ledger rows of one kind by (created_at, id).

    The settled-entry stream (agentcc FA-8a) publishes spends in batches
    ordered by (created_at, id) and sweeps a window behind its watermark.
    Built concurrently: the ledger is large and written to constantly.
    """

    atomic = False

    dependencies = [("usage", "0036_managed_reservations")]

    operations = [
        django.contrib.postgres.operations.AddIndexConcurrently(
            model_name="managedcreditentry",
            index=models.Index(
                fields=["organization", "kind", "created_at", "id"],
                name="mc_entry_org_kind_created_idx",
            ),
        ),
    ]
