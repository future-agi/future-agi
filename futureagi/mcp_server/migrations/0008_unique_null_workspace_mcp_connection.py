"""Deduplicate live NULL-workspace MCP connections and enforce uniqueness."""

from django.db import migrations, models


def deduplicate_null_workspace_connections(apps, schema_editor):
    MCPConnection = apps.get_model("mcp_server", "MCPConnection")
    seen = set()
    qs = (
        MCPConnection.objects.filter(deleted=False, workspace__isnull=True)
        .order_by("created_at", "pk")
        .only("pk", "user_id", "organization_id")
    )
    duplicate_pks = []
    for row in qs.iterator(chunk_size=500):
        key = (row.user_id, row.organization_id)
        if key in seen:
            duplicate_pks.append(row.pk)
        else:
            seen.add(key)
    if duplicate_pks:
        MCPConnection.objects.filter(pk__in=duplicate_pks).update(
            deleted=True,
            is_active=False,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_server", "0007_cleanup_inactive_mcp_oauth_tokens"),
    ]

    operations = [
        migrations.RunPython(
            deduplicate_null_workspace_connections,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="mcpconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False), ("workspace__isnull", True)),
                fields=("user", "organization"),
                name="unique_mcp_connection_per_user_org_null_workspace",
            ),
        ),
    ]
