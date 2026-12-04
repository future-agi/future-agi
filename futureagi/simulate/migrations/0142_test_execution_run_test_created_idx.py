from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SCOPE = ("postgres:simulate_test_execution",)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0141_backfill_hosted_production_projects"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="testexecution",
            index=models.Index(
                fields=["run_test", "-created_at"], name="idx_testexec_runtest_created"
            ),
        ),
    ]
