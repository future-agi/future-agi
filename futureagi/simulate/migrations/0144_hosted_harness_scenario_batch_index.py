from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction and keeps
    # simulate_hosted_harness_scenario readable and writable while building.
    atomic = False

    dependencies = [
        ("simulate", "0143_harness_named_suites_batches_quality_review"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="hostedharnessscenario",
            index=models.Index(fields=["batch"], name="idx_hscenario_batch"),
        ),
    ]
