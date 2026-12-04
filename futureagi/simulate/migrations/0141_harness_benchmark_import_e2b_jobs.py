import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0140_harness_benchmark_import"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnessbenchmarkimport",
            name="status",
            field=models.CharField(
                choices=[
                    ("configured", "Configured"),
                    ("checking_parity", "Checking parity"),
                    ("parity_failed", "Parity failed"),
                    ("parity_passed", "Parity passed"),
                    ("locking", "Locking"),
                    ("locked", "Locked"),
                ],
                db_index=True,
                default="configured",
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="harnessbenchmarkimport",
            name="job_failure",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="harnessbenchmarkimport",
            name="lock_job",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="benchmark_lock_imports",
                to="simulate.hostedharnessjob",
            ),
        ),
        migrations.AddField(
            model_name="harnessbenchmarkimport",
            name="parity_job",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="benchmark_parity_imports",
                to="simulate.hostedharnessjob",
            ),
        ),
    ]
