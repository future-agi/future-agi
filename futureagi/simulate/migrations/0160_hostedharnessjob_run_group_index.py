from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction, and lets active
    # runs read and write simulate_hosted_harness_job while the partial index builds.
    atomic = False

    dependencies = [
        ("simulate", "0159_simulation_run_group"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="hostedharnessjob",
            index=models.Index(
                condition=models.Q(("run_group__isnull", False)),
                fields=["run_group"],
                name="idx_hjob_run_group",
            ),
        ),
    ]
