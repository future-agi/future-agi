# Creates the new, empty accounts_blocked_email_domain table. It has no foreign
# key and no data step, so it takes no lock on an existing table.
# Rollback: migrate accounts 0052 drops the table.

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0052_service_grants_and_orgapikey_scope"),
    ]

    operations = [
        migrations.CreateModel(
            name="BlockedEmailDomain",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "domain",
                    models.CharField(
                        help_text="For example spam-domain.com. Subdomains are blocked as well.",
                        max_length=255,
                        unique=True,
                    ),
                ),
                ("reason", models.TextField(blank=True)),
                (
                    "added_by",
                    models.CharField(blank=True, editable=False, max_length=254),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "accounts_blocked_email_domain",
                "ordering": ["domain"],
            },
        ),
    ]
