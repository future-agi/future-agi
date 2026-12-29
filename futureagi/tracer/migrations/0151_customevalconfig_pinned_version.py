"""Add a nullable pinned_version FK to CustomEvalConfig.

NULL means "run the template default", which is what every existing row
already does. The column is added nullable with no default and no backfill.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("model_hub", "0111_userevalmetric_pinned_version"),
        ("tracer", "0150_feed_issue_status_reopened"),
    ]

    operations = [
        migrations.AddField(
            model_name="customevalconfig",
            name="pinned_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="pinned_custom_eval_configs",
                to="model_hub.evaltemplateversion",
                help_text="Pin to a specific template version for runtime.",
            ),
        ),
    ]
