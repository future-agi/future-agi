"""Deduplicate live NULL-workspace MCP connections and enforce uniqueness."""

from django.db import migrations, models
from django.db.models import F
from django.db.models.functions import Coalesce
from django.utils import timezone


def deduplicate_null_workspace_connections(apps, schema_editor):
    MCPConnection = apps.get_model("mcp_server", "MCPConnection")
    db_alias = schema_editor.connection.alias
    manager = MCPConnection._base_manager.using(db_alias)
    seen = set()
    qs = (
        manager.filter(deleted=False, workspace__isnull=True)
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
        now = timezone.now()
        for start in range(0, len(duplicate_pks), 500):
            batch = duplicate_pks[start : start + 500]
            manager.filter(pk__in=batch).update(
                deleted=True,
                is_active=False,
                oauth_token_encrypted=None,
                oauth_token_expires_at=None,
                oauth_refresh_token_encrypted=None,
                oauth_generation=F("oauth_generation") + 1,
                oauth_disabled_at=Coalesce("oauth_disabled_at", now),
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
