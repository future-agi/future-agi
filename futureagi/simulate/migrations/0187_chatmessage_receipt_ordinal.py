"""Add nullable receipt_ordinal to ChatMessageModel for deterministic tied-timestamp ordering."""

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0186_scrub_user_api_key_from_call_metadata"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatmessagemodel",
            name="receipt_ordinal",
            field=models.IntegerField(
                blank=True,
                help_text="Zero-based turn order within a call to break created_at ties",
                null=True,
                validators=[django.core.validators.MinValueValidator(0)],
            ),
        ),
    ]
