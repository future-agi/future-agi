from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SCOPE = ("postgres:simulate_test_execution",)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0140_simulate_ask_and_eval_result"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="testexecution",
            index=models.Index(
                fields=["run_test", "-created_at"], name="idx_testexec_runtest_created"
            ),
        ),
    ]
