"""Preserve Observe pairings for future reads without rewriting existing cases."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("simulate", "0216_hostedharnessjob_recorded_build")]

    operations = [
        migrations.AddField(
            model_name="evidenceimportcase",
            name="paired_source_ids",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
