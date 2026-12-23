"""Record when an agent version first entered active status.

One nullable column only: catalog-only with no table scan or data backfill.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0216_hostedharnessjob_recorded_build"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentversion",
            name="activated_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Timestamp when this version was first activated",
                null=True,
            ),
        ),
    ]
