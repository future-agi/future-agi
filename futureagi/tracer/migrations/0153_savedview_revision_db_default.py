"""Add SavedView.revision with database-level default=1 on current tracer leaf."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0152_traceinvestigationfinding_omega_rca"),
    ]

    operations = [
        migrations.AddField(
            model_name="savedview",
            name="revision",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
    ]
