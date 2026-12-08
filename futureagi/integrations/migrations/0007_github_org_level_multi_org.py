import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone

# Status priority when deduplicating live GitHub connections that share the
# same (organization, installation_id) across workspaces. Lower index wins.
_STATUS_PRIORITY = {"active": 0, "backfilling": 1, "syncing": 2, "paused": 3}


def _backfill_github_connections_to_org_level(apps, schema_editor):
    """Promote existing live GitHub connections from workspace-level to org-level.

    For each (organization, external_project_name) pair among live GitHub rows:
    - Keep the healthiest/newest row and clear its workspace FK (workspace=None)
      so it is shared across all workspaces and cannot be cascade-deleted when a
      single workspace is removed.
    - Soft-delete any duplicate rows (for instance if two workspaces in the same
      organization previously connected the same GitHub App installation) before
      enforcing the org-scoped unique constraint.
    """
    IntegrationConnection = apps.get_model("integrations", "IntegrationConnection")

    live = IntegrationConnection.objects.filter(
        platform="github", deleted=False
    ).order_by("organization_id", "external_project_name", "-created_at")

    groups: dict[tuple, list] = {}
    for conn in live:
        key = (conn.organization_id, conn.external_project_name)
        groups.setdefault(key, []).append(conn)

    now = timezone.now()
    for rows in groups.values():
        rows.sort(
            key=lambda r: (
                _STATUS_PRIORITY.get(r.status, 99),
                -r.created_at.timestamp(),
            )
        )
        survivor = rows[0]
        if survivor.workspace_id is not None:
            survivor.workspace_id = None
            survivor.save(update_fields=["workspace"])
        for loser in rows[1:]:
            loser.deleted = True
            loser.deleted_at = now
            loser.save(update_fields=["deleted", "deleted_at"])


def _noop_reverse(apps, schema_editor):
    """Org-level GitHub connections have no single workspace to restore to, and
    soft-deleted duplicates must stay deleted."""


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0006_github_integration"),
    ]

    operations = [
        migrations.AlterField(
            model_name="integrationconnection",
            name="workspace",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="integration_connections",
                to="accounts.workspace",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="integrationconnection",
            name="uq_intconn_org_ws_action_only_active",
        ),
        migrations.AddConstraint(
            model_name="integrationconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("platform__in", ["linear", "slack"]), ("deleted", False)
                ),
                fields=("organization", "workspace", "platform"),
                name="uq_intconn_org_ws_action_only_active",
            ),
        ),
        migrations.RunPython(_backfill_github_connections_to_org_level, _noop_reverse),
        migrations.AddConstraint(
            model_name="integrationconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(("platform__in", ["github"]), ("deleted", False)),
                fields=("organization", "platform", "external_project_name"),
                name="uq_intconn_org_plat_extproj_org_scoped",
            ),
        ),
    ]
