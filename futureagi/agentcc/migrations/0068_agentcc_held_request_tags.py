"""Create the agentcc_held_request_tags table.

A new, empty table: which tag budgets of an organization hold every request with their
tag. No row is made for a budget that is there already, and no existing table or row is
changed.

Reversible: the reverse drops ``agentcc_held_request_tags``.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("prism", "0067_request_log_run_and_scope_indexes"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccHeldRequestTags",
            fields=[
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="agentcc_held_request_tags",
                        serialize=False,
                        to="accounts.organization",
                    ),
                ),
                ("tags", models.JSONField(blank=True, default=list)),
                ("saved_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "agentcc_held_request_tags",
            },
        ),
    ]
