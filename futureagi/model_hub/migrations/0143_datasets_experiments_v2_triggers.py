"""Additive PostgreSQL triggers for row activity and dataset audit retention.

Combines statement-level transition-table triggers for model_hub_rowactivity
and accounts_audit_log retention, with search_path pinned on every trigger
function to pg_catalog and the active schema.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_audit_log",
        "postgres:model_hub_cell",
        "postgres:model_hub_column",
        "postgres:model_hub_dataset",
        "postgres:model_hub_dataset_version",
        "postgres:model_hub_experimentrun",
        "postgres:model_hub_experimentstable",
        "postgres:model_hub_row",
        "postgres:model_hub_rowactivity",
    ],
    "mitigation": (
        "Atomic additive statement-level triggers with pinned search_path. "
        "Trigger creation briefly acquires SHARE ROW EXCLUSIVE locks until commit; "
        "deterministic audit IDs make replay idempotent. Reverse drops triggers and "
        "functions without removing retained audit rows."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12971#discussion_r4976312478",
    "large_volume_rehearsal": True,
}

_ACTIVITY_COLUMNS = """
    row_id, at, subject, action, actor_id, actor, origin,
    cell_id, column_id, column_name, before_value, after_value,
    before_truncated, after_truncated
"""
_ACTOR = """
    nullif(actor->>'id', ''),
    coalesce(nullif(left(actor->>'name', 255), ''), 'System'),
    coalesce(nullif(left(actor->>'origin', 16), ''), 'write')
"""


def _activity_trigger(name, table, event, references, select):
    return f"""
    CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE actor jsonb := coalesce(
        nullif(current_setting('futureagi.row_activity_actor', true), '')::jsonb,
        '{{}}'::jsonb
    );
    BEGIN
        INSERT INTO model_hub_rowactivity ({_ACTIVITY_COLUMNS}) {select};
        RETURN NULL;
    END;
    $$;
    DROP TRIGGER IF EXISTS {name} ON {table};
    CREATE TRIGGER {name} AFTER {event} ON {table}
    REFERENCING {references}
    FOR EACH STATEMENT EXECUTE FUNCTION {name}();
    """


_ROW_CREATE = _activity_trigger(
    "mh_row_activity_create",
    "model_hub_row",
    "INSERT",
    "NEW TABLE AS new_rows",
    f"""
    SELECT n.id, clock_timestamp(), 'row', 'create', {_ACTOR},
           NULL, NULL, '', NULL, NULL, false, false
    FROM new_rows n WHERE NOT n.deleted
    """,
)
_ROW_UPDATE = _activity_trigger(
    "mh_row_activity_update",
    "model_hub_row",
    "UPDATE",
    "OLD TABLE AS old_rows NEW TABLE AS new_rows",
    f"""
    SELECT n.id, clock_timestamp(), 'row',
           CASE WHEN n.deleted THEN 'delete' ELSE 'restore' END, {_ACTOR},
           NULL, NULL, '', NULL, NULL, false, false
    FROM new_rows n JOIN old_rows o ON o.id = n.id
    WHERE n.deleted IS DISTINCT FROM o.deleted
    """,
)
_CELL_CREATE = _activity_trigger(
    "mh_cell_activity_create",
    "model_hub_cell",
    "INSERT",
    "NEW TABLE AS new_cells",
    f"""
    SELECT n.row_id, clock_timestamp(), 'cell', 'create', {_ACTOR},
           n.id, n.column_id, c.name, NULL, left(n.value, 2048),
           false, coalesce(length(n.value) > 2048, false)
    FROM new_cells n
    JOIN model_hub_row r ON r.id = n.row_id
    JOIN model_hub_column c ON c.id = n.column_id AND c.dataset_id = r.dataset_id
    WHERE NOT n.deleted AND NOT r.deleted
      AND (n.dataset_id IS NULL OR n.dataset_id = r.dataset_id)
    """,
)
_CELL_UPDATE = _activity_trigger(
    "mh_cell_activity_update",
    "model_hub_cell",
    "UPDATE",
    "OLD TABLE AS old_cells NEW TABLE AS new_cells",
    f"""
    SELECT n.row_id, clock_timestamp(), 'cell',
           CASE WHEN n.deleted THEN 'delete'
                WHEN o.deleted THEN 'restore' ELSE 'edit' END, {_ACTOR},
           n.id, n.column_id, c.name,
           CASE WHEN o.deleted THEN NULL ELSE left(o.value, 2048) END,
           CASE WHEN n.deleted THEN NULL ELSE left(n.value, 2048) END,
           NOT o.deleted AND coalesce(length(o.value) > 2048, false),
           NOT n.deleted AND coalesce(length(n.value) > 2048, false)
    FROM new_cells n JOIN old_cells o ON o.id = n.id
    JOIN model_hub_row r ON r.id = n.row_id
    JOIN model_hub_column c ON c.id = n.column_id AND c.dataset_id = r.dataset_id
    WHERE NOT r.deleted
      AND (n.dataset_id IS NULL OR n.dataset_id = r.dataset_id)
      AND (n.deleted IS DISTINCT FROM o.deleted
           OR (NOT n.deleted AND n.value IS DISTINCT FROM o.value))
    """,
)
_CELL_DELETE = _activity_trigger(
    "mh_cell_activity_delete",
    "model_hub_cell",
    "DELETE",
    "OLD TABLE AS old_cells",
    f"""
    SELECT o.row_id, clock_timestamp(), 'cell', 'delete', {_ACTOR},
           o.id, o.column_id, c.name, left(o.value, 2048), NULL,
           coalesce(length(o.value) > 2048, false), false
    FROM old_cells o
    JOIN model_hub_row r ON r.id = o.row_id
    JOIN model_hub_column c ON c.id = o.column_id AND c.dataset_id = r.dataset_id
    WHERE NOT o.deleted AND NOT r.deleted
      AND (o.dataset_id IS NULL OR o.dataset_id = r.dataset_id)
    """,
)
_ROW_PURGE = """
CREATE OR REPLACE FUNCTION mh_row_activity_purge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM model_hub_rowactivity
    WHERE row_id IN (SELECT id FROM old_rows);
    RETURN NULL;
END;
$$;
DROP TRIGGER IF EXISTS mh_row_activity_purge ON model_hub_row;
CREATE TRIGGER mh_row_activity_purge AFTER DELETE ON model_hub_row
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT EXECUTE FUNCTION mh_row_activity_purge();
"""

_AUDIT_COLUMNS = """
    id, created_at, updated_at, deleted, organization_id, actor_id,
    action, scope, target_id, changes, metadata
"""
_OWNERSHIP = """
    'dataset_id', d.id::text, 'dataset_name', d.name,
    'workspace_id', d.workspace_id::text,
    'legacy_workspace_organization_id',
        CASE WHEN d.workspace_id IS NULL THEN d.organization_id::text END
"""


def _audit_rows(source):
    return f"""
    INSERT INTO accounts_audit_log ({_AUDIT_COLUMNS})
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


def _audit_runs(source, previous="", condition=""):
    return f"""
    INSERT INTO accounts_audit_log ({_AUDIT_COLUMNS})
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


def _audit_trigger(name, table, event, references, statement):
    return f"""
    CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        {statement}
        RETURN NULL;
    END;
    $$;
    DROP TRIGGER IF EXISTS {name} ON {table};
    CREATE TRIGGER {name} AFTER {event} ON {table}
    REFERENCING {references}
    FOR EACH STATEMENT EXECUTE FUNCTION {name}();
    """


_ALL_TRIGGER_FUNCTIONS = (
    ("mh_row_activity_create", "model_hub_row"),
    ("mh_row_activity_update", "model_hub_row"),
    ("mh_cell_activity_create", "model_hub_cell"),
    ("mh_cell_activity_update", "model_hub_cell"),
    ("mh_cell_activity_delete", "model_hub_cell"),
    ("mh_row_activity_purge", "model_hub_row"),
    ("mh_audit_row_retained", "model_hub_rowactivity"),
    ("mh_audit_run_inserted", "model_hub_experimentrun"),
    ("mh_audit_run_started", "model_hub_experimentrun"),
)

_PIN_SEARCH_PATH = "\n".join(
    f"""
    DO $$ BEGIN
        EXECUTE format(
            'ALTER FUNCTION {name}() SET search_path = pg_catalog, %I',
            current_schema()
        );
    END $$;
    """
    for name, _ in _ALL_TRIGGER_FUNCTIONS
)

_FORWARD = (
    _ROW_CREATE
    + _ROW_UPDATE
    + _CELL_CREATE
    + _CELL_UPDATE
    + _CELL_DELETE
    + _ROW_PURGE
    + _audit_trigger(
        "mh_audit_row_retained",
        "model_hub_rowactivity",
        "INSERT",
        "NEW TABLE AS new_records",
        _audit_rows("new_records"),
    )
    + _audit_trigger(
        "mh_audit_run_inserted",
        "model_hub_experimentrun",
        "INSERT",
        "NEW TABLE AS new_records",
        _audit_runs("new_records"),
    )
    + _audit_trigger(
        "mh_audit_run_started",
        "model_hub_experimentrun",
        "UPDATE",
        "OLD TABLE AS old_records NEW TABLE AS new_records",
        _audit_runs(
            "new_records",
            "JOIN old_records o ON o.id = n.id",
            "AND o.started_at IS NULL",
        ),
    )
    + _PIN_SEARCH_PATH
)

_REVERSE = "\n".join(
    f"DROP TRIGGER IF EXISTS {name} ON {table}; DROP FUNCTION IF EXISTS {name}();"
    for name, table in reversed(_ALL_TRIGGER_FUNCTIONS)
)


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0142_merge_0135_backfill_api_column_failed_cells_and_0141"),
        ("accounts", "0014_organization_require_2fa_and_more"),
    ]

    operations = [
        migrations.RunSQL(_FORWARD, reverse_sql=_REVERSE),
    ]
