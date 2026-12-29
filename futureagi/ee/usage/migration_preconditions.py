"""Data a usage migration needs in place before ``migrate`` runs it.

``0043_plan_entitlement_default_unique_and_grandfather`` adds the partial
unique index ``uq_entitlement_feature_plan_default_null_org``: one live plan
default (``organization IS NULL``) per ``(feature, plan)``. Releases before it
had no such rule; ``uq_entitlement_feature_plan_org`` treats NULL
organizations as distinct, so a database can hold two live defaults for one
``(feature, plan)``, and 0043 then fails with ``IntegrityError`` and stops the
upgrade.

Deployed migration files are immutable (``scripts/check_update_safety.py``),
so the fix is not a new operation in 0043. A ``pre_migrate`` receiver on this
app soft-deletes the extra defaults first, keeping the newest live row of each
``(feature, plan)`` (latest ``created_at``, then highest ``id``):

- it acts only when the plan about to run applies 0043 forwards and
  ``usage_planentitlement`` exists, so fresh installs, databases that already
  have 0043 and ``migrate --check``/``--plan`` are untouched;
- it is one ``UPDATE`` on the database ``migrate`` targets (``using``), so it
  commits whole or not at all, and a second run finds nothing to do;
- rows are soft-deleted (``deleted``, ``deleted_at``), never removed, and
  per-organization overrides and already-deleted rows are never touched.
"""

from __future__ import annotations

import structlog
from django.db import connections

logger = structlog.get_logger(__name__)

TABLE = "usage_planentitlement"
UNIQUE_DEFAULTS_MIGRATION = (
    "usage",
    "0043_plan_entitlement_default_unique_and_grandfather",
)

DEDUPE_DEFAULTS_SQL = f"""
UPDATE {TABLE} AS entitlement
SET deleted = TRUE, deleted_at = NOW(), updated_at = NOW()
FROM (
    SELECT id, ROW_NUMBER() OVER (
        PARTITION BY feature, plan ORDER BY created_at DESC, id DESC
    ) AS position
    FROM {TABLE}
    WHERE organization_id IS NULL AND deleted = FALSE
) AS ranked
WHERE entitlement.id = ranked.id AND ranked.position > 1
"""


def dedupe_default_entitlements(connection) -> int:
    """Soft-delete all but the newest live plan default per (feature, plan).

    Returns the number of rows soft-deleted (0 on a rerun).
    """
    with connection.cursor() as cursor:
        cursor.execute(DEDUPE_DEFAULTS_SQL)
        return max(int(cursor.rowcount), 0)


def _applies_unique_defaults(plan) -> bool:
    return any(
        (migration.app_label, migration.name) == UNIQUE_DEFAULTS_MIGRATION
        and not backwards
        for migration, backwards in plan or ()
    )


def dedupe_before_unique_defaults(sender, using="default", plan=None, **kwargs):
    """``pre_migrate`` receiver: clear duplicate plan defaults before 0043."""
    if not _applies_unique_defaults(plan):
        return
    connection = connections[using]
    if connection.vendor != "postgresql":
        return
    if TABLE not in connection.introspection.table_names():
        return
    removed = dedupe_default_entitlements(connection)
    if removed:
        logger.warning(
            "usage_default_entitlement_duplicates_soft_deleted",
            rows=removed,
            database=using,
        )
