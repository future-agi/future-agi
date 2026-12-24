"""Create the agentcc_counted_request table.

A new, empty table that remembers for a day which requests without a stored log
were counted. No existing table or row is changed.

Reversible: the reverse drops ``agentcc_counted_request``.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0063_agentcc_spend_ledger"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccCountedRequest",
            fields=[
                (
                    "id",
                    models.UUIDField(editable=False, primary_key=True, serialize=False),
                ),
                ("counted_at", models.DateTimeField(db_index=True)),
            ],
            options={
                "db_table": "agentcc_counted_request",
            },
        ),
    ]
