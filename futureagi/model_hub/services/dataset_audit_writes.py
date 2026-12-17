"""Durable, safe snapshots written inside the owning mutation's transaction."""

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope


def _record(dataset, actor, action, target_id, changes, **metadata):
    # Do not use the best-effort RBAC logger: an audit failure must roll back
    # the mutation too. Snapshot names/IDs survive renames and FK deletion.
    return AuditLog.objects.create(
        organization_id=dataset.organization_id,
        actor=actor,
        action=action,
        scope=AuditScope.WORKSPACE,
        target_id=target_id,
        changes=changes,
        metadata={
            "dataset_id": str(dataset.pk),
            "dataset_name": dataset.name,
            "workspace_id": str(dataset.workspace_id) if dataset.workspace_id else None,
            # Retained ownership, never inferred from ambient request context.
            "legacy_workspace_organization_id": (
                str(dataset.organization_id) if dataset.workspace_id is None else None
            ),
            "actor_id": str(actor.pk) if actor else None,
            "actor_name": actor.name if actor else None,
            **metadata,
        },
    )


def record_version_saved(version, actor):
    return _record(
        version.dataset,
        actor,
        AuditAction.DATASET_VERSION_SAVED,
        version.pk,
        {"after": {"description": version.description}},
    )


def record_label_move(dataset, actor, label, before, after, note=None):
    return _record(
        dataset,
        actor,
        AuditAction.DATASET_LABEL_MOVED,
        dataset.pk,
        {
            "before": {"version": str(before) if before else None},
            "after": {"version": str(after) if after else None},
        },
        label=label,
        note=note or None,
    )
