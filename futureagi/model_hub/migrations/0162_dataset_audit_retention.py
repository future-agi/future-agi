"""Retain row deletions and run starts independently of their source records."""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_audit_log",
        "postgres:model_hub_rowactivity",
        "postgres:model_hub_row",
        "postgres:model_hub_dataset",
        "postgres:model_hub_experimentrun",
        "postgres:model_hub_experimentstable",
        "postgres:model_hub_dataset_version",
    ],
    "mitigation": (
        "Atomic additive triggers and set-based backfill from existing records. "
        "Trigger creation locks activity and run writes until commit. A failed "
        "migration rolls back all triggers and snapshots. Deterministic event IDs "
        "make replay idempotent. Reverse removes triggers but retains audit history. "
        "Backfill volume and lock duration require rig rehearsal before deployment."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}

_COLUMNS = """
    id, created_at, updated_at, deleted, organization_id, actor_id,
    action, scope, target_id, changes, metadata
"""
_OWNERSHIP = """
    'dataset_id', d.id::text, 'dataset_name', d.name,
    'workspace_id', d.workspace_id::text,
    'legacy_workspace_organization_id',
        CASE WHEN d.workspace_id IS NULL THEN d.organization_id::text END
"""


def _rows(source):
    return f"""
    INSERT INTO accounts_audit_log ({_COLUMNS})
    SELECT md5('dataset-audit:row:' || n.id::text)::uuid, n.at, n.at, false,
           d.organization_id, NULL, 'dataset.rows_deleted', 'workspace', n.row_id,
           '{{"before": {{"deleted": false}}, "after": {{"deleted": true}}}}'::jsonb,
           jsonb_build_object({_OWNERSHIP},
               'record_id', 'row:' || n.id::text,
               'actor_id', n.actor_id, 'actor_name', n.actor)
    FROM {source} n
    JOIN model_hub_row r ON r.id = n.row_id
    JOIN model_hub_dataset d ON d.id = r.dataset_id
    WHERE n.subject = 'row' AND n.action = 'delete'
      AND d.organization_id IS NOT NULL
    ON CONFLICT (id) DO NOTHING;
    """


def _runs(source, previous="", condition=""):
    return f"""
    INSERT INTO accounts_audit_log ({_COLUMNS})
    SELECT md5('dataset-audit:run:' || n.id::text)::uuid,
           n.started_at, n.started_at, false, d.organization_id, NULL,
           'experiment.run_started', 'workspace', n.id,
           jsonb_build_object('after', jsonb_build_object('run',
               coalesce('#' || n.ordinal::text, n.id::text))),
           jsonb_build_object({_OWNERSHIP},
               'record_id', 'run:' || n.id::text,
               'experiment_id', e.id::text, 'experiment_name', e.name,
               'actor_id', NULL, 'actor_name', NULL)
    FROM {source} n {previous}
    JOIN model_hub_dataset_version v ON v.id = n.dataset_version_id
    JOIN model_hub_dataset d ON d.id = v.dataset_id
    LEFT JOIN model_hub_experimentstable e ON e.id = n.experiment_id
    WHERE n.started_at IS NOT NULL AND d.organization_id IS NOT NULL {condition}
      AND (n.experiment_id IS NULL OR e.dataset_id = v.dataset_id)
    ON CONFLICT (id) DO NOTHING;
    """


def _trigger(name, table, event, references, statement):
    return f"""
    CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        {statement}
        RETURN NULL;
    END;
    $$;
    CREATE TRIGGER {name} AFTER {event} ON {table}
    REFERENCING {references}
    FOR EACH STATEMENT EXECUTE FUNCTION {name}();
    """


_FORWARD = (
    _trigger(
        "mh_audit_row_retained",
        "model_hub_rowactivity",
        "INSERT",
        "NEW TABLE AS new_records",
        _rows("new_records"),
    )
    + _trigger(
        "mh_audit_run_inserted",
        "model_hub_experimentrun",
        "INSERT",
        "NEW TABLE AS new_records",
        _runs("new_records"),
    )
    + _trigger(
        "mh_audit_run_started",
        "model_hub_experimentrun",
        "UPDATE",
        "OLD TABLE AS old_records NEW TABLE AS new_records",
        _runs(
            "new_records",
            "JOIN old_records o ON o.id = n.id",
            "AND o.started_at IS NULL",
        ),
    )
    # Only known surviving events: never infer actions from current status.
    + _rows("model_hub_rowactivity")
    + _runs("model_hub_experimentrun")
)
_REVERSE = "\n".join(
    f"DROP TRIGGER {name} ON {table}; DROP FUNCTION {name}();"
    for name, table in (
        ("mh_audit_row_retained", "model_hub_rowactivity"),
        ("mh_audit_run_inserted", "model_hub_experimentrun"),
        ("mh_audit_run_started", "model_hub_experimentrun"),
    )
)


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0161_dataset_result_columns"),
        ("accounts", "0014_organization_require_2fa_and_more"),
    ]

    operations = [migrations.RunSQL(_FORWARD, reverse_sql=_REVERSE)]
