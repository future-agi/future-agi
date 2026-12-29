"""Scrub OAuth tokens on pre-existing inactive/deleted MCP connections and
backfill legacy NULL-workspace rows onto their organization's active default
workspace where unambiguous.

Batched by primary key with ``atomic = False`` so large tables never hold a
single long-running write transaction (#4178 / OME-2325).
"""

from django.db import IntegrityError, migrations, transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

BATCH_SIZE = 500

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:mcp_server_mcpconnection",
        "postgres:accounts_workspace",
    ],
    "mitigation": (
        "Non-atomic migration (atomic=False) walking pre-existing inactive or "
        "soft-deleted MCPConnection rows in primary-key batches of 500, each "
        "committed in its own short transaction to null stored OAuth tokens, "
        "increment oauth_generation, and stamp oauth_disabled_at, then walking "
        "active NULL-workspace rows in 500-row keyset batches to attach the "
        "organization's active default workspace when no conflicting (user, "
        "workspace) row exists. Already-scrubbed rows no longer match, so "
        "re-runs are idempotent no-ops and reverse is noop. Nothing is written "
        "to ClickHouse."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/10262#discussion_r4907088514",
    "large_volume_rehearsal": True,
}


def cleanup_inactive_and_backfill_workspaces(apps, schema_editor):
    db_alias = schema_editor.connection.alias if schema_editor is not None else "default"
    MCPConnection = apps.get_model("mcp_server", "MCPConnection")
    Workspace = apps.get_model("accounts", "Workspace")
    now = timezone.now()

    # 1. Scrub tokens and stamp revocation metadata on already-inactive or
    # soft-deleted rows so re-enabling them after upgrade cannot revive old
    # refresh tokens. Idempotent: rows already scrubbed with oauth_disabled_at
    # set are skipped on re-run.
    stale_filter = (Q(is_active=False) | Q(deleted=True)) & (
        Q(oauth_token_encrypted__isnull=False)
        | Q(oauth_refresh_token_encrypted__isnull=False)
        | Q(oauth_token_expires_at__isnull=False)
        | Q(oauth_disabled_at__isnull=True)
    )
    while True:
        batch_ids = list(
            MCPConnection._base_manager.using(db_alias)
            .filter(stale_filter)
            .order_by("pk")
            .values_list("pk", flat=True)[:BATCH_SIZE]
        )
        if not batch_ids:
            break
        with transaction.atomic(using=db_alias):
            MCPConnection._base_manager.using(db_alias).filter(
                pk__in=batch_ids
            ).update(
                oauth_token_encrypted=None,
                oauth_token_expires_at=None,
                oauth_refresh_token_encrypted=None,
                oauth_generation=F("oauth_generation") + 1,
                oauth_disabled_at=Coalesce("oauth_disabled_at", now),
            )

    # 2. Backfill active non-deleted legacy rows with workspace IS NULL onto
    # their organization's active default workspace when no non-deleted row
    # already exists for (user, default_workspace).
    default_ws_by_org = {}
    last_pk = None
    while True:
        qs = (
            MCPConnection._base_manager.using(db_alias)
            .filter(
                workspace_id__isnull=True,
                is_active=True,
                deleted=False,
            )
            .order_by("pk")
        )
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)
        rows = list(qs.values("pk", "user_id", "organization_id")[:BATCH_SIZE])
        if not rows:
            break
        last_pk = rows[-1]["pk"]
        for row in rows:
            org_id = row["organization_id"]
            if org_id not in default_ws_by_org:
                default_ws_by_org[org_id] = (
                    Workspace._base_manager.using(db_alias)
                    .filter(
                        organization_id=org_id,
                        is_default=True,
                        is_active=True,
                    )
                    .values_list("pk", flat=True)
                    .first()
                )
            default_ws_id = default_ws_by_org[org_id]
            if default_ws_id is None:
                continue
            conflict = (
                MCPConnection._base_manager.using(db_alias)
                .filter(
                    user_id=row["user_id"],
                    workspace_id=default_ws_id,
                    deleted=False,
                )
                .exists()
            )
            if conflict:
                continue
            try:
                with transaction.atomic(using=db_alias):
                    MCPConnection._base_manager.using(db_alias).filter(
                        pk=row["pk"],
                        workspace_id__isnull=True,
                        deleted=False,
                    ).update(workspace_id=default_ws_id)
            except IntegrityError:
                # A concurrent row claimed (user, default_workspace); leave the
                # legacy row intact so runtime refresh resolves an accessible
                # workspace via resolve_accessible_workspace.
                continue


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0001_initial"),
        ("mcp_server", "0006_mcpconnection_oauth_generation"),
    ]

    operations = [
        migrations.RunPython(
            cleanup_inactive_and_backfill_workspaces,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
