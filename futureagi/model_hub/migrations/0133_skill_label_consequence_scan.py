"""Add the resumable project-scan state to skill label consequences.

One nullable-free JSON column with an empty default; existing rows get {}.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0132_skill_label_consequence"),
    ]

    operations = [
        migrations.AddField(
            model_name="hubskilllabelconsequence",
            name="scan",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
