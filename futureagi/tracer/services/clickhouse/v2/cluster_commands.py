"""Management-command guard for operations with no reviewed cluster form."""

from __future__ import annotations

from django.core.management.base import CommandError

from .cluster_runtime import ClusterModeUnsupported, refuse_in_cluster_mode

# Commands that touch ClickHouse but must not run against a sharded cluster:
# each would execute on one coordinator only, or against tables the cluster
# schema does not own. The guard test keeps this registry complete.
UNSUPPORTED_IN_CLUSTER_MODE = {
    "ch25_cutover": (
        "it orchestrates the single-node ch25_apply_schema/backfill flow; use "
        "ch25_cluster_schema and ch25_cluster_migrate"
    ),
    "ch25_remove_pg": (
        "it drops legacy single-node CDC objects through one coordinator; a cluster "
        "database never contains them"
    ),
    "recreate_clickhouse_mv": (
        "DROP/CREATE of a materialized view on one coordinator leaves every other "
        "node unchanged; cluster views are versioned ch25_cluster_schema steps"
    ),
    "backfill_eval_score": (
        "MODIFY/MATERIALIZE on the legacy eval table is a single-node mutation; "
        "Distributed tables reject it and the cluster schema forbids MODIFY"
    ),
    "provision_grouping_features": (
        "--apply creates single-node tables; a cluster table needs a reviewed shard "
        "key in a packaged cluster schema file"
    ),
    "convert_vector_table_to_replicated": (
        "vector tables are not part of the sharded schema; this conversion targets "
        "a single-shard replicated layout"
    ),
    "migrate_ch_vector_tables": ("vector tables are not part of the sharded schema"),
    "migrate_legacy_default_tables_to_replicated": (
        "legacy default-database tables are not part of the sharded schema"
    ),
    "backfill_missing_kb_embeddings": (
        "knowledge-base vectors are not part of the sharded schema"
    ),
    "gt_roundtrip_test": "it round-trips vector tables that are not part of the sharded schema",
}


def refuse_command_in_cluster_mode(command: str, env=None) -> None:
    """Raise ``CommandError`` before any connection when cluster mode is on."""
    try:
        refuse_in_cluster_mode(command, UNSUPPORTED_IN_CLUSTER_MODE[command], env=env)
    except ClusterModeUnsupported as exc:
        raise CommandError(str(exc)) from None


def application_principals():
    """The logins the backend's Python writers and readers authenticate as."""
    from django.conf import settings

    from tracer.services.clickhouse.v2 import get_v2_config
    from tracer.services.clickhouse.v2.cluster_apply import Principal

    cfg = get_v2_config()
    legacy = getattr(settings, "CLICKHOUSE", {}) or {}
    return [
        Principal(
            "v2-application",
            cfg["user"],
            cfg["password"] or "",
            writes=True,
            reads=True,
        ),
        Principal(
            "legacy-application",
            legacy.get("CH_USERNAME") or cfg["user"],
            (
                legacy.get("CH_PASSWORD")
                if legacy.get("CH_USERNAME")
                else cfg["password"]
            )
            or "",
            writes=True,
            reads=True,
        ),
    ]
