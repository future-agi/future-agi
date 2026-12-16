from django.db import migrations, models


UPDATE_SCOPE = ("postgres:agentcc_request_log",)


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0088_mcp_shared_connect_generation"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccrequestlog",
            name="error_code",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
    ]
