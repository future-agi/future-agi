from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_server", "0007_cleanup_inactive_mcp_oauth_tokens"),
    ]

    operations = [
        migrations.CreateModel(
            name="MCPOAuthAccessRevocation",
            fields=[
                (
                    "token_digest",
                    models.CharField(max_length=64, primary_key=True, serialize=False),
                ),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
        ),
    ]
