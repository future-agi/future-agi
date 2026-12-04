"""The job a build made from a version recorded at build time: the side row it was
built from and the digest of its agent settings. Only that job reads the row's values.
Two nullable columns only: no data is written."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    # Every run reads and writes the hosted-jobs table, so this transaction only adds
    # two nullable columns: catalog-only, with no scan. The side row has no database
    # foreign key, which would scan the table under its lock, and its delete does
    # nothing here (DO_NOTHING), which would scan the unindexed column: a dangling id
    # matches no live row, so its job reads nothing.
    dependencies = [
        ("simulate", "0144_hosted_harness_scenario_batch_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessjob",
            name="recorded_build_runtime",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="simulate.harnessagentversionruntime",
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessjob",
            name="recorded_build_digest",
            field=models.CharField(blank=True, max_length=71, null=True),
        ),
    ]
