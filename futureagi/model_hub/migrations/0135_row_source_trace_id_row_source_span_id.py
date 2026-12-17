from django.db import migrations, models

UPDATE_SCOPE = ("postgres:model_hub_row",)


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0134_provider_key_auth_email_claim"),
    ]

    operations = [
        migrations.AddField(
            model_name="row",
            name="source_trace_id",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="row",
            name="source_span_id",
            field=models.CharField(
                blank=True, db_index=True, max_length=255, null=True
            ),
        ),
    ]
