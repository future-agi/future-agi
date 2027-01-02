from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("falcon_ai", "0013_mcpconnector_credential_generation_db_default"),
    ]

    operations = [
        migrations.AddField(
            model_name="message",
            name="run_info",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
