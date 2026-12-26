"""Create the agentcc_saved_log_retention table.

A new, empty table: the keep times for gateway records that somebody saved since
records are deleted by them. No row is made for a value that was entered before, and
no existing table or row is changed.

Reversible: the reverse drops ``agentcc_saved_log_retention``.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("prism", "0065_empty_sign_ins_of_disconnected_accounts"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccSavedLogRetention",
            fields=[
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="agentcc_saved_log_retention",
                        serialize=False,
                        to="accounts.organization",
                    ),
                ),
                (
                    "request_log_days",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                ("attempt_days", models.PositiveIntegerField(blank=True, null=True)),
                ("saved_at", models.DateTimeField(auto_now=True)),
                (
                    "saved_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_saved_log_retention",
            },
        ),
    ]
