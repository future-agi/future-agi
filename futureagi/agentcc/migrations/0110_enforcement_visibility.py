from django.db import migrations, models


UPDATE_SCOPE = ("postgres:agentcc_request_log",)


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0109_mcp_approval_principal"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentcctoolcall",
            name="denied_by",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=16
            ),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="error_category",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
    ]
