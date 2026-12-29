from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_server", "0005_enable_epoch_tool_group"),
    ]

    operations = [
        migrations.AddField(
            model_name="mcpconnection",
            name="oauth_disabled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mcpconnection",
            name="oauth_generation",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
    ]
