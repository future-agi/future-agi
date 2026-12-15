"""Enforce uniqueness of live NULL-workspace MCP connections per (user, org)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_server", "0007_cleanup_inactive_mcp_oauth_tokens"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="mcpconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False), ("workspace__isnull", True)),
                fields=("user", "organization"),
                name="unique_mcp_connection_per_user_org_null_workspace",
            ),
        ),
    ]
