from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0033_merge_workspace_admins_and_api_key_expiry"),
    ]

    operations = [
        migrations.AlterField(
            model_name="orgapikey",
            name="type",
            field=models.CharField(
                choices=[
                    ("system", "System"),
                    ("user", "User"),
                    ("mcp", "MCP"),
                    ("ingest", "Ingest"),
                    ("coding_agent", "Coding agent"),
                    ("platform_emit", "Platform emit"),
                ],
                default="system",
                max_length=50,
            ),
        ),
        migrations.AddConstraint(
            model_name="orgapikey",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False), ("type", "platform_emit")),
                fields=("organization", "workspace"),
                name="unique_platform_emit_api_key_per_org_workspace_not_deleted",
                violation_error_message=(
                    "Only one platform emit API key is allowed per organization "
                    "and workspace."
                ),
            ),
        ),
    ]
